#!/usr/bin/env python3
"""Consumer-side verification of a certified NBA post-game artifact.

Require the intended US Eastern NBA date explicitly, not merely the latest ZIP.
"""
import argparse
import csv
import json
from datetime import date, timedelta
from pathlib import Path

from collect import SCHEMA_VERSION, sha256, timestamp, utcnow, unverified_participation


def verify_ready(directory, expected_date, now=None, max_age_hours=12):
    if max_age_hours <= 0:
        raise ValueError("max_age_hours must be positive")
    manifest = json.loads((directory / "coverage.json").read_text(encoding="utf-8"))
    if (manifest.get("schema_version") != SCHEMA_VERSION
            or manifest.get("status") != "READY"
            or manifest.get("post_game_ready") is not True
            or manifest.get("history_integrity_complete") is not True
            or manifest.get("schedule_discovery_complete") is not True):
        raise ValueError("artifact is not a certified post-game release")
    if manifest.get("target_nba_date") != expected_date.isoformat():
        raise ValueError("artifact covers a different NBA date")
    now = timestamp(now or utcnow())
    age = now - timestamp(manifest["generated_utc"])
    if age < timedelta(0) or age > timedelta(hours=max_age_hours):
        raise ValueError("artifact is stale or has a future generation timestamp")
    slate = manifest["target_slate"]
    if (slate["final_games"] <= 0 or slate["validated_final_games"] != slate["final_games"]
            or slate["pending_games"] != 0
            or slate["scheduled_games"] != slate["final_games"] + slate["excluded_games"]
            or manifest["parsed_games"] != manifest["completed_games"]
            or manifest["failed_games"] or manifest["errors"]
            or manifest["duplicate_player_game_rows"] != 0
            or manifest["rows_missing_required_stats"] != 0):
        raise ValueError("manifest validation failed")
    for name in ("games.csv", "player_game_logs.csv", "unverified_participation.csv"):
        if sha256(directory / name) != manifest["artifact_sha256"].get(name):
            raise ValueError("artifact checksum mismatch: " + name)
    with (directory / "games.csv").open(newline="", encoding="utf-8") as f:
        games = list(csv.DictReader(f))
    with (directory / "player_game_logs.csv").open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    with (directory / "unverified_participation.csv").open(newline="", encoding="utf-8") as f:
        uncertain = list(csv.DictReader(f))
    if (len(games) != manifest["schedule_games"] or len(rows) != manifest["player_game_rows"]
            or len(uncertain) != manifest["unverified_participation_rows"]):
        raise ValueError("artifact row counts do not match manifest")
    if len({g["game_id"] for g in games}) != len(games):
        raise ValueError("duplicate scheduled game IDs")
    game_ids = {g["game_id"] for g in games if g["completed"] == "True"}
    if (any(unverified_participation(r) for r in rows) or
            any(not unverified_participation(r) or r["game_id"] not in game_ids for r in uncertain)):
        raise ValueError("unverified participation separation failed")
    all_rows = rows + uncertain
    if (len(game_ids) != manifest["completed_games"] or
            {r["game_id"] for r in rows} != game_ids or
            len({(r["game_id"], r["athlete_id"]) for r in all_rows}) != len(all_rows)):
        raise ValueError("completed game or player identity mismatch")
    slate_games = [g for g in games if g["nba_date"] == expected_date.isoformat()]
    observed_final = [g for g in slate_games if g["status"] == "final"]
    if (len(slate_games) != slate["scheduled_games"]
            or len(observed_final) != slate["final_games"]
            or sum(g["status"] == "excluded" for g in slate_games) != slate["excluded_games"]
            or any(g["boxscore_validated"] != "True" for g in observed_final)):
        raise ValueError("target slate does not reconcile")
    return manifest


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dir", type=Path, default=Path("output"))
    ap.add_argument("--target-date", type=date.fromisoformat, required=True)
    ap.add_argument("--max-age-hours", type=float, default=12)
    a = ap.parse_args()
    try:
        m = verify_ready(a.dir, a.target_date, max_age_hours=a.max_age_hours)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise SystemExit(f"POST-GAME RELEASE BLOCKED: {exc}") from None
    print(f"POST-GAME READY: {m['target_nba_date']}, "
          f"{m['target_slate']['validated_final_games']}/{m['target_slate']['final_games']} final games verified")


if __name__ == "__main__":
    main()
