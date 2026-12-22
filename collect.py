#!/usr/bin/env python3
"""NBA collector v2: validated incremental box scores and a separate daily slate gate."""
import argparse
import csv
import hashlib
import json
import math
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

BASE = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
START = date(2026, 10, 1)
END = date(2027, 6, 30)
NBA_TZ = ZoneInfo("America/New_York")
SCHEMA_VERSION = 2
COLUMNS = ["game_id", "game_date_utc", "athlete_id", "player", "team", "opponent", "minutes",
           "fgm", "fga", "ftm", "fta", "3pm", "3pa", "oreb", "dreb", "reb",
           "ast", "stl", "blk", "to", "pts", "fg_pct", "ft_pct", "three_pct"]
REQUIRED = ("fgm", "fga", "ftm", "fta", "3pm", "3pa", "oreb", "dreb", "reb",
            "ast", "stl", "blk", "to", "pts")
GAME_COLUMNS = ["game_id", "date_utc", "name", "completed", "nba_date", "status",
                "boxscore_validated"]
TERMINAL_EXCLUDED = {"STATUS_CANCELED", "STATUS_CANCELLED", "STATUS_POSTPONED"}
CORRECTION_DAYS = 7
CORRECTION_HOURS = 12
UNKNOWN_MINUTE_MARKERS = {"-", "--"}


def utcnow():
    return datetime.now(timezone.utc)


def timestamp(value):
    result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return result.astimezone(timezone.utc)


def nba_date(game):
    return timestamp(game["date"]).astimezone(NBA_TZ).date()


def fetch(path, params):
    url = BASE + "/" + path + "?" + urlencode(params)
    for attempt in range(5):
        try:
            req = Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; fantasy-data-collector/2.0)",
                                         "Accept": "application/json"})
            with urlopen(req, timeout=30) as response:
                return json.load(response)
        except Exception as exc:
            if attempt == 4:
                raise RuntimeError(f"Failed {path}: {exc}") from exc
            time.sleep(min(20, 2 ** attempt))
    raise AssertionError("unreachable")


def game_status(game):
    status = game.get("status", {}).get("type", {})
    if status.get("name") in TERMINAL_EXCLUDED:
        return "excluded"
    if status.get("completed") is True and status.get("state") in (None, "post"):
        # Explicitly reject a postponed/canceled/suspended flag masquerading as final.
        if status.get("name") in ("STATUS_SUSPENDED", "STATUS_DELAYED"):
            return "pending"
        return "final"
    if status.get("state") in ("pre", "in") or status.get("completed") is False:
        return "pending"
    return "unknown"


def integer(value):
    if isinstance(value, bool):
        raise ValueError("boolean is not a statistic")
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"invalid counting statistic: {value!r}") from None
    if not math.isfinite(n) or n < 0 or not n.is_integer():
        raise ValueError(f"invalid counting statistic: {value!r}")
    return int(n)


def pair(value):
    parts = str(value or "").split("-")
    if len(parts) != 2:
        raise ValueError(f"invalid made-attempted statistic: {value!r}")
    return tuple(integer(p) for p in parts)


def scoreboard_scores(game):
    competitions = game.get("competitions")
    if not isinstance(competitions, list) or len(competitions) != 1:
        raise ValueError("expected one scoreboard competition")
    competitors = competitions[0].get("competitors", [])
    if len(competitors) != 2:
        raise ValueError("expected two scoreboard teams")
    scores = {}
    for team in competitors:
        abbreviation = team.get("team", {}).get("abbreviation")
        if not abbreviation or abbreviation in scores:
            raise ValueError("invalid or duplicate scoreboard team")
        scores[abbreviation] = integer(team.get("score"))
    return scores


def unverified_participation(row):
    """An explicit minutes placeholder plus a fully reported zero counting line.
    No appearance is inferred; preserve this row separately from per-game inputs.
    """
    return (str(row.get("minutes")) in UNKNOWN_MINUTE_MARKERS
            and all(integer(row.get(k)) == 0 for k in REQUIRED))


def validate_rows(game, rows):
    """Validate all player rows, arithmetic, identity and team scoring totals."""
    expected = scoreboard_scores(game)
    totals = {team: 0 for team in expected}
    counts = {team: 0 for team in expected}
    seen = set()
    if not isinstance(rows, list) or not rows:
        raise ValueError("empty player box score")
    for r in rows:
        if not isinstance(r, dict) or not set(COLUMNS).issubset(r):
            raise ValueError("missing player row columns")
        if str(r["game_id"]) != str(game["id"]) or timestamp(r["game_date_utc"]) != timestamp(game["date"]):
            raise ValueError("wrong game identity or start")
        athlete = str(r["athlete_id"] or "")
        if not athlete or athlete in seen or not str(r["player"] or "").strip():
            raise ValueError("missing or duplicate player identity")
        seen.add(athlete)
        team, opponent = r["team"], r["opponent"]
        if team not in expected or opponent not in expected or team == opponent:
            raise ValueError("wrong player team or opponent")
        if r["minutes"] is None or not str(r["minutes"]).strip():
            raise ValueError("missing player minutes")
        minutes = str(r["minutes"])
        uncertain = unverified_participation(r)
        try:
            parts = minutes.split(":")
            if uncertain:
                pass
            elif minutes in UNKNOWN_MINUTE_MARKERS:
                raise ValueError()
            elif len(parts) == 2:
                m, s = (integer(p) for p in parts)
                if s >= 60:
                    raise ValueError()
            elif len(parts) == 1:
                if not math.isfinite(float(minutes)) or float(minutes) < 0:
                    raise ValueError()
            else:
                raise ValueError()
        except (ValueError, TypeError):
            raise ValueError("invalid player minutes") from None
        n = {k: integer(r[k]) for k in REQUIRED}

        if (n["fgm"] > n["fga"] or n["ftm"] > n["fta"] or n["3pm"] > n["3pa"]
                or n["3pm"] > n["fgm"] or n["3pa"] > n["fga"]):
            raise ValueError("invalid shooting totals")
        if n["oreb"] + n["dreb"] != n["reb"]:
            raise ValueError("rebound totals inconsistent")
        if 2 * n["fgm"] + n["3pm"] + n["ftm"] != n["pts"]:
            raise ValueError("player points inconsistent")
        for ratio, made, attempted in (("fg_pct", "fgm", "fga"), ("ft_pct", "ftm", "fta"),
                                        ("three_pct", "3pm", "3pa")):
            expected_ratio = round(n[made] / n[attempted], 6) if n[attempted] else None
            if r[ratio] != expected_ratio:
                raise ValueError("invalid shooting percentage")
        totals[team] += n["pts"]
        counts[team] += int(not uncertain)
    if any(n == 0 for n in counts.values()) or totals != expected:
        raise ValueError(f"player points do not reconcile to scoreboard: {totals} != {expected}")


def rows_from_summary(game, summary):
    teams = summary.get("boxscore", {}).get("players", [])
    if len(teams) != 2:
        raise ValueError("missing two team player blocks")
    rows = []
    for block in teams:
        team = block.get("team", {}).get("abbreviation")
        opponent = next(t.get("team", {}).get("abbreviation") for t in teams if t is not block)
        statistics = block.get("statistics", [])
        if not statistics:
            raise ValueError("missing team player statistics")
        for group in statistics:
            labels = [str(x).upper() for x in group.get("labels", [])]
            for athlete in group.get("athletes", []):
                if athlete.get("didNotPlay") or athlete.get("didNotDress"):
                    continue
                stats = athlete.get("stats", [])
                if not stats or len(stats) != len(labels) or len(set(labels)) != len(labels):
                    raise ValueError("unmarked missing or malformed active player statistics")
                d = dict(zip(labels, stats))
                person = athlete.get("athlete", {})
                fgm, fga = pair(d.get("FG"))
                threem, threea = pair(d.get("3PT"))
                ftm, fta = pair(d.get("FT"))
                row = {
                    "game_id": str(game["id"]), "game_date_utc": game["date"],
                    "athlete_id": str(person.get("id") or ""), "player": person.get("displayName"),
                    "team": team, "opponent": opponent, "minutes": d.get("MIN"),
                    "fgm": fgm, "fga": fga, "ftm": ftm, "fta": fta, "3pm": threem, "3pa": threea,
                    **{key: integer(d.get(label)) for key, label in
                       (("oreb", "OREB"), ("dreb", "DREB"), ("reb", "REB"), ("ast", "AST"),
                        ("stl", "STL"), ("blk", "BLK"), ("to", "TO"), ("pts", "PTS"))},
                    "fg_pct": round(fgm / fga, 6) if fga else None,
                    "ft_pct": round(ftm / fta, 6) if fta else None,
                    "three_pct": round(threem / threea, 6) if threea else None,
                }
                rows.append(row)
    validate_rows(game, rows)
    return rows


def atomic_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, allow_nan=False), encoding="utf-8")
    tmp.replace(path)


def write_csv(path, records, columns):
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)
    tmp.replace(path)


def sha256(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def read_cache(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("schema_version") != SCHEMA_VERSION or not isinstance(data.get("games"), dict):
            return {}, "cache schema mismatch; rebuilding"
        return data["games"], None
    except FileNotFoundError:
        return {}, None
    except (ValueError, OSError, AttributeError):
        return {}, "cache unreadable; rebuilding"


def validate_cache_entry(game, entry, now, correction_days, correction_hours, force_refresh):
    if force_refresh or not isinstance(entry, dict):
        return False
    try:
        collected_at = timestamp(entry["fetched_utc"])
        if collected_at > now or collected_at < timestamp(game["date"]):
            return False
        validate_rows(game, entry["rows"])
        recent = (now.astimezone(NBA_TZ).date() - nba_date(game)).days <= correction_days
        if recent and now - collected_at >= timedelta(hours=correction_hours):
            return False
        return True
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def discover(start, end, fetcher, pause):
    games = {}
    day = start
    while day <= end:
        payload = fetcher("scoreboard", {"dates": day.strftime("%Y%m%d"), "limit": 100})
        if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
            raise ValueError(f"invalid scoreboard payload for {day}")
        if len(payload["events"]) >= 100:
            raise ValueError(f"scoreboard may be truncated for {day}")
        for event in payload["events"]:
            season_type = event.get("season", {}).get("type")
            if season_type is None:
                raise ValueError("missing season type in scoreboard")
            if str(season_type) != "2":
                continue
            game_id = str(event.get("id") or "")
            if not game_id or not game_id.isdigit():
                raise ValueError("missing/invalid game ID")
            event_date = nba_date(event)
            if event_date < start or event_date > end:
                continue
            if game_id in games:
                if timestamp(games[game_id]["date"]) != timestamp(event["date"]):
                    raise ValueError(f"conflicting scheduled dates for game {game_id}")
                if game_status(games[game_id]) == "final" and game_status(event) != "final":
                    raise ValueError(f"conflicting game status for {game_id}")
            games[game_id] = event
        day += timedelta(days=1)
        pause(0.15)
    return games


def collect(out, cache_path, now=None, target_date=None, correction_days=CORRECTION_DAYS,
            correction_hours=CORRECTION_HOURS, force_refresh=False, fetcher=fetch,
            pause=time.sleep, season_start=START, season_end=END, clock=utcnow):
    """Return manifest. Partial slates are valid diagnostics, not post-game releases."""
    now = now or clock()
    now = timestamp(now)
    local_today = now.astimezone(NBA_TZ).date()
    scan_end = min(local_today, season_end)
    if correction_days < 0 or correction_hours <= 0:
        raise ValueError("invalid correction window")
    if target_date is not None and not season_start <= target_date <= scan_end:
        raise ValueError("target date must be within the season and not in the future")
    out.mkdir(parents=True, exist_ok=True)
    for file in ("coverage.json", "games.csv", "player_game_logs.csv", "unverified_participation.csv"):
        (out / file).unlink(missing_ok=True)
    cache, cache_warning = read_cache(cache_path)
    warnings = [cache_warning] if cache_warning else []
    errors = []
    failed = {}
    games = {}
    new_cache = dict(cache)
    records = []
    participation_unknown = []
    valid_ids = set()
    origin = {"reused": 0, "downloaded": 0}
    schedule_complete = False
    cache_written = False
    chosen = target_date
    try:
        if scan_end < season_start:
            raise ValueError("season has not started")
        games = discover(season_start, scan_end, fetcher, pause)
        schedule_complete = True
        if not games:
            errors.append("No regular-season games found")
    except Exception as exc:
        errors.append(f"Schedule discovery failed: {exc}")
    if schedule_complete:
        previously_final = set(cache)
        missing_cached = previously_final - set(games)
        if missing_cached:
            errors.append(f"Previously validated game IDs missing from schedule: {sorted(missing_cached)}")
        for gid in previously_final & set(games):
            if game_status(games[gid]) != "final":
                errors.append(f"Previously validated final game no longer final: {gid}")
        unknown = [gid for gid, game in games.items() if game_status(game) == "unknown"]
        if unknown:
            errors.append(f"Unknown status for scheduled games: {unknown}")
        if chosen is None:
            started = [nba_date(game) for game in games.values()
                       if timestamp(game["date"]) <= now]
            chosen = max(started) if started else None
        for gid, game in sorted(games.items(), key=lambda kv: (kv[1]["date"], kv[0])):
            if game_status(game) != "final":
                continue
            entry = cache.get(gid)
            if validate_cache_entry(game, entry, now, correction_days, correction_hours, force_refresh):
                rows = entry["rows"]
                origin["reused"] += 1
            else:
                try:
                    rows = rows_from_summary(game, fetcher("summary", {"event": gid}))
                    fetched_at = max(now, timestamp(clock()))
                    new_cache[gid] = {"fetched_utc": fetched_at.isoformat(), "rows": rows}
                    origin["downloaded"] += 1
                except Exception as exc:
                    failed[gid] = str(exc)
                    # Never silently fall back to an old box score when a required update fails.
                    continue
                finally:
                    pause(0.2)
            for row in rows:
                if unverified_participation(row):
                    participation_unknown.append(row)
                else:
                    records.append(row)
            valid_ids.add(gid)
        try:
            atomic_json(cache_path, {"schema_version": SCHEMA_VERSION, "games": new_cache})
            cache_written = True
        except OSError as exc:
            errors.append(f"Could not persist collector cache: {exc}")
    finals = {gid for gid, game in games.items() if game_status(game) == "final"}
    all_rows = records + participation_unknown
    keys = [(r["game_id"], r["athlete_id"]) for r in all_rows]
    duplicates = len(keys) - len(set(keys))
    missing = sum(any(r.get(k) is None for k in REQUIRED) for r in all_rows)
    history_ok = bool(schedule_complete and games and not errors and not failed and not duplicates
                      and not missing and valid_ids == finals)
    slate = {gid: game_status(game) for gid, game in games.items() if nba_date(game) == chosen}
    slate_final = {gid for gid, status in slate.items() if status == "final"}
    slate_pending = {gid for gid, status in slate.items() if status in ("pending", "unknown")}
    slate_excluded = {gid for gid, status in slate.items() if status == "excluded"}
    slate_ok = bool(slate_final and not slate_pending and slate_final <= valid_ids)
    age_days = (local_today - chosen).days if chosen is not None else None
    stale = target_date is None and (age_days is None or age_days > 3)
    if not history_ok:
        status = "FAILED"
    elif not slate or not slate_final and not slate_pending:
        status = "NO_SLATE"
    elif not slate_ok:
        status = "PARTIAL_SLATE"
    elif stale:
        status = "STALE"
    else:
        status = "READY"
    # Certification of a particular slate does not imply a season has finalized.
    # 'complete' is a conservative backward-compatible alias for post_game_ready.
    ready = status == "READY"
    if participation_unknown:
        warnings.append(f"{len(participation_unknown)} complete zero-stat rows have unverified minutes; excluded from player game logs")
    write_csv(out / "player_game_logs.csv", records, COLUMNS)
    write_csv(out / "unverified_participation.csv", participation_unknown, COLUMNS)
    write_csv(out / "games.csv", [
        {"game_id": gid, "date_utc": game["date"], "name": game.get("name", ""),
         "completed": game_status(game) == "final", "nba_date": nba_date(game).isoformat(),
         "status": game_status(game), "boxscore_validated": gid in valid_ids}
        for gid, game in sorted(games.items(), key=lambda kv: (kv[1]["date"], kv[0]))
    ], GAME_COLUMNS)
    generated = max(now, timestamp(clock()))
    manifest = {
        "schema_version": SCHEMA_VERSION, "generated_utc": generated.isoformat(),
        "collection_started_utc": now.isoformat(), "source": "ESPN unofficial API",
        "status": status, "post_game_ready": ready, "complete": ready,
        "history_integrity_complete": history_ok, "schedule_discovery_complete": schedule_complete,
        "target_nba_date": chosen.isoformat() if chosen else None, "target_selection": "explicit" if target_date else "latest_started",
        "schedule_through_nba_date": scan_end.isoformat(), "timezone": str(NBA_TZ),
        "target_slate": {"scheduled_games": len(slate), "final_games": len(slate_final),
                          "validated_final_games": len(slate_final & valid_ids),
                          "pending_games": len(slate_pending), "excluded_games": len(slate_excluded),
                          "pending_game_ids": sorted(slate_pending), "excluded_game_ids": sorted(slate_excluded)},
        "schedule_games": len(games), "completed_games": len(finals), "parsed_games": len(valid_ids),
        "player_game_rows": len(records), "unverified_participation_rows": len(participation_unknown),
        "duplicate_player_game_rows": duplicates,
        "rows_missing_required_stats": missing, "failed_games": failed,
        "cache": {"reused_games": origin["reused"], "downloaded_games": origin["downloaded"],
                  "correction_days": correction_days, "correction_hours": correction_hours,
                  "force_refresh": force_refresh, "persisted": cache_written},
        "errors": errors, "warnings": warnings, "artifact_sha256": {
            "games.csv": sha256(out / "games.csv"), "player_game_logs.csv": sha256(out / "player_game_logs.csv"),
            "unverified_participation.csv": sha256(out / "unverified_participation.csv")}
    }
    atomic_json(out / "coverage.json", manifest)
    return manifest


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=Path("output"))
    ap.add_argument("--cache", type=Path, default=Path("collector-cache/games.json"))
    ap.add_argument("--target-date", type=date.fromisoformat, help="NBA slate date in America/New_York")
    ap.add_argument("--correction-days", type=int, default=CORRECTION_DAYS)
    ap.add_argument("--correction-hours", type=float, default=CORRECTION_HOURS)
    ap.add_argument("--force-refresh", action="store_true")
    ap.add_argument("--require-ready", action="store_true", help="Exit non-zero for any uncertified slate")
    args = ap.parse_args()
    result = collect(args.out, args.cache, target_date=args.target_date, correction_days=args.correction_days,
                     correction_hours=args.correction_hours, force_refresh=args.force_refresh)
    print(json.dumps(result, indent=2))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            print("ready=" + str(result["post_game_ready"]).lower(), file=f)
            print("status=" + result["status"], file=f)
            print("target_date=" + (result["target_nba_date"] or ""), file=f)
            print("cache_safe=" + str(result["cache"]["persisted"]).lower(), file=f)
    if result["status"] == "FAILED" or args.require_ready and not result["post_game_ready"]:
        raise SystemExit("Collector quality gate blocked release: " + result["status"])


if __name__ == "__main__":
    main()
