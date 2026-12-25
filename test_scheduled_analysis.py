import copy
import json
import unittest
import zipfile
from datetime import timedelta
from unittest.mock import patch
import test_prediction_accuracy as ledger_tests
from test_collect import game,summary,D
from test_prediction_accuracy import ISSUE
from test_conditional_forecast import bundle,entry,real_teams,PWT,LID
from scheduled_analysis import (run_daily,index_archives,evaluate_archives,restore,export_zip)

class ScheduledTests(unittest.TestCase):
    def setUp(self):
        with patch.object(ledger_tests,"game",side_effect=lambda *a,**k:real_teams(game(*a,**k))),patch.object(ledger_tests,"summary",side_effect=lambda g:real_teams(summary(g))):
            ledger_tests.LedgerTests.setUp(self)
        self.b=bundle();self.input=self.private/"capture.json"
        self.root=self.private/"shadow";self.report=self.private/"report.json"
    def run_daily(self):
        self.input.write_text(json.dumps(self.b))
        return run_daily(self.out,D,self.input,self.root,self.report,clock=lambda:ISSUE,trials=100)
    def test_integrated_two_leagues(self):
        self.b["leagues"].append(entry(PWT))
        q=self.run_daily()
        self.assertEqual(q["status"],"READY_SHADOW",q)
        self.assertEqual(len(q["leagues"]),2)
        self.assertEqual(q["leagues"][0]["post_game"]["status"],"READY")
        self.assertEqual(q["forecast_archive"]["status"],"ARCHIVED_SHADOW")
        self.assertEqual(len(index_archives(self.root)["groups"]),2)
        self.assertFalse(self.ledger.exists())
    def test_schedule_failure_score_and_slate_survive(self):
        self.b["schedule"]["games"][0]["status"]="in_progress"
        q=self.run_daily()
        self.assertEqual(q["status"],"PARTIAL")
        self.assertEqual(q["leagues"][0]["scoreboard"]["status"],"READY")
        self.assertEqual(q["leagues"][0]["post_game"]["status"],"READY")
        self.assertEqual(q["leagues"][0]["pre_game"]["status"],"BLOCKED")
    def test_bad_certified_data_preserves_provider_score(self):
        (self.out/"performance_validation.json").write_text("{}")
        q=self.run_daily()
        self.assertEqual(q["status"],"PARTIAL")
        self.assertEqual(q["source"]["status"],"BLOCKED")
        self.assertEqual(q["leagues"][0]["scoreboard"]["status"],"READY")
    def test_restore_and_export(self):
        q=self.run_daily()
        aid=q["forecast_archive"]["archive_id"]
        z=self.private/"archive.zip";new=self.private/"restored"
        export_zip(self.root/aid,z)
        self.assertEqual(restore(z,new)["status"],"RESTORED")
        self.assertEqual(restore(z,new)["status"],"ALREADY_RESTORED")
        self.assertEqual(index_archives(new),index_archives(self.root))
    def test_zip_traversal_rejected(self):
        q=self.run_daily()
        aid=q["forecast_archive"]["archive_id"]
        z=self.private/"archive.zip";bad=self.private/"bad.zip"
        export_zip(self.root/aid,z)
        with zipfile.ZipFile(z) as src,zipfile.ZipFile(bad,"w") as dst:
            for i,f in enumerate(src.namelist()):
                dst.writestr(aid+"/../escape" if i==0 else f,src.read(f))
        with self.assertRaises(ValueError):restore(bad,self.private/"restored")
        self.assertFalse((self.private/"escape").exists())
    def test_two_forecasts_one_independent_result(self):
        q=self.run_daily()
        self.report=self.private/"report2.json"
        self.b["schedule"]["generated_at"]=(ISSUE-timedelta(seconds=1)).isoformat()
        self.run_daily()
        idx=index_archives(self.root)
        self.assertEqual(len(idx["groups"]),1)
        self.assertEqual(len(idx["groups"][0]["archive_ids"]),2)
        final=copy.deepcopy(self.b["leagues"][0]["matchup"])
        now=ISSUE+timedelta(days=6)
        final["captured_at_utc"]=now.isoformat()
        q=evaluate_archives(self.root,[final],now)
        self.assertEqual(q["independent_matchups_evaluated"],0)
        final["payload"]["data"]["matchups"][0]["status"]="postevent"
        q=evaluate_archives(self.root,[final],now)
        self.assertEqual(q["independent_matchups_evaluated"],1)
        self.assertEqual(len(q["results"][0]["evaluations"]),2)
        self.assertEqual(sum(x["primary"] for x in q["results"][0]["evaluations"]),1)
    def test_existing_output_not_overwritten(self):
        self.report.write_text("original")
        with self.assertRaises(ValueError):self.run_daily()
        self.assertEqual(self.report.read_text(),"original")
    def test_official_final_no_new_forecast(self):
        self.b["leagues"][0]["matchup"]["payload"]["data"]["matchups"][0]["status"]="postevent"
        q=self.run_daily()
        self.assertEqual(q["leagues"][0]["pre_game"]["status"],"SKIPPED_FINAL")
        self.assertEqual(index_archives(self.root)["groups"],[])
    def test_duplicate_final_capture_blocked(self):
        self.run_daily()
        final=copy.deepcopy(self.b["leagues"][0]["matchup"])
        now=ISSUE+timedelta(days=6)
        final["captured_at_utc"]=now.isoformat()
        final["payload"]["data"]["matchups"][0]["status"]="postevent"
        q=evaluate_archives(self.root,[final,final],now)
        self.assertEqual(q["results"][0]["status"],"BLOCKED_DUPLICATE_FINAL_CAPTURE")
        self.assertEqual(q["independent_matchups_evaluated"],0)
if __name__=="__main__":unittest.main()
