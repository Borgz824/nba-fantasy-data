import contextlib
import csv
import io
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from streaming_optimizer import optimize, matching, REQUIRED_ATTESTATIONS, main
from test_predictive_matchup import fixture, SOURCE, CAPTURE, NOW_SIM
from test_player_performance import row


def setup(lid="478.l.31010"):
    rows,league,snap=fixture(lid)
    # Synthetic candidate has more starts and markedly stronger counting production.
    rows += [row(i,aid="30",team="LAL",name="Strong FA",fgm=8,fga=10,
                 ftm=3,fta=3,three=3,threea=4,oreb=3,dreb=8,ast=9,stl=3,blk=3,to=0)
             for i in range(10,21)]
    days=["2026-12-22","2026-12-23","2026-12-24"]
    opt={"optimizer_schema_version":1,"league_id":lid,"week":9,
         "captured_at_utc":CAPTURE.isoformat(),"moves_remaining":2,"roster_limit":1,
         "validation":{k:True for k in REQUIRED_ATTESTATIONS},
         "drop_candidates":[{"player_id":"11","can_drop_now":True,"protected":False,"locked":False}],
         "free_agents":[{"playerId":"33","name":"Strong FA","team":"LAL","status":"",
                         "acquisitionState":"free_agent","available_now":True,"availability_reviewed":True,"effective_for_all_remaining_dates":True}],
         "calendar":{"timezone":"UTC","end_date":days[-1],"slots_by_date":{d:["G"] for d in days},
                     "hold_assignments":{days[0]:{"G":"11"},days[1]:{"G":"11"},days[2]:{}},
                     "eligible_slots_by_player":{"11":{d:["G"] if i<2 else [] for i,d in enumerate(days)},
                                                 "33":{d:["G"] for d in days}},
                     "remaining_game_cap":None}}
    return rows,league,snap,opt


class OptimizerTests(unittest.TestCase):
    def run_case(self,change=None,lid="478.l.31010",**kw):
        r,l,s,o=setup(lid)
        if change:change(r,l,s,o)
        return optimize(r,l,s,o,SOURCE,trials=200,now=NOW_SIM,**kw)

    def assertBlocked(self,q,message=None):
        self.assertFalse(q["ready"]);self.assertEqual(q["scenarios"],[]);self.assertTrue(q["blockers"])
        if message:self.assertIn(message,str(q["blockers"]))

    def test_optimizer_screens_swap_with_paired_results(self):
        q=self.run_case()
        self.assertTrue(q["ready"])
        self.assertEqual(q["evaluated_scenarios"],1)
        p=q["scenarios"][0]
        self.assertEqual(p["net_remaining_starts"],1)
        self.assertEqual(p["starts_by_id"],{"33":3})
        self.assertEqual(p["drop_players"],["Player A"])
        self.assertEqual(p["add_players"],["Strong FA"])
        self.assertAlmostEqual(sum(p["matchup_simulation_frequency"].values()),1)
        self.assertAlmostEqual(p["paired_matchup_win_frequency_gain"],
            p["matchup_simulation_frequency"]["ours"]-q["hold"]["matchup_simulation_frequency"]["ours"])
        self.assertAlmostEqual(p["paired_matchup_win_frequency_gain"],p["paired_win_switch_gain"]-p["paired_win_switch_loss"])
        self.assertEqual(len(p["category_win_frequency_gain"]),9)
        self.assertNotEqual(q["recommendation"],"REVIEW_MOVE") # historical exploratory mode

    def test_pwt_13_categories(self):
        q=self.run_case(lid="478.l.33011")
        self.assertTrue(q["ready"]);self.assertEqual(len(q["scenarios"][0]["category_win_frequency_gain"]),13)

    def test_reproducibility(self):
        self.assertEqual(self.run_case(seed=12),self.run_case(seed=12))

    def test_no_acquisitions_remaining_hold(self):
        q=self.run_case(lambda r,l,s,o:o.update(moves_remaining=0))
        self.assertTrue(q["ready"]);self.assertEqual(q["recommendation"],"HOLD");self.assertEqual(q["scenarios"],[])

    def test_protected_locked_and_unverified_drop_excluded(self):
        for k,v in (("protected",True),("locked",True),("can_drop_now",False),("protected",None)):
            with self.subTest(k=k,v=v):
                q=self.run_case(lambda r,l,s,o:o["drop_candidates"][0].update({k:v}))
                self.assertTrue(q["ready"]);self.assertEqual(q["eligible_drop_count"],0)
                self.assertEqual(q["recommendation"],"HOLD");self.assertTrue(q["excluded_candidates"])

    def test_waiver_unavailable_delayed_or_injured_add_excluded(self):
        for k,v in (("acquisitionState","waivers"),("available_now",False),
                    ("effective_for_all_remaining_dates",False),("availability_reviewed",False),("status","DTD"),("team","PHI")):
            with self.subTest(k=k,v=v):
                q=self.run_case(lambda r,l,s,o:o["free_agents"][0].update({k:v}))
                self.assertTrue(q["ready"]);self.assertEqual(q["eligible_add_count"],0)
                self.assertEqual(q["scenarios"],[])

    def test_missing_attestation_blocks(self):
        for k in REQUIRED_ATTESTATIONS:
            with self.subTest(k=k):
                self.assertBlocked(self.run_case(lambda r,l,s,o:o["validation"].update({k:False})),k)

    def test_baseline_preflight_inherited(self):
        self.assertBlocked(self.run_case(lambda r,l,s,o:s["validation"].update(future_starts_verified=False)),
                           "future_starts_verified")

    def test_negative_or_boolean_move_budget_blocked(self):
        for v in (-1,True,1.5):
            self.assertBlocked(self.run_case(lambda r,l,s,o:o.update(moves_remaining=v)),"moves_remaining")

    def test_roster_limit_validated(self):
        self.assertBlocked(self.run_case(lambda r,l,s,o:o.update(roster_limit=0)),"roster_limit")

    def test_duplicate_and_owned_agent_rejected(self):
        self.assertBlocked(self.run_case(lambda r,l,s,o:o["free_agents"].append(o["free_agents"][0])),"duplicate")
        self.assertBlocked(self.run_case(lambda r,l,s,o:o["free_agents"][0].update(playerId="11")),"rostered")

    def test_drop_of_opponent_banned(self):
        self.assertBlocked(self.run_case(lambda r,l,s,o:o["drop_candidates"][0].update(player_id="22")),"on our roster")

    def test_hold_calendar_count_mismatch_fails(self):
        self.assertBlocked(self.run_case(lambda r,l,s,o:o["calendar"]["hold_assignments"].update({"2026-12-23":{}})),"reconcile")

    def test_invalid_calendar_date_or_ineligible_slot(self):
        self.assertBlocked(self.run_case(lambda r,l,s,o:o["calendar"]["slots_by_date"].pop("2026-12-23")),"every remaining")
        self.assertBlocked(self.run_case(lambda r,l,s,o:o["calendar"]["eligible_slots_by_player"]["33"].update({"2026-12-22":["C"]})),"eligible slots")

    def test_cap_limits_addition_to_two_starts(self):
        q=self.run_case(lambda r,l,s,o:o["calendar"].update(remaining_game_cap=2))
        self.assertTrue(q["ready"])
        self.assertEqual(q["scenarios"][0]["starts_by_id"]["33"],2)
        self.assertEqual(q["scenarios"][0]["net_remaining_starts"],0)

    def test_cap_violated_by_hold_blocks(self):
        self.assertBlocked(self.run_case(lambda r,l,s,o:o["calendar"].update(remaining_game_cap=1)),"HOLD exceeds")

    def test_no_slot_no_streaming_plan(self):
        q=self.run_case(lambda r,l,s,o:o["calendar"]["eligible_slots_by_player"].update({"33":{d:[] for d in o["calendar"]["slots_by_date"]}}))
        self.assertTrue(q["ready"]);self.assertEqual(q["evaluated_scenarios"],0)
        self.assertEqual(q["no_feasible_new_start_combinations"],1);self.assertEqual(q["recommendation"],"HOLD")

    def test_market_timestamp_alignment(self):
        self.assertBlocked(self.run_case(lambda r,l,s,o:o.update(captured_at_utc=(CAPTURE-timedelta(minutes=1)).isoformat())),"aligned")

    def test_same_strength_no_guaranteed_move(self):
        def change(r,l,s,o):
            # Constant, identical historical contributions at identical starts.
            r[:]=[x for x in r if x["athlete_id"]=="20"]
            r.extend(row(i,aid="10",team="BOS",name="Player A") for i in range(10,21))
            r.extend(row(i,aid="30",team="LAL",name="Strong FA") for i in range(10,21))
            o["calendar"]["remaining_game_cap"]=2
        q=self.run_case(change)
        self.assertTrue(q["ready"])
        self.assertFalse(q["scenarios"][0]["review_candidate"])

    def test_clear_simulated_improvement_review_not_execution(self):
        def change(r,l,s,o):
            r[:]=[x for x in r if x["athlete_id"]!="10"]
            r.extend(row(i,aid="10",team="BOS",name="Player A",fgm=1,fga=10,ftm=0,fta=3,
                         three=0,threea=4,oreb=0,dreb=1,ast=0,stl=0,blk=0,to=4) for i in range(10,21))
        q=self.run_case(change)
        self.assertEqual(q["recommendation"],"REVIEW_SCENARIO_ONLY")
        self.assertEqual(q["scenarios"][0]["paired_matchup_win_frequency_gain"],1)
        self.assertTrue(q["scenarios"][0]["review_candidate"])
        q=self.run_case(change,source_status="certified_post_game")
        self.assertEqual(q["recommendation"],"REVIEW_MOVE")
        self.assertEqual(q["review_plan"]["add_ids"],["33"])

    def test_same_athlete_as_owned_candidate_excluded(self):
        q=self.run_case(lambda r,l,s,o:o["free_agents"][0].update(name="Player A",team="BOS"))
        self.assertTrue(q["ready"]);self.assertEqual(q["eligible_add_count"],0)

    def test_duplicate_espn_candidate_ids_excluded(self):
        def change(r,l,s,o):
            clone=dict(o["free_agents"][0],playerId="99")
            o["free_agents"].append(clone)
            o["calendar"]["eligible_slots_by_player"]["99"]=o["calendar"]["eligible_slots_by_player"]["33"]
        q=self.run_case(change)
        self.assertTrue(q["ready"]);self.assertEqual(q["eligible_add_count"],0)

    def test_hold_stable_when_market_pool_changes(self):
        def change(r,l,s,o):
            r.extend(row(i,aid="50",team="MIL",name="Other FA") for i in range(10,21))
            o["free_agents"].append(dict(o["free_agents"][0],playerId="55",name="Other FA",team="MIL"))
            o["calendar"]["eligible_slots_by_player"]["55"]=o["calendar"]["eligible_slots_by_player"]["33"]
        self.assertEqual(self.run_case()["hold"],self.run_case(change)["hold"])

    def two_moves(self,r,l,s,o):
        r.extend([row(i,aid="40",team="MIA",name="Player C",fgm=3,fga=10) for i in range(10,21)])
        r.extend([row(i,aid="50",team="MIL",name="FA D",fgm=8,fga=10) for i in range(10,21)])
        l["players"].append({"playerId":"44","name":"Player C","team":"MIA"})
        s["ours"]["player_ids"].append("44");s["ours"]["remaining_starts_by_id"]["44"]=1
        o["roster_limit"]=2
        o["drop_candidates"].append({"player_id":"44","can_drop_now":True,"protected":False,"locked":False})
        o["free_agents"].append({"playerId":"55","name":"FA D","team":"MIL","status":"",
                                 "acquisitionState":"free_agent","available_now":True,"availability_reviewed":True,"effective_for_all_remaining_dates":True})
        c=o["calendar"]
        for d in c["slots_by_date"]:c["slots_by_date"][d].append("F")
        c["hold_assignments"]["2026-12-22"]["F"]="44"
        c["eligible_slots_by_player"]["44"]={d:["F"] if d=="2026-12-22" else [] for d in c["slots_by_date"]}
        c["eligible_slots_by_player"]["55"]={d:["G","F"] for d in c["slots_by_date"]}

    def test_two_move_plans_respect_unique_slots_and_budget(self):
        q=self.run_case(self.two_moves,max_moves=2)
        self.assertTrue(q["ready"])
        both=next(p for p in q["scenarios"] if p["moves"]==2)
        self.assertEqual(both["starts_by_id"],{"33":3,"55":3})
        for day,assign in both["lineup_assignments"].items():
            self.assertEqual(len(assign),len(set(assign.values())))
        for p in q["scenarios"]:
            if "44" not in p["drop_ids"]:
                self.assertEqual(p["lineup_assignments"]["2026-12-22"]["F"],"44")
                self.assertEqual(p["starts_by_id"]["44"],1)
        def one(r,l,s,o):
            self.two_moves(r,l,s,o);o["moves_remaining"]=1
        q=self.run_case(one,max_moves=2)
        self.assertTrue(all(p["moves"]<=1 for p in q["scenarios"]))

    def test_combination_screening_cap_fails_without_silent_truncation(self):
        self.assertBlocked(self.run_case(self.two_moves,max_moves=2,max_scenarios=2),"screening cap")

    def test_matching_can_reallocate_flexible_addition(self):
        edges={"1":{"d":["A","B"]},"2":{"d":["A"]}}
        assigned=matching(["1","2"],{"A","B"},edges,"d")
        self.assertEqual(assigned,{"A":"2","B":"1"})

    def test_undefined_ratio_cannot_rank(self):
        def change(r,l,s,o):
            for side in ("ours","opponent"):
                s[side]["current_totals"]={k:0 for k in s[side]["current_totals"]}
            s["opponent"]["remaining_starts_by_id"]["22"]=0
        q=self.run_case(change)
        self.assertTrue(q["ready"])
        self.assertFalse(q["scenarios"][0]["eligible_for_ranking"])
        self.assertEqual(q["recommendation"],"HOLD")

    def test_cli_input_failure_replaces_stale_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"private";root.mkdir()
            dest=root/"report.json";dest.write_text('{"ready":true}')
            args=["streaming_optimizer.py","--stats",str(root/"missing.csv"),"--source-as-of",SOURCE.isoformat(),
                  "--rosters",str(root/"rosters.json"),"--matchup",str(root/"matchup.json"),
                  "--optimizer",str(root/"optimizer.json"),"--out",str(dest)]
            with patch("sys.argv",args),contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit):main()
            q=json.loads(dest.read_text());self.assertFalse(q["ready"])
            self.assertEqual(q["source_status"],"input_validation_failed")

    def test_private_cli_and_no_input_overwrite(self):
        rows,league,snap,opt=setup()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);private=root/"private";private.mkdir()
            stats=root/"stats.csv"
            with stats.open("w",newline="") as f:
                w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
            rp=private/"rosters.json";rp.write_text(json.dumps({"leagues":[league]}))
            mp=private/"matchup.json";mp.write_text(json.dumps(snap))
            op=private/"optimizer.json";op.write_text(json.dumps(opt))
            out=private/"report.json"
            args=["streaming_optimizer.py","--stats",str(stats),"--source-as-of",SOURCE.isoformat(),
                  "--rosters",str(rp),"--matchup",str(mp),"--optimizer",str(op),"--trials","100","--out",str(out)]
            with patch("sys.argv",args),patch("streaming_optimizer.utcnow",return_value=NOW_SIM),contextlib.redirect_stdout(io.StringIO()):
                main()
            q=json.loads(out.read_text());self.assertTrue(q["ready"]);self.assertTrue(q["private"])
            with patch("sys.argv",args[:-1]+[str(op)]),contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):main()


if __name__=="__main__":unittest.main()
