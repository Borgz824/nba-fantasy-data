import copy
import json
import unittest
from datetime import timedelta
from unittest.mock import patch
import test_prediction_accuracy as ledger_tests
from test_collect import game,summary,D
from test_prediction_accuracy import ISSUE
from test_conditional_forecast import bundle,entry,real_teams
from conditional_forecast import archive
from scheduled_analysis import evaluate_archives
from shadow_accuracy import accuracy

class ShadowAccuracyTests(unittest.TestCase):
    def setUp(self):
        with patch.object(ledger_tests,"game",side_effect=lambda *a,**k:real_teams(game(*a,**k))),patch.object(ledger_tests,"summary",side_effect=lambda g:real_teams(summary(g))):
            ledger_tests.LedgerTests.setUp(self)
        self.b=bundle();self.root=self.private/"shadow";self.inp=self.private/"capture.json"
        self.inp.write_text(json.dumps(self.b))
        self.a=archive(self.out,D,self.inp,self.root,trials=100,clock=lambda:ISSUE)
        self.now=ISSUE+timedelta(days=6)
        self.final=copy.deepcopy(self.b["leagues"][0]["matchup"])
        self.final["captured_at_utc"]=self.now.isoformat()
        self.final["payload"]["data"]["matchups"][0]["status"]="final"
    def test_pending_has_no_fabricated_accuracy(self):
        q=accuracy(self.root,[],[],self.now)
        self.assertEqual(q["finalized_distinct_matchups"],0)
        g=q["metrics_by_league_model"][0]
        self.assertIsNone(g["metrics"]["matchup_outcomes"]["brier_multiclass"])
        self.assertEqual(g["review_status"],"INSUFFICIENT_SAMPLE")
        self.assertFalse(q["production_approved"])
    def test_distinct_matchups_deduplicates_forecasts_and_finals(self):
        self.b["schedule"]["generated_at"]=(ISSUE-timedelta(seconds=1)).isoformat()
        self.inp.write_text(json.dumps(self.b))
        archive(self.out,D,self.inp,self.root,trials=100,clock=lambda:ISSUE)
        q=accuracy(self.root,[self.final,self.final],[],self.now)
        self.assertEqual(q["distinct_matchups"],1);self.assertEqual(q["finalized_distinct_matchups"],1)
        self.assertEqual(q["primary_matchup_records"][0]["secondary_receipts"],1)
        self.assertEqual(q["metrics_by_league_model"][0]["metrics"]["matchup_outcomes"]["n"],1)
        self.assertFalse(q["production_approved"])
    def test_recover_prior_actual_without_requerying(self):
        original=evaluate_archives(self.root,[self.final],self.now)
        q=accuracy(self.root,[],[original],self.now+timedelta(days=2))
        self.assertEqual(q["finalized_distinct_matchups"],1)
        q2=accuracy(self.root,[],[q],self.now+timedelta(days=3))
        self.assertEqual(q2["finalized_distinct_matchups"],1)
        self.assertEqual(q["metrics_by_league_model"],q2["metrics_by_league_model"])
    def test_conflicting_official_finals_blocked(self):
        new=copy.deepcopy(self.final);m=new["payload"]["data"]["matchups"][0]
        for side,res in (("home","win"),("away","loss")):
            row=next(c for c in m[side]["categories"] if c["statId"]=="16")
            row["result"]=res
            m[side]["categoryScore"]["ties"]=8
            m[side]["categoryScore"]["wins" if res=="win" else "losses"]=1
            if side=="home":row["value"]="6"
        q=accuracy(self.root,[self.final,new],[],self.now)
        self.assertEqual(q["conflicting_finals"],1)
        self.assertEqual(q["finalized_distinct_matchups"],0)
        carried=accuracy(self.root,[],[q],self.now+timedelta(days=2))
        self.assertEqual(carried["conflicting_finals"],1)
    def test_nonfinal_data_not_scored(self):
        self.final["payload"]["data"]["matchups"][0]["status"]="in_progress"
        self.assertEqual(accuracy(self.root,[self.final],[],self.now)["finalized_distinct_matchups"],0)
    def test_future_capture_rejected(self):
        self.final["captured_at_utc"]=(self.now+timedelta(minutes=1)).isoformat()
        with self.assertRaises(ValueError):accuracy(self.root,[self.final],[],self.now)
if __name__=="__main__":unittest.main()
