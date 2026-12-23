"""Offline gate/inventory/receipt tests. Fixtures are synthetic public NBA rows."""
import copy
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from collect import atomic_json, collect, nba_date, sha256
from collector_watch import (inspect_slate, recent_slate, receipt_name, prior_certified,
                             schedule_decision, prepare_receipt, signature, RELEASE_FILES)
from player_store import import_certified, export_database, DB_VERSION
from player_performance import certified_report, SCHEMA_VERSION
from test_collect import game, summary, D, NOW, START

SHA = "a" * 40
REPO_ID = 123
RUN_ID = 456
CURRENT = datetime(2026, 12, 22, 9, tzinfo=timezone.utc)


def slate(*games, now=CURRENT):
    return inspect_slate({g["id"]: g for g in games}, now)


def fixtures(q, started=CURRENT - timedelta(hours=1)):
    matching = {"id": RUN_ID, "head_sha": SHA, "head_branch": "main",
                "repository_id": REPO_ID, "head_repository_id": REPO_ID}
    base = {"expired": False, "size_in_bytes": 100, "workflow_run": matching,
            "created_at": (started + timedelta(minutes=2)).isoformat(),
            "expires_at": (CURRENT + timedelta(days=30)).isoformat()}
    data = {**base, "id": 1, "name": "nba-season-data-78"}
    receipt = {**base, "id": 2, "name": receipt_name(q)}
    run = {"id": RUN_ID, "run_number": 78, "name": "NBA ESPN Collector",
           "path": ".github/workflows/collect.yml",
           "head_branch": "main", "head_sha": SHA, "event": "schedule",
           "status": "completed", "conclusion": "success",
           "repository": {"id": REPO_ID}, "head_repository": {"id": REPO_ID},
           "run_started_at": started.isoformat()}
    return receipt, run, data


def api_for(receipt, run, data):
    def read(path, params=None):
        if path == "actions/artifacts":
            return {"total_count": 1, "artifacts": [receipt]}
        if path == f"actions/runs/{RUN_ID}":
            return run
        if path == f"actions/runs/{RUN_ID}/artifacts":
            rows = [receipt] + ([data] if data else [])
            return {"total_count": len(rows), "artifacts": rows}
        raise AssertionError(path)
    return Mock(side_effect=read)


class WatchTests(unittest.TestCase):
    def test_no_started_slate(self):
        g = game(dt="2026-12-23T00:00Z", final=False, state="pre", name="STATUS_SCHEDULED")
        self.assertEqual(slate(g)["status"], "WAIT_NO_STARTED_SLATE")

    def test_latest_begun_pending_blocks_previous_even_if_tip_passed(self):
        now = CURRENT + timedelta(hours=19)
        current = game("2", "2026-12-23T00:00Z", final=False, state="pre", name="STATUS_SCHEDULED")
        q = slate(game(), current, now=now)
        self.assertEqual((q["status"], q["target_nba_date"]), ("WAIT_SLATE", "2026-12-22"))
        read = Mock(side_effect=AssertionError("no inventory fetch on pending"))
        self.assertEqual(schedule_decision(q, SHA, REPO_ID, read, now), q)
        read.assert_not_called()

    def test_eastern_boundary_and_all_final(self):
        q = slate(game())
        self.assertEqual((q["status"], q["target_nba_date"]), ("SLATE_COMPLETE", D.isoformat()))
        self.assertEqual(q["counts"], {"final": 1, "pending": 0, "excluded": 0})

    def test_cancelled_only_not_final(self):
        self.assertEqual(slate(game(name="STATUS_CANCELED"))["status"], "WAIT_NO_FINAL_GAMES")

    def test_explicit_postponed_not_counted_final(self):
        postponed = game("2", name="STATUS_POSTPONED")
        postponed["competitions"][0]["competitors"][0]["team"]["abbreviation"] = "CCC"
        postponed["competitions"][0]["competitors"][1]["team"]["abbreviation"] = "DDD"
        q = slate(game(), postponed)
        self.assertEqual(q["counts"], {"final": 1, "pending": 0, "excluded": 1})

    def test_contradictory_or_unknown_status_blocks(self):
        for g in (game(name="STATUS_SCHEDULED"), game(dt="2026-12-23T00:00Z"),
                  {**game(), "status": {"type": {}}}):
            with self.subTest(g=g), self.assertRaises(ValueError):
                slate(g)

    def test_duplicate_teams_block(self):
        with self.assertRaisesRegex(ValueError, "duplicate scoreboard team"):
            slate(game(), game("2"))

    def test_fingerprint_changes_for_correction_or_new_identity(self):
        q = slate(game())
        self.assertNotEqual(q["fingerprint"], slate(game(scores=(4, 3)))["fingerprint"])
        self.assertNotEqual(q["fingerprint"], slate(game("2"))["fingerprint"])
        self.assertNotEqual(q["fingerprint"], slate(game(dt="2026-12-22T01:00Z"))["fingerprint"])

    def test_light_scan_covers_four_eastern_days_no_box_scores(self):
        def fetcher(endpoint, params):
            self.assertEqual(endpoint, "scoreboard")
            return {"events": [game()] if params["dates"] == "20261221" else []}
        f = Mock(side_effect=fetcher)
        q = recent_slate(now=CURRENT, fetcher=f, pause=lambda _: None)
        self.assertEqual(q["status"], "SLATE_COMPLETE")
        self.assertEqual([c.args[1]["dates"] for c in f.call_args_list],
                         ["20261219", "20261220", "20261221", "20261222"])
        self.assertEqual(q["observed_utc"], CURRENT.isoformat())

    def test_invalid_schedule_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "invalid scoreboard"):
            recent_slate(now=CURRENT, fetcher=lambda *_: {}, pause=lambda _: None)

    def test_ready_for_first_collection_but_no_receipt(self):
        q = slate(game())
        read = Mock(return_value={"total_count": 0, "artifacts": []})
        self.assertEqual(schedule_decision(q, SHA, REPO_ID, read, CURRENT)["status"], "COLLECT_REQUIRED")

    def test_successful_matching_live_artifact_suppresses_expensive_work(self):
        q = slate(game())
        r, run, data = fixtures(q)
        read = api_for(r, run, data)
        decision = schedule_decision(q, SHA, REPO_ID, read, CURRENT)
        self.assertEqual(decision["status"], "WAIT_ALREADY_CERTIFIED")
        self.assertEqual(decision["prior"]["artifact_id"], 1)
        self.assertEqual(read.call_count, 3)

    def test_expired_missing_wrong_or_diagnostic_dataset_does_not_suppress(self):
        q = slate(game())
        for mode in ("expired", "missing", "wrongsha", "diagnostic", "expired_date", "bad_receipt",
                     "different_repo", "failed", "nonmain", "wrong_event", "wrong_workflow",
                     "wrong_fingerprint", "future_marker", "prior_attempt"):
            r, run, data = fixtures(q)
            r, run, data = map(copy.deepcopy, (r, run, data))
            if mode == "expired":
                data["expired"] = True
            elif mode == "missing":
                data = None
            elif mode == "wrongsha":
                data["workflow_run"]["head_sha"] = "b" * 40
            elif mode == "diagnostic":
                data["name"] = "nba-diagnostic-78"
            elif mode == "expired_date":
                data["expires_at"] = CURRENT.isoformat()
            elif mode == "bad_receipt":
                r["size_in_bytes"] = 0
            elif mode == "different_repo":
                run["repository"]["id"] = 7
            elif mode == "failed":
                run["conclusion"] = "failure"
            elif mode == "nonmain":
                run["head_branch"] = "candidate"
            elif mode == "wrong_event":
                run["event"] = "pull_request"
            elif mode == "wrong_workflow":
                run["path"] = ".github/workflows/other.yml"
            elif mode == "wrong_fingerprint":
                r["name"] = receipt_name(slate(game(scores=(4, 3))))
            elif mode == "future_marker":
                r["created_at"] = (CURRENT + timedelta(seconds=1)).isoformat()
            elif mode == "prior_attempt":
                run["run_started_at"] = (CURRENT - timedelta(minutes=1)).isoformat()
            with self.subTest(mode=mode):
                self.assertIsNone(prior_certified(q, SHA, REPO_ID, api_for(r, run, data), CURRENT))

    def test_refresh_before_consumer_staleness(self):
        q = slate(game())
        r, run, data = fixtures(q, started=CURRENT - timedelta(hours=10, minutes=1))
        self.assertIsNone(prior_certified(q, SHA, REPO_ID, api_for(r, run, data), CURRENT))

    def test_inventory_errors_not_false_no_receipt_or_duplicate(self):
        q = slate(game())
        for response in ({}, {"total_count": 2, "artifacts": []}):
            with self.assertRaises(ValueError):
                schedule_decision(q, SHA, REPO_ID, Mock(return_value=response), CURRENT)
        with self.assertRaises(OSError):
            schedule_decision(q, SHA, REPO_ID, Mock(side_effect=OSError("API unavailable")), CURRENT)


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.out = root / "output"
        g = game()
        def fetcher(endpoint, params):
            if endpoint == "scoreboard":
                return {"events": [g] if params["dates"] == nba_date(g).strftime("%Y%m%d") else []}
            return summary(g)
        self.q = {**slate(g, now=NOW), "status": "COLLECT_REQUIRED",
                  "observed_utc": NOW.isoformat()}
        self.now = NOW + timedelta(minutes=2)
        m = collect(self.out, root / "cache.json", now=NOW + timedelta(minutes=1),
                    fetcher=fetcher, pause=lambda _: None, season_start=START,
                    clock=lambda: NOW + timedelta(minutes=1))
        self.assertEqual(m["status"], "READY")
        db = root / "store.sqlite3"
        store = import_certified(self.out, db, D, now=self.now)
        export_database(db, self.out / "nba_store.sqlite3")
        store.update({"schema_version": DB_VERSION, "target_nba_date": D.isoformat(),
                      "database_sha256": sha256(self.out / "nba_store.sqlite3"),
                      "public_nba_data_only": True})
        atomic_json(self.out / "store_validation.json", store)
        report = certified_report(self.out, D, now=self.now)
        atomic_json(self.out / "player_performance.json", report)
        atomic_json(self.out / "performance_validation.json", {
            "status": "READY", "schema_version": SCHEMA_VERSION,
            "target_nba_date": D.isoformat(), "player_count": report["player_count"],
            "confirmed_rows": report["source_counts"]["confirmed_rows"],
            "source_manifest_sha256": report["source_manifest_sha256"],
            "source_database_sha256": report["source_database_sha256"],
            "performance_sha256": sha256(self.out / "player_performance.json")})
        self.current = slate(g, now=self.now)

    def verify(self, q=None, current=None):
        # Use actual collector, quality gate, store and performance outputs.
        return prepare_receipt(q or self.q, self.out, self.now, SHA, RUN_ID, current or self.current)

    def test_eight_files_hashed(self):
        r = self.verify()
        self.assertEqual(set(r["files_sha256"]), RELEASE_FILES)
        self.assertEqual(r["fingerprint"], self.q["fingerprint"])
        self.assertEqual(r["target_nba_date"], D.isoformat())

    def test_recheck_newer_pending_or_score_change_blocks(self):
        current = {**self.current, "status": "WAIT_SLATE"}
        with self.assertRaisesRegex(ValueError, "latest slate changed"):
            self.verify(current=current)
        with self.assertRaisesRegex(ValueError, "latest slate changed"):
            self.verify(current=slate(game(scores=(4, 3)), now=self.now))

    def test_full_release_differs_from_watch(self):
        q = copy.deepcopy(self.q)
        q["games"][0]["id"] = "9"
        q["fingerprint"] = signature(q["games"])
        with self.assertRaisesRegex(ValueError, "full collector slate differs"):
            self.verify(q, {**self.current, "fingerprint": q["fingerprint"]})

    def test_missing_extra_or_corrupted_evidence_blocks(self):
        with self.subTest(mode="missing"):
            path = self.out / "performance_validation.json"
            contents = path.read_bytes()
            path.unlink()
            with self.assertRaisesRegex(ValueError, "exactly"):
                self.verify()
            path.write_bytes(contents)
        with self.subTest(mode="extra"):
            extra = self.out / "unexpected.json"
            extra.write_text("{}")
            with self.assertRaisesRegex(ValueError, "exactly"):
                self.verify()
            extra.unlink()
        with self.subTest(mode="changed"):
            (self.out / "player_performance.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "derived store/performance"):
                self.verify()

    def test_later_admission_chronology_blocks(self):
        q = {**self.q, "observed_utc": self.now.isoformat()}
        with self.assertRaisesRegex(ValueError, "chronology"):
            self.verify(q)


if __name__ == "__main__":
    unittest.main()
