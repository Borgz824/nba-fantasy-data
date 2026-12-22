import json
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from contextlib import closing

from collect import collect
from player_store import import_certified, load_game_logs, export_database, connect
from test_collect import game, summary, nba_date, NOW, D, START
from bridge import load_stats


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.db=self.root/"store.sqlite3"

    def artifact(self, label, games, now=NOW, summaries=None):
        out=self.root/label
        summaries=summaries or {}
        def fetch(endpoint,params):
            if endpoint=="scoreboard":
                return {"events":[g for g in games if nba_date(g).strftime("%Y%m%d")==params["dates"]]}
            g=next(g for g in games if g["id"]==params["event"])
            return summaries.get(g["id"],summary(g))
        collect(out,self.root/(label+"-cache.json"),now=now,target_date=D,fetcher=fetch,pause=lambda _:None,
                season_start=START,clock=lambda:now)
        return out

    def test_certified_idempotent_import_and_read(self):
        artifact=self.artifact("one",[game()])
        a=import_certified(artifact,self.db,D,now=NOW)
        self.assertEqual(a["new_games"],1)
        self.assertEqual(a["player_game_rows"],2)
        b=import_certified(artifact,self.db,D,now=NOW)
        self.assertEqual(b["status"],"ALREADY_IMPORTED")
        self.assertEqual(len(load_game_logs(self.db)),2)
        self.assertEqual(len(load_stats(self.db)),2)
        with closing(connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM imports").fetchone()[0],1)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM changes").fetchone()[0],1)

    def test_newer_snapshot_replaces_corrected_rows_and_audits(self):
        self.test_certified_idempotent_import_and_read()
        changed=game(scores=(4,3))
        upd=summary(changed)
        upd["boxscore"]["players"][0]["statistics"][0]["athletes"][0]["stats"][1]="2-2"
        upd["boxscore"]["players"][0]["statistics"][0]["athletes"][0]["stats"][-1]="4"
        later=NOW+timedelta(hours=1)
        art=self.artifact("corrected",[changed,game("2","2026-12-22T03:00Z")],later,{"1":upd})
        r=import_certified(art,self.db,D,now=later)
        self.assertEqual((r["new_games"],r["updated_games"],r["player_game_rows"]),(1,1,4))
        with closing(connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT pts FROM player_games WHERE game_id='1' AND athlete_id='10'").fetchone()[0],4)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM changes WHERE kind='update'").fetchone()[0],1)

    def test_unchanged_new_capture_does_not_duplicate(self):
        self.test_certified_idempotent_import_and_read()
        later=NOW+timedelta(hours=1)
        r=import_certified(self.artifact("newer",[game()],later),self.db,D,now=later)
        self.assertEqual(r["unchanged_games"],1)
        with closing(connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM changes").fetchone()[0],1)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM imports").fetchone()[0],2)

    def test_older_capture_and_missing_finals_fail_closed(self):
        later=NOW+timedelta(hours=2)
        new=self.artifact("new",[game(),game("2","2026-12-22T03:00Z")],later)
        import_certified(new,self.db,D,now=later)
        old=self.artifact("old",[game()],NOW)
        with self.assertRaisesRegex(ValueError,"older or conflicting"):
            import_certified(old,self.db,D,now=later)
        newest=later+timedelta(hours=1)
        omission=self.artifact("omitted",[game()],newest)
        with self.assertRaisesRegex(ValueError,"omits"):
            import_certified(omission,self.db,D,now=newest)
        self.assertEqual(len(load_game_logs(self.db)),4)

    def test_older_previous_import_cannot_be_republished(self):
        first=self.artifact("first",[game()])
        import_certified(first,self.db,D,now=NOW)
        later=NOW+timedelta(hours=1)
        import_certified(self.artifact("latest",[game()],later),self.db,D,now=later)
        with self.assertRaisesRegex(ValueError,"previously imported"):
            import_certified(first,self.db,D,now=later)

    def test_read_does_not_initialize_unrecognized_db(self):
        self.db.touch()
        with self.assertRaisesRegex(ValueError,"unsupported"):
            load_game_logs(self.db)
        self.assertEqual(self.db.stat().st_size,0)

    def test_nonfinal_disappearance_is_flagged_not_retained_as_upcoming(self):
        pending=game("2","2026-12-23T00:00Z",final=False,state="pre")
        later=NOW+timedelta(days=1)
        first=self.artifact("first",[game(),pending],later)
        import_certified(first,self.db,D,now=later)
        newest=later+timedelta(hours=1)
        result=import_certified(self.artifact("second",[game()],newest),self.db,D,now=newest)
        self.assertEqual(result["retired_nonfinal_events"],1)
        with closing(connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT status FROM games WHERE game_id='2'").fetchone()[0],"not_in_latest_schedule")

    def test_partial_or_tampered_artifact_rejected(self):
        incomplete=self.artifact("partial",[game(),game("2","2026-12-22T03:00Z",final=False)])
        with self.assertRaises(ValueError):
            import_certified(incomplete,self.db,D,now=NOW)
        self.assertFalse(self.db.exists())
        good=self.artifact("good",[game()])
        (good/"player_game_logs.csv").write_text("tampered")
        with self.assertRaisesRegex(ValueError,"checksum"):
            import_certified(good,self.db,D,now=NOW)
        self.assertFalse(self.db.exists())

    def test_export_and_unknown_participation_is_not_game_log(self):
        g=game();s=summary(g)
        s["boxscore"]["players"][0]["statistics"][0]["athletes"].append(
            {"athlete":{"id":"30","displayName":"Unknown"},"stats":["--","0-0","0-0","0-0"]+["0"]*8})
        art=self.artifact("unknown",[g],summaries={"1":s})
        result=import_certified(art,self.db,D,now=NOW)
        self.assertEqual(result["unknown_participation_rows"],1)
        copy_path=self.root/"public.sqlite3"
        export_database(self.db,copy_path)
        self.assertEqual(len(load_game_logs(copy_path)),2)
        with closing(connect(copy_path)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM unknown_participation").fetchone()[0],1)

    def test_unsupported_db_not_overwritten(self):
        with sqlite3.connect(self.db) as db:
            db.execute("CREATE TABLE unrelated(x)")
        with self.assertRaisesRegex(ValueError,"unrecognized"):
            import_certified(self.artifact("good",[game()]),self.db,D,now=NOW)
        with sqlite3.connect(self.db) as db:
            self.assertTrue(db.execute("SELECT name FROM sqlite_master WHERE name='unrelated'").fetchone())


if __name__=="__main__":
    unittest.main()
