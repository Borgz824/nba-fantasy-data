import json
import unittest
from datetime import timedelta
from unittest.mock import patch
import test_prediction_accuracy as ledger_tests
from test_collect import game,summary,D
from test_prediction_accuracy import CAP,ISSUE
from test_conditional_forecast import bundle,real_teams,wrapped,LID
from conditional_forecast import archive,LEAGUES
from shadow_streaming import run_streaming,exact_positions,value_protection,protected

def three_player_summary(g):
    s=summary(g)
    s["boxscore"]["players"][0]["statistics"][0]["athletes"].append(
        {"athlete":{"id":"30","displayName":"Candidate"},"stats":["28","0-1","0-0","0-0","2","6","8","4","2","2","0","0"]})
    return real_teams(s)

class StreamingShadowTests(unittest.TestCase):
    def setUp(self):
        with patch.object(ledger_tests,"game",side_effect=lambda *a,**k:real_teams(game(*a,**k))),patch.object(ledger_tests,"summary",side_effect=three_player_summary):
            ledger_tests.LedgerTests.setUp(self)
        b=bundle();p=b["leagues"][0]["ours_roster"]["payload"]["data"]["players"][0]
        p.update(isUndroppable=False,isEditable=True,isKeeper={"status":False})
        inp=self.private/"capture.json";inp.write_text(json.dumps(b));root=self.private/"shadow"
        q=archive(self.out,D,inp,root,trials=100,clock=lambda:ISSUE)
        self.arch=root/q["archive_id"]
        self.market=self.private/"market.json"
        self.player={"playerId":"33","id":"33","name":"Candidate","team":"BOS","position":"Util","acquisitionState":"free_agent"}
        self.data={"market_schema_version":1,"markets":[{"league_id":LID,**wrapped(
            {"leagueKey":LID,"freeAgents":[self.player]},CAP+timedelta(minutes=2))}]}
    def run_case(self):
        self.market.write_text(json.dumps(self.data))
        # Test the real paired simulation separately from the population-value guard:
        # the tiny fixture cannot provide meaningful category z-score dispersion.
        with patch("shadow_streaming.value_protection",return_value=(set(),{"10","20","30"})):
            return run_streaming(self.arch,self.market,ISSUE,100)["leagues"][0]
    def test_real_pair_and_cap(self):
        q=self.run_case();self.assertEqual(q["status"],"SHADOW_COMPARED",q)
        s=q["top_comparisons"][0]
        self.assertEqual(s["add_player"],"Candidate")
        self.assertEqual(s["total_remaining_starts"],1)
        self.assertFalse(s["verified_move"])
        self.assertIn("HOLD",q["decision"])
        self.assertAlmostEqual(s["paired_matchup_win_frequency_gain"],s["matchup_simulation_frequency"]["ours"]-q["hold"]["matchup_simulation_frequency"]["ours"])
    def test_exact_position_no_inferred_util(self):
        self.assertEqual(exact_positions({"position":"PG,SG"}),{"PG","SG"})
        self.player["position"]="PG,SG"
        self.assertEqual(self.run_case()["status"],"SHADOW_HOLD")
    def test_waiver_status_and_owned_exclusions(self):
        for key,val in (("acquisitionState","waivers"),("acquisitionState",None),("status","O"),("playerId","11")):
            with self.subTest(key=key,val=val):
                old=dict(self.player);self.player[key]=val
                if key=="playerId":self.player["id"]=val
                self.assertEqual(self.run_case()["status"],"SHADOW_HOLD")
                self.player.clear();self.player.update(old)
    def test_duplicate_market_or_wrong_league_blocks(self):
        self.data["markets"][0]["payload"]["data"]["freeAgents"].append(dict(self.player))
        self.assertEqual(self.run_case()["status"],"BLOCKED")
        self.data["markets"][0]["payload"]["data"]["freeAgents"].pop()
        self.data["markets"][0]["payload"]["data"]["leagueKey"]="incorrect"
        self.assertEqual(self.run_case()["status"],"BLOCKED")
    def test_stale_market_blocks(self):
        self.data["markets"][0]["captured_at_utc"]=(CAP-timedelta(minutes=20)).isoformat()
        self.assertEqual(self.run_case()["status"],"BLOCKED")
    def test_protection_flags_and_value(self):
        p={"isUndroppable":False,"isEditable":True,"isKeeper":{"status":False},"selectedPosition":"BN"}
        h={"athlete":"10","recent_minutes":21,"season_minutes":22}
        self.assertIsNone(protected(p,h,set(),{"10"}))
        self.assertIn("category",protected(p,h,{"10"},{"10"}))
        self.assertIn("uncertain",protected(p,h,set(),set()))
        self.assertIn("workload",protected(p,{**h,"season_minutes":30},set(),{"10"}))
        self.assertIn("status",protected({**p,"status":"O"},h,set(),{"10"}))
        self.assertIn("flags",protected({**p,"isEditable":False},h,set(),{"10"}))
    def test_cohort_protection_rank_and_ties(self):
        perf={"players":{}}
        for i in range(5):
            perf["players"][str(i)]={"category_impact":{w:{"cohort_eligible":True,"z_score":{k:float(i) for k in LEAGUES[LID]}} for w in ("season","last10")}}
        p,c=value_protection(perf,LID)
        self.assertEqual(p,{"3","4"});self.assertEqual(len(c),5)
        perf["players"]["2"]["category_impact"]["last10"]["z_score"]={k:3. for k in LEAGUES[LID]}
        self.assertIn("2",value_protection(perf,LID)[0])

if __name__=="__main__":unittest.main()
