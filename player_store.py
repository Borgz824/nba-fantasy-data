#!/usr/bin/env python3
"""Persistent public NBA data store. Imports only Phase 5 certified artifacts.

The store contains no Yahoo IDs, roster snapshots, credentials or fantasy metadata.
"""
import argparse
import csv
import hashlib
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date
from pathlib import Path

from collect import COLUMNS, GAME_COLUMNS, REQUIRED, atomic_json, sha256, timestamp
from quality_gate import verify_ready

DB_VERSION = 1
ROW_COLUMNS = tuple(COLUMNS)
GAME_FIELDS = tuple(GAME_COLUMNS)

# All source CSV columns remain reconstructable; types are preserved for querying.
ROW_DDL = """
game_id TEXT NOT NULL REFERENCES games(game_id) ON DELETE CASCADE,
game_date_utc TEXT NOT NULL,
athlete_id TEXT NOT NULL,
player TEXT NOT NULL,
team TEXT NOT NULL,
opponent TEXT NOT NULL,
minutes TEXT NOT NULL,
fgm INTEGER NOT NULL, fga INTEGER NOT NULL,
ftm INTEGER NOT NULL, fta INTEGER NOT NULL,
"3pm" INTEGER NOT NULL, "3pa" INTEGER NOT NULL,
oreb INTEGER NOT NULL, dreb INTEGER NOT NULL, reb INTEGER NOT NULL,
ast INTEGER NOT NULL, stl INTEGER NOT NULL, blk INTEGER NOT NULL, "to" INTEGER NOT NULL, pts INTEGER NOT NULL,
fg_pct REAL, ft_pct REAL, three_pct REAL,
PRIMARY KEY(game_id, athlete_id)
"""


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, DB_VERSION):
            raise ValueError("unsupported NBA SQLite schema")
        if version == 0:
            # Refuse to overwrite an unrelated SQLite file.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                raise ValueError("unrecognized existing SQLite file")
            db.executescript(f"""
            BEGIN;
            CREATE TABLE imports (
                import_id TEXT PRIMARY KEY, generated_utc TEXT NOT NULL UNIQUE,
                target_nba_date TEXT NOT NULL, completed_games INTEGER NOT NULL,
                player_game_rows INTEGER NOT NULL, unverified_participation_rows INTEGER NOT NULL
            );
            CREATE TABLE games (
                game_id TEXT PRIMARY KEY, date_utc TEXT NOT NULL, name TEXT NOT NULL,
                completed INTEGER NOT NULL CHECK(completed IN (0,1)), nba_date TEXT NOT NULL,
                status TEXT NOT NULL, boxscore_validated INTEGER NOT NULL CHECK(boxscore_validated IN (0,1)),
                digest TEXT NOT NULL, last_import_id TEXT NOT NULL REFERENCES imports(import_id)
            );
            CREATE TABLE player_games ({ROW_DDL});
            CREATE TABLE unknown_participation ({ROW_DDL});
            CREATE TABLE changes (
                change_id INTEGER PRIMARY KEY,
                game_id TEXT NOT NULL REFERENCES games(game_id),
                import_id TEXT NOT NULL REFERENCES imports(import_id),
                old_digest TEXT, new_digest TEXT NOT NULL, kind TEXT NOT NULL
            );
            CREATE INDEX player_games_athlete ON player_games(athlete_id, game_date_utc);
            CREATE INDEX games_nba_date ON games(nba_date);
            PRAGMA user_version={DB_VERSION};
            COMMIT;
            """)
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("SQLite integrity check failed")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("SQLite foreign key check failed")
        return db
    except Exception:
        db.close()
        raise


def csv_rows(path, required):
    with path.open(newline="", encoding="utf-8") as f:
        reader=csv.DictReader(f)
        if not reader.fieldnames or not set(required).issubset(reader.fieldnames):
            raise ValueError(f"missing expected columns in {path.name}")
        return [{k: r[k] for k in required} for r in reader]


def digest_for(game, player_rows, uncertain_rows):
    payload=[game,sorted(player_rows,key=lambda r:r["athlete_id"]),
             sorted(uncertain_rows,key=lambda r:r["athlete_id"])]
    return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def insert_rows(db, table, rows):
    if not rows:
        return
    if table not in ("player_games","unknown_participation"):
        raise ValueError("bad table")
    columns=", ".join(f'"{col}"' for col in ROW_COLUMNS)
    slots=", ".join("?" for _ in ROW_COLUMNS)
    def values(row):
        return tuple(None if k in ("fg_pct","ft_pct","three_pct") and row[k]=="" else row[k]
                     for k in ROW_COLUMNS)
    db.executemany(f"INSERT INTO {table} ({columns}) VALUES ({slots})",map(values,rows))


def import_certified(directory, db_path, expected_date, now=None, max_age_hours=12):
    """Transactional, idempotent upsert. Older captures cannot replace newer data."""
    directory = Path(directory)
    m = verify_ready(directory,expected_date,now=now,max_age_hours=max_age_hours)
    import_id = sha256(directory/"coverage.json")
    source_games = csv_rows(directory/"games.csv",GAME_FIELDS)
    rows = csv_rows(directory/"player_game_logs.csv",ROW_COLUMNS)
    uncertain = csv_rows(directory/"unverified_participation.csv",ROW_COLUMNS)
    by_game, uncertain_by_game = defaultdict(list),defaultdict(list)
    for r in rows:
        by_game[r["game_id"]].append(r)
    for r in uncertain:
        uncertain_by_game[r["game_id"]].append(r)
    if any(sha256(directory/name)!=m["artifact_sha256"][name] for name in m["artifact_sha256"]):
        raise ValueError("artifact changed during ingestion")
    source_ids = {g["game_id"] for g in source_games}
    final_ids = {g["game_id"] for g in source_games if g["status"]=="final"}
    generated = timestamp(m["generated_utc"]).isoformat()
    with closing(connect(db_path)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            latest = db.execute("SELECT generated_utc, import_id FROM imports ORDER BY generated_utc DESC LIMIT 1").fetchone()
            existing = db.execute("SELECT 1 FROM imports WHERE import_id=?", (import_id,)).fetchone()
            if existing:
                # Never export current data under an older artifact's date/identity.
                if latest["import_id"] != import_id:
                    raise ValueError("older previously imported artifact cannot be republished")
                result={"status":"ALREADY_IMPORTED","import_id":import_id,"new_games":0,"updated_games":0,
                        "unchanged_games":len(source_games)}
                db.commit()
                return result
            if latest and timestamp(generated)<=timestamp(latest["generated_utc"]):
                raise ValueError("older or conflicting artifact cannot overwrite newer stored data")
            old_games={r["game_id"]:r for r in db.execute("SELECT game_id,status,digest FROM games")}
            old_final={gid for gid,r in old_games.items() if r["status"]=="final"}
            if old_final-final_ids:
                raise ValueError("snapshot omits or regresses a previously stored final game")
            # Keep evidence of vanished nonfinal events, but never expose them
            # as current upcoming games. Previously final games cannot disappear.
            disappeared=sorted(set(old_games)-source_ids)
            db.execute("INSERT INTO imports VALUES (?,?,?,?,?,?)",
                       (import_id,generated,m["target_nba_date"],m["completed_games"],
                        m["player_game_rows"],m["unverified_participation_rows"]))
            new,updated,unchanged=0,0,0
            retired=0
            for gid in disappeared:
                old=old_games[gid]
                if old["status"]=="not_in_latest_schedule":
                    continue
                digest=hashlib.sha256((old["digest"]+":not_in_latest_schedule").encode()).hexdigest()
                db.execute("UPDATE games SET status=?, completed=0, boxscore_validated=0, digest=?, last_import_id=? WHERE game_id=?",
                           ("not_in_latest_schedule",digest,import_id,gid))
                db.execute("INSERT INTO changes(game_id,import_id,old_digest,new_digest,kind) VALUES (?,?,?,?,?)",
                           (gid,import_id,old["digest"],digest,"schedule_removed"))
                retired+=1
            for game in source_games:
                gid=game["game_id"]
                grouped=by_game[gid]
                unknown=uncertain_by_game[gid]
                digest=digest_for(game,grouped,unknown)
                old=old_games.get(gid)
                if old and old["digest"]==digest:
                    unchanged+=1
                    continue
                completed=int(game["completed"]=="True")
                validated=int(game["boxscore_validated"]=="True")
                db.execute("""
                    INSERT INTO games VALUES (?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(game_id) DO UPDATE SET date_utc=excluded.date_utc,name=excluded.name,
                    completed=excluded.completed,nba_date=excluded.nba_date,status=excluded.status,
                    boxscore_validated=excluded.boxscore_validated,digest=excluded.digest,last_import_id=excluded.last_import_id
                """,(gid,game["date_utc"],game["name"],completed,game["nba_date"],game["status"],validated,digest,import_id))
                db.execute("DELETE FROM player_games WHERE game_id=?", (gid,))
                db.execute("DELETE FROM unknown_participation WHERE game_id=?", (gid,))
                insert_rows(db,"player_games",grouped)
                insert_rows(db,"unknown_participation",unknown)
                db.execute("INSERT INTO changes(game_id,import_id,old_digest,new_digest,kind) VALUES (?,?,?,?,?)",
                           (gid,import_id,old["digest"] if old else None,digest,"update" if old else "insert"))
                if old:updated+=1
                else:new+=1
            current_rows=db.execute("SELECT COUNT(*) FROM player_games").fetchone()[0]
            unknown_rows=db.execute("SELECT COUNT(*) FROM unknown_participation").fetchone()[0]
            stored_final=db.execute("SELECT COUNT(*) FROM games WHERE status='final'").fetchone()[0]
            if current_rows!=len(rows) or unknown_rows!=len(uncertain) or stored_final!=len(final_ids):
                raise ValueError("stored final game or row counts do not reconcile")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("foreign key verification failed")
            db.commit()
            return {"status":"IMPORTED","import_id":import_id,"new_games":new,"updated_games":updated,
                    "unchanged_games":unchanged,"stored_final_games":stored_final,
                    "player_game_rows":current_rows,"unknown_participation_rows":unknown_rows,
                    "previous_nonfinal_events_not_in_snapshot":disappeared,"retired_nonfinal_events":retired}
        except Exception:
            db.rollback()
            raise


def export_database(source,dest):
    source,dest=Path(source),Path(dest)
    if source.resolve()==dest.resolve():
        raise ValueError("export destination must differ from database")
    dest.parent.mkdir(parents=True,exist_ok=True)
    tmp=dest.with_suffix(dest.suffix+".tmp")
    tmp.unlink(missing_ok=True)
    with closing(connect(source)) as src, closing(sqlite3.connect(tmp)) as target:
        src.backup(target)
        if target.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise ValueError("export database integrity check failed")
    tmp.replace(dest)


def load_game_logs(db_path):
    """Read confirmed appearances only, never unknown-participation rows."""
    # Do not initialize a database on accidental missing-path read.
    path = Path(db_path).resolve()
    if not path.is_file():
        raise ValueError("NBA database not found")
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA user_version").fetchone()[0] != DB_VERSION:
            raise ValueError("unsupported NBA SQLite schema")
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("NBA database integrity check failed")
        if not db.execute("SELECT 1 FROM imports LIMIT 1").fetchone():
            raise ValueError("NBA database contains no certified import")
        return [dict(r) for r in db.execute("SELECT * FROM player_games ORDER BY game_date_utc,game_id,athlete_id")]


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dir",type=Path,default=Path("output"))
    ap.add_argument("--target-date",type=date.fromisoformat,required=True)
    ap.add_argument("--database",type=Path,default=Path("collector-cache/nba_store.sqlite3"))
    ap.add_argument("--export",type=Path,default=Path("output/nba_store.sqlite3"))
    ap.add_argument("--max-age-hours",type=float,default=12)
    a=ap.parse_args()
    report_path=a.dir/"store_validation.json"
    report_path.unlink(missing_ok=True)
    try:
        if a.export.resolve()==a.database.resolve():
            raise ValueError("export must not replace the persistent database")
        result=import_certified(a.dir,a.database,a.target_date,max_age_hours=a.max_age_hours)
        export_database(a.database,a.export)
        result.update({"schema_version":DB_VERSION,"target_nba_date":a.target_date.isoformat(),
                       "database_sha256":sha256(a.export),"public_nba_data_only":True})
        atomic_json(report_path,result)
        print(json.dumps(result,indent=2))
    except (ValueError,KeyError,TypeError,OSError,sqlite3.Error) as exc:
        atomic_json(report_path,{"status":"FAILED","error":str(exc)})
        raise SystemExit(f"NBA STORE BLOCKED: {exc}") from None


if __name__=="__main__":
    main()
