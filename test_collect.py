"""Offline game-day, box-score, cache and release-gate regressions."""
import copy
import csv
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from collect import collect, game_status, nba_date, rows_from_summary, SCHEMA_VERSION
from quality_gate import verify_ready


D = date(2026, 12, 21)
START = D - timedelta(days=1)
NOW = datetime(2026, 12, 22, 4, 0, tzinfo=timezone.utc)
LABELS = ["MIN", "FG", "3PT", "FT", "OREB", "DREB", "REB", "AST", "STL", "BLK", "TO", "PTS"]


def game(gid="1", dt="2026-12-22T00:00Z", final=True, name=None, state=None, scores=(2, 3)):
    return {"id": gid, "date": dt, "name": "A at B", "season": {"type": 2},
            "status": {"type": {"completed": final, "name": name or ("STATUS_FINAL" if final else "STATUS_IN_PROGRESS"),
                                "state": state or ("post" if final else "in")}},
            "competitions": [{"competitors": [
                {"team": {"abbreviation": "AAA"}, "score": str(scores[0])},
                {"team": {"abbreviation": "BBB"}, "score": str(scores[1])}]}]}


def summary(g):
    return {"boxscore": {"players": [
        {"team": {"abbreviation": "AAA"}, "statistics": [{"labels": LABELS, "athletes": [
            {"athlete": {"id": "10", "displayName": "Player A"},
             "stats": ["15", "1-2", "0-1", "0-0", "1", "2", "3", "1", "0", "0", "0", "2"]},
            {"didNotPlay": True, "athlete": {"id": "11", "displayName": "Inactive"}}
        ]}]},
        {"team": {"abbreviation": "BBB"}, "statistics": [{"labels": LABELS, "athletes": [
            {"athlete": {"id": "20", "displayName": "Player B"},
             "stats": ["20:10", "1-2", "1-1", "0-0", "0", "1", "1", "2", "0", "1", "0", "3"]}
        ]}]}
    ]}}


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.out = self.root / "output"
        self.cache = self.root / "cache" / "games.json"

    def run_collect(self, games, now=NOW, target=D, summaries=None, fail=None,
                    force=False, correction_days=7, hours=12):
        summaries = summaries or {}
        def request(endpoint, params):
            if endpoint == "scoreboard":
                d = date.fromisoformat(f"{params['dates'][:4]}-{params['dates'][4:6]}-{params['dates'][6:]}")
                return {"events": [g for g in games if nba_date(g) == d]}
            gid = params["event"]
            if gid == fail:
                raise RuntimeError("source unavailable")
            g = next(g for g in games if g["id"] == gid)
            return summaries.get(gid, summary(g))
        fetcher = Mock(side_effect=request)
        result = collect(self.out, self.cache, now=now, target_date=target,
                         correction_days=correction_days, correction_hours=hours, force_refresh=force,
                         fetcher=fetcher, pause=lambda _: None, season_start=START,
                         clock=lambda: now)
        calls = [call.args[1]["event"] for call in fetcher.call_args_list if call.args[0] == "summary"]
        return result, calls

    def test_partial_slate_not_certified_even_all_finals_parsed(self):
        result, calls = self.run_collect([game(), game("2", "2026-12-22T03:30Z", final=False)])
        self.assertEqual(result["status"], "PARTIAL_SLATE")
        self.assertTrue(result["history_integrity_complete"])
        self.assertFalse(result["complete"])
        self.assertFalse(result["post_game_ready"])
        self.assertEqual(result["target_slate"]["pending_game_ids"], ["2"])
        self.assertEqual(calls, ["1"])
        with self.assertRaisesRegex(ValueError, "not a certified"):
            verify_ready(self.out, D, now=NOW)

    def test_late_game_completion_recovers_without_refetching_recent_cache(self):
        self.run_collect([game(), game("2", "2026-12-22T03:30Z", final=False)])
        later = NOW + timedelta(hours=2)
        result, calls = self.run_collect([game(), game("2", "2026-12-22T03:30Z")], now=later)
        self.assertEqual(calls, ["2"])
        self.assertEqual(result["cache"]["reused_games"], 1)
        self.assertEqual(result["status"], "READY")
        self.assertEqual(result["target_slate"]["validated_final_games"], 2)
        self.assertTrue(verify_ready(self.out, D, now=later)["post_game_ready"])

    def test_cross_midnight_utc_same_eastern_slate(self):
        self.assertEqual(nba_date(game()), D)
        self.assertEqual(nba_date(game("2", "2026-12-22T04:30Z")), D)
        result, _ = self.run_collect([game(), game("2", "2026-12-22T04:30Z")], now=NOW + timedelta(hours=3), target=None)
        self.assertEqual(result["target_nba_date"], D.isoformat())
        self.assertEqual(result["target_slate"]["final_games"], 2)

    def test_pregame_selects_previous_started_slate(self):
        now = datetime(2026, 12, 22, 19, 0, tzinfo=timezone.utc)
        scheduled = game("2", "2026-12-23T00:00Z", final=False, state="pre", name="STATUS_SCHEDULED")
        result, _ = self.run_collect([game(), scheduled], now=now, target=None)
        self.assertEqual(result["target_nba_date"], D.isoformat())
        self.assertTrue(result["post_game_ready"])

    def test_latest_slate_started_pending_blocks_old_complete_slate(self):
        now = datetime(2026, 12, 23, 1, 0, tzinfo=timezone.utc)
        result, _ = self.run_collect([game(), game("2", "2026-12-23T00:00Z", final=False)], now=now, target=None)
        self.assertEqual(result["target_nba_date"], "2026-12-22")
        self.assertEqual(result["status"], "PARTIAL_SLATE")

    def test_postponed_and_cancelled_are_excluded_not_parsed(self):
        result, calls = self.run_collect([game(), game("2", name="STATUS_POSTPONED"),
                                         game("3", name="STATUS_CANCELED")])
        self.assertTrue(result["post_game_ready"])
        self.assertEqual(result["target_slate"]["excluded_games"], 2)
        self.assertEqual(calls, ["1"])
        verify_ready(self.out, D, now=NOW)

    def test_all_excluded_means_no_slate(self):
        result, _ = self.run_collect([game(name="STATUS_POSTPONED")])
        self.assertEqual(result["status"], "NO_SLATE")

    def test_auto_selected_old_data_is_stale(self):
        result, _ = self.run_collect([game()], now=NOW + timedelta(days=5), target=None)
        self.assertEqual(result["status"], "STALE")

    def test_old_slate_explicitly_requested_may_be_certified(self):
        result, _ = self.run_collect([game()], now=NOW + timedelta(days=5), target=D)
        self.assertEqual(result["status"], "READY")
        self.assertEqual(result["target_selection"], "explicit")

    def test_recent_cache_is_refreshed_after_correction_window(self):
        self.run_collect([game()])
        result, calls = self.run_collect([game()], now=NOW + timedelta(hours=13))
        self.assertEqual(calls, ["1"])
        self.assertEqual(result["cache"]["downloaded_games"], 1)

    def test_old_cache_reused_but_force_refresh_reloads(self):
        older = game("1", "2026-12-21T00:00Z")
        self.run_collect([older], target=START)
        later = NOW + timedelta(days=9)
        report, calls = self.run_collect([older], target=START, now=later)
        self.assertEqual(calls, [])
        self.assertEqual(report["cache"]["reused_games"], 1)
        _, calls = self.run_collect([older], target=START, now=later, force=True)
        self.assertEqual(calls, ["1"])

    def test_changed_score_reloads_cached_game(self):
        g = game()
        self.run_collect([g])
        changed = game(scores=(4, 3))
        updated = summary(changed)
        updated["boxscore"]["players"][0]["statistics"][0]["athletes"][0]["stats"][1] = "2-2"
        updated["boxscore"]["players"][0]["statistics"][0]["athletes"][0]["stats"][-1] = "4"
        result, calls = self.run_collect([changed], summaries={"1": updated}, now=NOW + timedelta(minutes=10))
        self.assertEqual(calls, ["1"])
        self.assertEqual(result["status"], "READY")

    def test_corrupted_cache_row_reloaded(self):
        self.run_collect([game()])
        cache = json.loads(self.cache.read_text())
        cache["games"]["1"]["rows"][0]["oreb"] = 77
        self.cache.write_text(json.dumps(cache))
        result, calls = self.run_collect([game()], now=NOW + timedelta(minutes=5))
        self.assertEqual(calls, ["1"])
        self.assertTrue(result["post_game_ready"])

    def test_failed_correction_does_not_silently_use_old_box(self):
        self.run_collect([game()])
        result, calls = self.run_collect([game()], now=NOW + timedelta(hours=13), fail="1")
        self.assertEqual(calls, ["1"])
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["parsed_games"], 0)
        self.assertIn("1", result["failed_games"])

    def test_missing_historical_final_blocks_release(self):
        self.run_collect([game(), game("2", "2026-12-21T00:00Z")])
        result, _ = self.run_collect([game()], now=NOW + timedelta(minutes=1))
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("Previously validated game IDs missing", result["errors"][0])

    def test_schedule_failure_writes_failed_manifest(self):
        def fail(*_):
            raise RuntimeError("scoreboard unreachable")
        result = collect(self.out, self.cache, now=NOW, fetcher=fail, pause=lambda _: None,
                         season_start=START, clock=lambda: NOW)
        self.assertEqual(result["status"], "FAILED")
        self.assertFalse(result["schedule_discovery_complete"])
        self.assertTrue((self.out / "coverage.json").exists())
        self.assertFalse(result["cache"]["persisted"])

    def test_unmarked_missing_player_stats_blocks(self):
        g = game()
        bad = copy.deepcopy(summary(g))
        bad["boxscore"]["players"][0]["statistics"][0]["athletes"].append(
            {"athlete": {"id": "99", "displayName": "Missing"}})
        result, _ = self.run_collect([g], summaries={"1": bad})
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("unmarked missing", result["failed_games"]["1"])

    def test_no_target_or_old_schema_is_not_verified(self):
        self.run_collect([game()])
        with self.assertRaisesRegex(ValueError, "different NBA date"):
            verify_ready(self.out, START, now=NOW)
        path = self.out / "coverage.json"
        m = json.loads(path.read_text())
        m["schema_version"] = 1
        path.write_text(json.dumps(m))
        with self.assertRaisesRegex(ValueError, "not a certified"):
            verify_ready(self.out, D, now=NOW)

    def test_artifact_age_and_checksum_gate(self):
        self.run_collect([game()])
        with self.assertRaisesRegex(ValueError, "stale"):
            verify_ready(self.out, D, now=NOW + timedelta(hours=13))
        with self.assertRaisesRegex(ValueError, "future"):
            verify_ready(self.out, D, now=NOW - timedelta(hours=1))
        with (self.out / "player_game_logs.csv").open("a") as f:
            f.write("tampered\n")
        with self.assertRaisesRegex(ValueError, "checksum"):
            verify_ready(self.out, D, now=NOW)

    def test_raw_boxscore_validation(self):
        g = game()
        self.assertEqual(len(rows_from_summary(g, summary(g))), 2)
        for col, value, match in [(4, "", "invalid made-attempted|invalid counting"),
                                  (5, "9", "rebound"), (11, "9", "points")]:
            with self.subTest(col=col):
                bad = summary(g)
                bad["boxscore"]["players"][0]["statistics"][0]["athletes"][0]["stats"][col] = value
                with self.assertRaisesRegex(ValueError, match):
                    rows_from_summary(g, bad)
        bad = summary(g)
        bad["boxscore"]["players"][0]["statistics"][0]["athletes"][0]["stats"][1] = "0-2"
        bad["boxscore"]["players"][0]["statistics"][0]["athletes"][0]["stats"][-1] = "0"
        with self.assertRaisesRegex(ValueError, "do not reconcile"):
            rows_from_summary(g, bad)

    def test_zero_stat_minute_markers_are_preserved_but_not_counted_as_appearances(self):
        g = game()
        source = summary(g)
        athletes = source["boxscore"]["players"][0]["statistics"][0]["athletes"]
        for pid, minutes in (("30", "--"), ("31", "-")):
            athletes.append({"athlete": {"id": pid, "displayName": "Unverified " + pid},
                             "stats": [minutes, "0-0", "0-0", "0-0"] + ["0"] * 8})
        manifest, _ = self.run_collect([g], summaries={"1": source})
        self.assertEqual(manifest["status"], "READY")
        self.assertEqual(manifest["player_game_rows"], 2)
        self.assertEqual(manifest["unverified_participation_rows"], 2)
        with (self.out / "unverified_participation.csv").open() as f:
            self.assertEqual({r["athlete_id"] for r in csv.DictReader(f)}, {"30", "31"})
        verify_ready(self.out, D, now=NOW)

    def test_missing_minutes_with_nonzero_activity_blocks(self):
        g = game()
        source = summary(g)
        source["boxscore"]["players"][0]["statistics"][0]["athletes"][0]["stats"][0] = "--"
        manifest, _ = self.run_collect([g], summaries={"1": source})
        self.assertEqual(manifest["status"], "FAILED")
        self.assertIn("invalid player minutes", manifest["failed_games"]["1"])

    def test_duplicate_player_identity_blocks(self):
        bad = summary(game())
        bad["boxscore"]["players"][1]["statistics"][0]["athletes"][0]["athlete"]["id"] = "10"
        with self.assertRaisesRegex(ValueError, "duplicate player"):
            rows_from_summary(game(), bad)

    def test_unknown_status_is_not_final(self):
        g = game()
        g["status"] = {}
        self.assertEqual(game_status(g), "unknown")
        report, _ = self.run_collect([g])
        self.assertEqual(report["status"], "FAILED")


if __name__ == "__main__":
    unittest.main()
