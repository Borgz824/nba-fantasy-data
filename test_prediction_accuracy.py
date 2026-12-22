import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path

from collect import collect,atomic_json,sha256
from player_store import import_certified,export_database
from player_performance import certified_report
from prediction_accuracy import (record_forecast,record_outcome,evaluate,connect,classification,numeric_summary,
                                 export_forecast,verified_final,match_identity)
from predictive_matchup import validate_totals,compare_category
from matchup_engine import NETMON
from test_predictive_matchup import fixture
from test_collect import game,summary,nba_date,NOW,D

CAP=NOW+timedelta(minutes=30)
ISSUE=NOW+timedelta(hours=1)
END=NOW+timedelta(days=2)
OBS=END+timedelta(hours=1)


class MetricsTests(unittest.TestCase):
    def test_brier_logloss_baseline_and_modal_accuracy(self):
        r=classification([({"ours":.7,"opponent":.2,"tie":.1,"unknown":0},"ours","opponent")])
        self.assertAlmostEqual(r["brier_multiclass"],.14)
        self.assertAlmostEqual(r["paired_current_leader_brier"],2)
        self.assertEqual(r["modal_accuracy"],1)
        self.assertEqual(r["ours_win_reliability"][3]["n"],1)

    def test_unknown_and_ambiguous_mode(self):
        q=classification([({"ours":.5,"opponent":.5,"tie":0,"unknown":0},"ours","tie"),
                          ({"ours":.5,"opponent":0,"tie":0,"unknown":.5},"ours","ours"),
                          ({"ours":1,"opponent":0,"tie":0,"unknown":0},"unknown","ours")])
        self.assertEqual(q["n"],1)
        self.assertEqual(q["unknown_actual"],1)
        self.assertEqual(q["unknown_prediction"],1)
        self.assertEqual(q["modal_decisions"],0)
        self.assertIsNone(q["modal_accuracy"])

    def test_logloss_clipped_when_zero_frequency(self):
        q=classification([({"ours":0,"opponent":1,"tie":0,"unknown":0},"ours","ours")])
        self.assertEqual(q["log_loss_clipped_n"],1)
        self.assertEqual(q["brier_multiclass"],2)

    def test_numeric_error_and_interval_coverage(self):
        r=numeric_summary([(10,{"median":12,"p10":9,"p90":15}),(20,{"median":17,"p10":15,"p90":19}),
                           (None,{"median":1,"p10":0,"p90":3})])
        self.assertEqual(r["n"],2);self.assertEqual(r["mae"],2.5);self.assertEqual(r["bias"],-.5)
        self.assertEqual(r["p10_p90_coverage"],.5)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.out=self.root/"output";self.private=self.root/"private";self.private.mkdir()
        self.ledger=self.private/"ledger.sqlite3"
        games=[game(str(i), (NOW-timedelta(days=6-i,hours=4)).isoformat()) for i in range(1,7)]
        def fetch(endpoint,params):
            if endpoint=="scoreboard":return {"events":[g for g in games if nba_date(g).strftime("%Y%m%d")==params["dates"]]}
            return summary(next(g for g in games if g["id"]==params["event"]))
        collect(self.out,self.root/"cache.json",now=NOW,target_date=D,fetcher=fetch,pause=lambda _:None,
                season_start=D-timedelta(days=7),clock=lambda:NOW)
        db=self.root/"cache.sqlite3";export=self.out/"nba_store.sqlite3"
        result=import_certified(self.out,db,D,now=NOW)
        export_database(db,export)
        result.update({"target_nba_date":D.isoformat(),"database_sha256":sha256(export),"public_nba_data_only":True})
        atomic_json(self.out/"store_validation.json",result)
        perf=certified_report(self.out,D,now=NOW)
        atomic_json(self.out/"player_performance.json",perf)
        atomic_json(self.out/"performance_validation.json",{"status":"READY","schema_version":1,
            "target_nba_date":D.isoformat(),"confirmed_rows":perf["source_counts"]["confirmed_rows"],
            "source_manifest_sha256":perf["source_manifest_sha256"],"source_database_sha256":perf["source_database_sha256"],
            "performance_sha256":sha256(self.out/"player_performance.json")})
        _,league,snap=fixture()
        league["players"][0].update(team="AAA")
        league["players"][1].update(team="BBB")
        snap["captured_at_utc"]=CAP.isoformat()
        self.rosters=self.private/"rosters.json";self.rosters.write_text(json.dumps({"leagues":[league]}))
        self.matchup=self.private/"matchup.json";self.matchup.write_text(json.dumps(snap))
        self.final=self.private/"final.json"
        final=json.loads(self.matchup.read_text())
        final.update(outcome_schema_version=1,status="postevent",captured_at_utc=OBS.isoformat())
        final["validation"]["final_results_verified"]=True
        final["ours"]["current_totals"].update(fgm=40,fga=80,ftm=10,fta=12,**{"3pm":10,"3pa":20},
                                               pts=100,reb=30,oreb=10,dreb=20,ast=20,stl=10,blk=8,to=5)
        final["opponent"]["current_totals"].update(fgm=36,fga=80,ftm=10,fta=15,**{"3pm":8,"3pa":20},
                                               pts=90,reb=25,oreb=8,dreb=17,ast=15,stl=8,blk=6,to=9)
        a=validate_totals(final["ours"]["current_totals"],final["league_id"])
        b=validate_totals(final["opponent"]["current_totals"],final["league_id"])
        final["category_leaders"]={k:compare_category(a,b,k)[0] for k in NETMON}
        self.final.write_text(json.dumps(final))

    def forecast(self,clock=None,**kw):
        return record_forecast(self.ledger,self.out,D,self.rosters,self.matchup,END,True,trials=100,
                               clock=clock or (lambda:ISSUE),**kw)

    def outcome(self,clock=None,**kw):
        return record_outcome(self.ledger,self.final,True,clock=clock or (lambda:OBS+timedelta(minutes=1)),**kw)

    def test_real_certified_forecast_pending_then_scored(self):
        f=self.forecast()
        self.assertEqual(f["status"],"ARCHIVED")
        q=evaluate(self.ledger)
        self.assertEqual(q["forecast_records"],1);self.assertEqual(q["primary_groups"][0]["pending_matchups"],1)
        if os.name=="posix":self.assertEqual(self.ledger.stat().st_mode&0o077,0)
        self.outcome();q=evaluate(self.ledger);p=q["primary_groups"][0]
        self.assertEqual(p["finalized_matchups"],1)
        self.assertEqual(p["matchup_outcomes"]["n"],1)
        self.assertEqual(p["categories"]["pts"]["ours"]["n"],1)
        self.assertEqual(p["sample_status"],"insufficient_for_calibration_review")

    def test_same_capture_idempotent_and_changed_input_rejected(self):
        a=self.forecast()
        b=self.forecast()
        self.assertEqual(b["status"],"ALREADY_ARCHIVED")
        self.assertEqual(a["forecast_id"],b["forecast_id"])
        s=json.loads(self.matchup.read_text());s["ours"]["remaining_starts_by_id"]["11"]=1
        self.matchup.write_text(json.dumps(s))
        with self.assertRaisesRegex(ValueError,"conflicting forecast"):self.forecast()

    def test_multiple_captures_same_model_one_primary_matchup(self):
        self.forecast()
        s=json.loads(self.matchup.read_text());s["captured_at_utc"]=(CAP+timedelta(minutes=5)).isoformat()
        self.matchup.write_text(json.dumps(s));self.forecast(clock=lambda:ISSUE+timedelta(minutes=5))
        self.outcome();q=evaluate(self.ledger)
        self.assertEqual(q["forecast_records"],2)
        self.assertEqual(q["primary_groups"][0]["distinct_matchups"],1)
        self.assertEqual(q["primary_groups"][0]["matchup_outcomes"]["n"],1)

    def test_model_config_groups_kept_separate(self):
        self.forecast()
        self.forecast(seed=7)
        self.outcome();q=evaluate(self.ledger)
        self.assertEqual(len(q["primary_groups"]),2)
        self.assertEqual([x["distinct_matchups"] for x in q["primary_groups"]],[1,1])

    def test_final_or_zero_starts_forecast_rejected(self):
        s=json.loads(self.matchup.read_text());s["status"]="postevent";self.matchup.write_text(json.dumps(s))
        with self.assertRaisesRegex(ValueError,"nonfinal"):self.forecast()
        s["status"]="midevent";s["ours"]["remaining_starts_by_id"]["11"]=0;s["opponent"]["remaining_starts_by_id"]["22"]=0
        self.matchup.write_text(json.dumps(s))
        with self.assertRaisesRegex(ValueError,"future counted start"):self.forecast()

    def test_cannot_archive_after_end_or_stale_source(self):
        with self.assertRaisesRegex(ValueError,"end time"):self.forecast(clock=lambda:END)
        with self.assertRaisesRegex(ValueError,"stale"):self.forecast(clock=lambda:NOW+timedelta(hours=13))

    def test_outcome_without_forecast_rejected(self):
        with self.assertRaisesRegex(ValueError,"no prospective"):self.outcome()

    def test_early_or_future_outcome_rejected(self):
        self.forecast()
        s=json.loads(self.final.read_text());s["captured_at_utc"]=(END-timedelta(minutes=1)).isoformat()
        self.final.write_text(json.dumps(s))
        with self.assertRaisesRegex(ValueError,"chronology"):self.outcome()
        s["captured_at_utc"]=(OBS+timedelta(days=1)).isoformat();self.final.write_text(json.dumps(s))
        with self.assertRaisesRegex(ValueError,"chronology"):self.outcome()

    def test_outcome_must_be_final_and_explicitly_verified(self):
        self.forecast();s=json.loads(self.final.read_text());s["status"]="midevent";self.final.write_text(json.dumps(s))
        with self.assertRaisesRegex(ValueError,"must be final"):self.outcome()
        s["status"]="postevent";s["validation"]["final_results_verified"]=False;self.final.write_text(json.dumps(s))
        with self.assertRaisesRegex(ValueError,"must be verified"):self.outcome()

    def test_counting_conflict_rejected_ratio_disagreement_recorded(self):
        self.forecast();s=json.loads(self.final.read_text());s["category_leaders"]["pts"]="opponent";self.final.write_text(json.dumps(s))
        with self.assertRaisesRegex(ValueError,"counting category"):self.outcome()
        s["category_leaders"]["pts"]="ours";s["category_leaders"]["fg_pct"]="tie";self.final.write_text(json.dumps(s))
        self.outcome();q=evaluate(self.ledger)
        self.assertEqual(q["primary_groups"][0]["provider_ratio_or_unknown_discrepancies"],1)

    def test_outcome_revision_retained_and_latest_used(self):
        self.forecast();a=self.outcome()
        self.assertEqual(self.outcome()["status"],"ALREADY_ARCHIVED")
        s=json.loads(self.final.read_text());s["captured_at_utc"]=(OBS+timedelta(hours=1)).isoformat()
        s["category_leaders"]["fg_pct"]="tie";self.final.write_text(json.dumps(s))
        later=lambda:OBS+timedelta(hours=2)
        with self.assertRaisesRegex(ValueError,"supersedes"):self.outcome(clock=later)
        b=self.outcome(clock=later,supersedes=a["outcome_id"])
        self.assertNotEqual(a["outcome_id"],b["outcome_id"])
        with closing(connect(self.ledger)) as db:self.assertEqual(db.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0],2)
        self.assertEqual(evaluate(self.ledger)["primary_groups"][0]["provider_ratio_or_unknown_discrepancies"],1)

    def test_append_only_and_hash_verification(self):
        self.forecast()
        with closing(connect(self.ledger,True)) as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError,"append-only"):db.execute("DELETE FROM forecasts")
        with sqlite3.connect(self.ledger) as db:
            db.execute("DROP TRIGGER no_update_blobs");db.execute("UPDATE blobs SET compressed=? WHERE sha256=(SELECT MIN(sha256) FROM blobs)",(b"tampered",))
        with self.assertRaisesRegex(ValueError,"compression"):evaluate(self.ledger)

    def test_export_frozen_inputs_reconciles_hashes(self):
        f=self.forecast();out=self.private/"exported"
        export_forecast(self.ledger,f["forecast_id"],out)
        p=json.loads((out/"forecast.json").read_text())
        for name,h in p["evidence"].items():self.assertEqual(sha256(out/name),h)
        self.assertEqual((out/"private/matchup.json").read_bytes(),self.matchup.read_bytes())
        with self.assertRaisesRegex(ValueError,"new private"):export_forecast(self.ledger,f["forecast_id"],out)

    def test_tampered_release_does_not_create_ledger(self):
        (self.out/"player_performance.json").write_text("{}")
        with self.assertRaisesRegex(ValueError,"do not reconcile"):self.forecast()
        self.assertFalse(self.ledger.exists())


if __name__=="__main__":unittest.main()
