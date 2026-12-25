import json
import os
import unittest
from datetime import timedelta

from daily_analysis import analyze, main
from prediction_accuracy import evaluate
import test_prediction_accuracy as ledger_tests
from test_prediction_accuracy import CAP, ISSUE, END, OBS
from test_collect import D, NOW, game, summary, nba_date
from collect import collect, atomic_json, sha256, NBA_TZ
from player_store import import_certified, export_database
from player_performance import certified_report
from test_streaming_optimizer import setup as optimizer_fixture
from test_predictive_matchup import PWT


class DailyTests(unittest.TestCase):
    def setUp(self):
        # Use the real collector/SQLite/performance fixture, not mocked gates.
        ledger_tests.LedgerTests.setUp(self)
        self.config=self.private/"run.json"
        self.report=self.private/"report.json"
        self.entry={"league_id":"478.l.31010","rosters":"rosters.json","matchup":"matchup.json","trials":100}
        self.cfg={"daily_schema_version":1,"leagues":[self.entry]}

    def run_daily(self,mode="post-game",clock=lambda:ISSUE):
        self.config.write_text(json.dumps(self.cfg))
        return analyze(mode,self.out,D,self.config,self.report,clock=clock)

    def snapshot(self,**overrides):
        s=json.loads(self.matchup.read_text())
        s.update(overrides);self.matchup.write_text(json.dumps(s))
        return s

    def test_certified_daily_workflow_both_modes(self):
        for mode in ("pre-game","post-game"):
            q=self.run_daily(mode)
            self.assertEqual(q["status"],"READY")
            self.assertEqual(q["source"]["status"],"READY")
            l=q["leagues"][0];s=l["stages"]
            self.assertEqual(s["scoreboard"]["score"]["tie"],9)
            self.assertEqual(s["prediction"]["status"],"READY")
            self.assertEqual(s["streaming"]["status"],"NOT_REQUESTED")
            self.assertEqual(s["archive"]["status"],"NOT_REQUESTED")
            self.assertTrue(l["decision"].startswith("HOLD"))
            self.assertEqual(len(s["roster"]["players"]),2)
            for p in s["roster"]["players"]:
                self.assertEqual(p["slate_status"],"OBSERVED")
                self.assertEqual(len(p["nba_slate_appearances"]),1)
            if os.name=="posix":self.assertEqual(self.report.stat().st_mode&0o077,0)

    def add_pwt(self):
        s=json.loads(self.matchup.read_text());s["league_id"]=PWT
        p=self.private/"pwt.json";p.write_text(json.dumps(s))
        r=json.loads(self.rosters.read_text());second={**r["leagues"][0],"league_id":PWT}
        r["leagues"].append(second);self.rosters.write_text(json.dumps(r))
        self.cfg["leagues"].append({**self.entry,"league_id":PWT,"matchup":"pwt.json"})

    def test_both_leagues_and_isolated_failure(self):
        self.add_pwt()
        q=self.run_daily()
        self.assertEqual(q["status"],"READY")
        self.assertEqual(len(q["leagues"][1]["stages"]["scoreboard"]["categories"]),13)
        s=json.loads(self.matchup.read_text());s["validation"]["current_totals_complete"]=False
        self.matchup.write_text(json.dumps(s))
        q=self.run_daily()
        self.assertEqual(q["status"],"PARTIAL")
        self.assertEqual(q["leagues"][0]["status"],"BLOCKED")
        self.assertEqual(q["leagues"][1]["status"],"READY")

    def test_invalid_future_attestations_preserve_score_and_profile(self):
        s=json.loads(self.matchup.read_text());s["validation"]["future_starts_verified"]=False
        self.matchup.write_text(json.dumps(s))
        q=self.run_daily();st=q["leagues"][0]["stages"]
        self.assertEqual(q["status"],"PARTIAL")
        self.assertEqual(st["scoreboard"]["status"],"READY")
        self.assertEqual(st["roster"]["status"],"READY")
        self.assertEqual(st["prediction"]["status"],"BLOCKED")
        self.assertEqual(st["prediction"]["report"]["categories"],[])

    def test_missing_roster_preserves_score(self):
        self.rosters.unlink();q=self.run_daily()
        self.assertEqual(q["leagues"][0]["stages"]["scoreboard"]["status"],"READY")
        self.assertEqual(q["leagues"][0]["stages"]["roster"]["status"],"BLOCKED")

    def test_tamper_and_stale_release_block_all(self):
        self.run_daily()
        q=self.run_daily(clock=lambda:NOW+timedelta(hours=13))
        self.assertEqual(q["status"],"BLOCKED");self.assertEqual(q["leagues"],[])
        self.assertEqual(json.loads(self.report.read_text())["status"],"BLOCKED")
        (self.out/"player_performance.json").write_text("{}")
        self.assertEqual(self.run_daily()["source"]["status"],"BLOCKED")

    def test_stale_or_future_snapshot(self):
        self.snapshot(captured_at_utc=(NOW-timedelta(minutes=1)).isoformat())
        self.assertEqual(self.run_daily()["status"],"BLOCKED")
        self.snapshot(captured_at_utc=(ISSUE+timedelta(minutes=1)).isoformat())
        self.assertEqual(self.run_daily()["status"],"BLOCKED")

    def test_unknown_identity_does_not_become_zero(self):
        r=json.loads(self.rosters.read_text());r["leagues"][0]["players"][0]["name"]="Unknown Player"
        self.rosters.write_text(json.dumps(r))
        q=self.run_daily();p=q["leagues"][0]["stages"]["roster"]["players"][0]
        self.assertEqual(p["slate_status"],"IDENTITY_UNRESOLVED")
        self.assertIsNone(p["nba_slate_appearances"])
        self.assertEqual(q["status"],"PARTIAL")

    def test_archival_is_explicit_and_idempotent(self):
        self.entry.update(ledger="ledger.sqlite3",archive_forecast=True,matchup_end_utc=END.isoformat(),end_verified=True)
        q=self.run_daily("pre-game")
        self.assertEqual(q["leagues"][0]["stages"]["archive"]["record"]["status"],"ARCHIVED")
        self.assertEqual(evaluate(self.ledger)["forecast_records"],1)
        q=self.run_daily()
        self.assertEqual(q["leagues"][0]["stages"]["archive"]["record"]["status"],"ALREADY_ARCHIVED")
        self.assertEqual(evaluate(self.ledger)["forecast_records"],1)

    def test_final_never_projects_and_unverified_final_is_partial(self):
        self.snapshot(status="postevent")
        q=self.run_daily();st=q["leagues"][0]["stages"]
        self.assertEqual(st["prediction"]["status"],"SKIPPED")
        self.assertEqual(st["final"]["status"],"BLOCKED")
        self.assertEqual(q["status"],"PARTIAL")

    def test_verified_final_without_ledger_is_visible_but_archive_blocked(self):
        # Fresh certified source and final provider result, but no prospective record.
        s=json.loads(self.final.read_text());s["captured_at_utc"]=CAP.isoformat()
        self.matchup.write_text(json.dumps(s))
        self.entry.update(final_confirmed=True,record_final=True,ledger="ledger.sqlite3")
        q=self.run_daily();st=q["leagues"][0]["stages"]
        self.assertEqual(st["final"]["status"],"READY")
        self.assertEqual(st["archive"]["status"],"BLOCKED")
        self.assertEqual(st["prediction"]["status"],"SKIPPED")
        self.assertFalse(self.ledger.exists())

    def test_markdown_digest_and_blocked_refresh(self):
        self.config.write_text(json.dumps(self.cfg))
        md=self.private/"report.md"
        q=analyze("post-game",self.out,D,self.config,self.report,clock=lambda:ISSUE,markdown=md)
        self.assertEqual(q["status"],"READY")
        self.assertIn("Conditional matchup simulation",md.read_text())
        self.assertIn("not fantasy lineup contributions",md.read_text())
        analyze("post-game",self.out,D,self.config,self.report,clock=lambda:NOW+timedelta(hours=13),markdown=md)
        self.assertIn("BLOCKED",md.read_text())
        self.assertNotIn("Conditional matchup simulation",md.read_text())
        with self.assertRaises(ValueError):
            analyze("post-game",self.out,D,self.config,self.report,clock=lambda:ISSUE,markdown=self.out/"report.md")

    def test_valid_market_hold_is_integrated(self):
        _,_,_,opt=optimizer_fixture()
        opt["captured_at_utc"]=CAP.isoformat()
        opt["free_agents"]=[]
        opt["calendar"]["eligible_slots_by_player"].pop("33")
        opt["calendar"]["end_date"]="2026-12-24"
        p=self.private/"market.json";p.write_text(json.dumps(opt))
        self.entry.update(optimizer="market.json",optimizer_trials=100)
        q=self.run_daily()
        st=q["leagues"][0]["stages"]
        self.assertEqual(st["streaming"]["status"],"READY",st["streaming"])
        self.assertEqual(q["leagues"][0]["decision"],"HOLD")

    def test_final_archives_against_prior_forecast_after_new_certified_slate(self):
        self.entry.update(ledger="ledger.sqlite3",archive_forecast=True,matchup_end_utc=END.isoformat(),end_verified=True)
        self.assertEqual(self.run_daily()["status"],"READY")
        # Advance source and provider capture, retaining actual earlier prospective archive.
        new_now=OBS-timedelta(minutes=15)
        target=new_now.astimezone(NBA_TZ).date()
        games=[game(str(i),(NOW-timedelta(days=6-i,hours=4)).isoformat()) for i in range(1,7)]
        games.append(game("7",(new_now-timedelta(minutes=10)).isoformat()))
        def fetch(endpoint,params):
            if endpoint=="scoreboard":
                return {"events":[g for g in games if nba_date(g).strftime("%Y%m%d")==params["dates"]]}
            return summary(next(g for g in games if g["id"]==params["event"]))
        fresh=self.root/"fresh"
        collect(fresh,self.root/"freshcache.json",now=new_now,target_date=target,fetcher=fetch,pause=lambda _:None,
                season_start=D-timedelta(days=7),clock=lambda:new_now)
        db=self.root/"freshcache.sqlite3";export=fresh/"nba_store.sqlite3"
        result=import_certified(fresh,db,target,now=new_now);export_database(db,export)
        result.update(target_nba_date=target.isoformat(),database_sha256=sha256(export),public_nba_data_only=True)
        atomic_json(fresh/"store_validation.json",result)
        perf=certified_report(fresh,target,now=new_now);atomic_json(fresh/"player_performance.json",perf)
        atomic_json(fresh/"performance_validation.json",{"status":"READY","schema_version":1,"target_nba_date":target.isoformat(),
            "confirmed_rows":perf["source_counts"]["confirmed_rows"],"source_manifest_sha256":perf["source_manifest_sha256"],
            "source_database_sha256":perf["source_database_sha256"],"performance_sha256":sha256(fresh/"player_performance.json")})
        self.entry.update(archive_forecast=False,record_final=True,final_confirmed=True,matchup="final.json")
        self.config.write_text(json.dumps(self.cfg))
        md=self.private/"report.md"
        q=analyze("post-game",fresh,target,self.config,self.report,clock=lambda:OBS+timedelta(minutes=1),markdown=md)
        self.assertEqual(q["status"],"READY",q["leagues"][0]["stages"]["archive"])
        self.assertEqual(q["leagues"][0]["stages"]["archive"]["record"]["status"],"ARCHIVED")
        self.assertEqual(q["leagues"][0]["stages"]["accuracy"]["primary_groups"][0]["finalized_matchups"],1)
        self.assertIn("1 finalized",md.read_text())

    def test_unsafe_paths_and_output_collision(self):
        self.config.write_text(json.dumps(self.cfg))
        for out in (self.matchup,self.out/"report.json",self.private/"ledger.sqlite3"):
            with self.assertRaises(ValueError):analyze("post-game",self.out,D,self.config,out,clock=lambda:ISSUE)
        self.entry["ledger"]="rosters.json"
        self.config.write_text(json.dumps(self.cfg))
        with self.assertRaises(ValueError):analyze("post-game",self.out,D,self.config,self.report,clock=lambda:ISSUE)

    def test_invalid_optimizer_keeps_forecast_but_blocks_move(self):
        self.entry["optimizer"]="missing.json"
        q=self.run_daily();st=q["leagues"][0]["stages"]
        self.assertEqual(st["prediction"]["status"],"READY")
        self.assertEqual(st["streaming"]["status"],"BLOCKED")
        self.assertTrue(q["leagues"][0]["decision"].startswith("HOLD"))


if __name__=="__main__":
    unittest.main()
