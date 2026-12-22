import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from collect import atomic_json, collect, sha256
from flaim_matchup_adapter import adapt,totals
from player_store import import_certified,export_database
from player_performance import certified_report
from predictive_matchup import (simulate, preflight, compare_category, validate_totals,
                                METRIC_INDEX, REQUIRED_ATTESTATIONS, certified_inputs, main)
from test_player_performance import row, ASOF
from test_collect import game,summary,nba_date,NOW,D,START

SOURCE=ASOF
CAPTURE=SOURCE+timedelta(hours=1)
NOW_SIM=CAPTURE+timedelta(minutes=15)
LID="478.l.31010"
PWT="478.l.33011"


def fixture(lid=LID):
    # Two distinct players; recent games end one day before capture.
    a=[row(i,aid="10",team="BOS",name="Player A",fgm=5+i%3,fta=3,ftm=2,ast=5,to=1) for i in range(10,21)]
    b=[row(i,aid="20",team="NY",name="Player B",fgm=4+i%2,fta=3,ftm=2,ast=2,to=3) for i in range(10,21)]
    league={"league_id":lid,"players":[{"name":"Player A","team":"BOS","playerId":"11"},
                                        {"name":"Player B","team":"NY","playerId":"22"}]}
    def side(pid,team,starts):
        return {"team_id":team,"player_ids":[pid],"remaining_starts_by_id":{pid:starts},
                "current_totals":{"fgm":10,"fga":20,"ftm":4,"fta":5,"3pm":2,"3pa":5,
                                  "pts":26,"reb":10,"oreb":2,"dreb":8,"ast":5,"stl":2,"blk":1,"to":4}}
    snap={"projection_schema_version":1,"league_id":lid,"week":9,"status":"midevent",
          "captured_at_utc":CAPTURE.isoformat(),"validation":{k:True for k in REQUIRED_ATTESTATIONS},
          "ours":side("11","1",2),"opponent":side("22","2",2)}
    return a+b,league,snap


class PredictiveTests(unittest.TestCase):
    def run_fixture(self, mutate=None, lid=LID, **kw):
        rows,league,snap=fixture(lid)
        if mutate:mutate(rows,league,snap)
        return simulate(rows,league,snap,SOURCE,trials=200,now=NOW_SIM,**kw)

    def assertBlocked(self, result, message=None):
        self.assertFalse(result["ready"])
        self.assertEqual(result["categories"],[])
        self.assertTrue(result["blockers"])
        if message:self.assertIn(message,str(result["blockers"]))

    def test_full_netmon_simulation_and_frequency_normalization(self):
        result=self.run_fixture()
        self.assertTrue(result["ready"])
        self.assertEqual(len(result["categories"]),9)
        self.assertEqual(result["remaining_starts"],{"ours":2,"opponent":2})
        self.assertEqual(sum(result["current_score"].values()),9)
        self.assertAlmostEqual(sum(result["matchup_simulation_frequency"].values()),1)
        self.assertAlmostEqual(sum(x["frequency"] for x in result["scoreline_distribution"]),1)
        for c in result["categories"]:
            self.assertAlmostEqual(sum(c["simulation_frequency"].values()),1)
            for field in ("simulated_ours","simulated_opponent","simulated_signed_margin"):
                d=c[field]
                self.assertLessEqual(d["p10"],d["median"])
                self.assertLessEqual(d["median"],d["p90"])
        self.assertFalse(result["model"]["calibrated"])

    def test_pwt_13_categories(self):
        q=self.run_fixture(lid=PWT)
        self.assertTrue(q["ready"])
        self.assertEqual(len(q["categories"]),13)
        self.assertIn("three_pct",[c["category"] for c in q["categories"]])

    def test_reproducible_seed(self):
        self.assertEqual(self.run_fixture(seed=7),self.run_fixture(seed=7))

    def test_sample_whole_games_preserves_arithmetic(self):
        from predictive_matchup import sample_totals
        import random
        rows,league,snap=fixture(PWT)
        c=preflight(rows,league,snap,SOURCE,"exploratory_unverified",now=NOW_SIM)
        for i in range(20):
            t=sample_totals(c["parts"]["ours"],random.Random(i),.5)
            get=lambda k:t[METRIC_INDEX[k]]
            self.assertEqual(get("pts"),2*get("fgm")+get("3pm")+get("ftm"))
            self.assertEqual(get("reb"),get("oreb")+get("dreb"))
            self.assertLessEqual(get("fgm"),get("fga"))
            self.assertLessEqual(get("ftm"),get("fta"))

    def test_turnovers_reversed_ratio_exact_ties(self):
        a=[0]*len(METRIC_INDEX);b=a.copy()
        a[METRIC_INDEX["fgm"]]=1;a[METRIC_INDEX["fga"]]=3
        b[METRIC_INDEX["fgm"]]=2;b[METRIC_INDEX["fga"]]=6
        a[METRIC_INDEX["to"]]=2;b[METRIC_INDEX["to"]]=3
        self.assertEqual(compare_category(a,b,"fg_pct")[0],"tie")
        self.assertEqual(compare_category(a,b,"to")[0],"ours")
        self.assertEqual(compare_category(a,b,"ft_pct")[0],"unknown")

    def test_zero_starts_deterministic_ties(self):
        def mutate(r,l,s):
            s["ours"]["remaining_starts_by_id"]["11"]=0
            s["opponent"]["remaining_starts_by_id"]["22"]=0
            s["status"]="final"
        q=self.run_fixture(mutate)
        self.assertTrue(q["ready"])
        self.assertEqual(q["matchup_simulation_frequency"]["tie"],1)
        self.assertEqual(q["scoreline_distribution"][0]["tie"],9)

    def test_unknown_ratios_not_zero_or_overall_win(self):
        def mutate(r,l,s):
            for side,pid in (("ours","11"),("opponent","22")):
                s[side]["remaining_starts_by_id"][pid]=0
                s[side]["current_totals"]={k:0 for k in s[side]["current_totals"]}
        q=self.run_fixture(mutate)
        self.assertEqual(q["matchup_simulation_frequency"]["unknown"],1)
        fg=next(c for c in q["categories"] if c["category"]=="fg_pct")
        self.assertEqual(fg["simulation_frequency"]["unknown"],1)
        self.assertIsNone(fg["simulated_ours"]["median"])

    def test_comeback_counting_target_and_frequency(self):
        def mutate(r,l,s):
            s["ours"]["current_totals"]["ast"]=2
            s["opponent"]["current_totals"]["ast"]=5
        q=self.run_fixture(mutate)
        c=next(c for c in q["categories"] if c["category"]=="ast")
        self.assertEqual(c["current"]["leader"],"opponent")
        self.assertEqual(c["comeback_frequency"],1)
        self.assertEqual(c["counting_target_at_opponent_median"]["min_additional_for_strict_win"],8)
        self.assertIn("ast",q["comeback_categories"])

    def test_turnover_target_impossible_when_current_exceeds_opponent(self):
        def mutate(r,l,s):s["ours"]["current_totals"]["to"]=999
        q=self.run_fixture(mutate)
        c=next(c for c in q["categories"] if c["category"]=="to")
        self.assertEqual(c["simulation_frequency"]["opponent"],1)
        self.assertIsNone(c["counting_target_at_opponent_median"]["max_additional_for_strict_win"])

    def test_no_guessed_start_counts_or_names(self):
        self.assertBlocked(self.run_fixture(lambda r,l,s:s["ours"].update(remaining_starts_by_id={"Player A":2})),"ID-keyed")
        self.assertBlocked(self.run_fixture(lambda r,l,s:s["ours"]["remaining_starts_by_id"].update({"11":True})),"explicit integer")

    def test_missing_every_attestation_blocks(self):
        for k in REQUIRED_ATTESTATIONS:
            with self.subTest(flag=k):
                self.assertBlocked(self.run_fixture(lambda r,l,s:s["validation"].update({k:False})),k)

    def test_adapter_error_not_overridden_by_flag(self):
        self.assertBlocked(self.run_fixture(lambda r,l,s:s["validation"].update(ours_errors=[{"reason":"conflict"}])),
                           "adapter reports")

    def test_incomplete_roster_or_overlap_blocked(self):
        self.assertBlocked(self.run_fixture(lambda r,l,s:l["players"].pop()),"do not reconcile")
        def dup(r,l,s):
            s["opponent"].update(player_ids=["11"],remaining_starts_by_id={"11":1})
        self.assertBlocked(self.run_fixture(dup),"overlapping")

    def test_final_matchup_positive_starts_blocked(self):
        self.assertBlocked(self.run_fixture(lambda r,l,s:s.update(status="final")),"completed matchup")

    def test_invalid_totals_missing_nan_and_arithmetic(self):
        for mutate in (lambda d:d.pop("fga"),lambda d:d.update(ast=float("nan")),
                       lambda d:d.update(pts=999),lambda d:d.update(fgm=30),
                       lambda d:d.update(ast=1.5),lambda d:d.update(to=True)):
            self.assertBlocked(self.run_fixture(lambda r,l,s:mutate(s["ours"]["current_totals"])))

    def test_netmon_unscored_three_attempts_not_required(self):
        q=self.run_fixture(lambda r,l,s:[s[k]["current_totals"].pop("3pa") for k in ("ours","opponent")])
        self.assertTrue(q["ready"])
        self.assertBlocked(self.run_fixture(lambda r,l,s:s["ours"]["current_totals"].pop("3pa"),lid=PWT))

    def test_injury_or_team_conflict_blocks_positive_starts(self):
        self.assertBlocked(self.run_fixture(lambda r,l,s:l["players"][0].update(status="DTD")),"injury")
        self.assertBlocked(self.run_fixture(lambda r,l,s:l["players"][0].update(team="LAL")),"identity")

    def test_zero_start_injured_unmatched_not_imputed(self):
        def mutate(r,l,s):
            l["players"][0].update(name="Unmatched",status="INJ")
            s["ours"]["remaining_starts_by_id"]["11"]=0
        q=self.run_fixture(mutate)
        self.assertTrue(q["ready"])
        self.assertEqual(q["remaining_starts"]["ours"],0)
        self.assertEqual(q["player_audit"][0]["match_status"],"no_game_logs")

    def test_limited_sample_blocked(self):
        def mutate(r,l,s):r[:]=[x for x in r if x["athlete_id"]=="20" or x["game_id"]=="120"]
        self.assertBlocked(self.run_fixture(mutate),"five-appearance")

    def test_long_inactivity_blocks_positive_starts(self):
        def mutate(r,l,s):
            for x in r:
                if x["athlete_id"]=="10":
                    from collect import timestamp
                    x["game_date_utc"]=(timestamp(x["game_date_utc"])-timedelta(days=20)).isoformat()
        self.assertBlocked(self.run_fixture(mutate),"14 days")

    def test_capture_order_and_staleness(self):
        self.assertBlocked(self.run_fixture(lambda r,l,s:s.update(captured_at_utc=(SOURCE-timedelta(hours=1)).isoformat())),"precede")
        self.assertBlocked(self.run_fixture(lambda r,l,s:s.update(captured_at_utc=(CAPTURE+timedelta(hours=1)).isoformat())),"future-dated")
        rows,l,s=fixture()
        self.assertBlocked(simulate(rows,l,s,SOURCE,"certified_post_game",trials=100,
                                     now=CAPTURE+timedelta(hours=13)),"stale")

    def test_future_log_rows_blocked(self):
        self.assertBlocked(self.run_fixture(lambda r,l,s:r.append(row(30,aid="10"))),"beyond")

    def test_recent_and_season_weight_settings(self):
        a=self.run_fixture(recent_weight=0)
        b=self.run_fixture(recent_weight=1)
        self.assertEqual(a["model"]["season_weight"],1)
        self.assertEqual(b["model"]["season_weight"],0)
        with self.assertRaises(ValueError):self.run_fixture(recent_weight=float("nan"))

    def test_cli_private_output_and_input_overwrite_block(self):
        import csv,contextlib,io
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);private=root/"private";private.mkdir()
            rows,l,s=fixture()
            stats=root/"stats.csv"
            with stats.open("w",newline="") as f:
                w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
            roster=private/"rosters.json";roster.write_text(json.dumps({"leagues":[l]}))
            match=private/"matchups.json";match.write_text(json.dumps(s))
            dest=private/"prediction.json"
            args=["predictive_matchup.py","--stats",str(stats),"--source-as-of",SOURCE.isoformat(),
                  "--rosters",str(roster),"--matchups",str(match),"--trials","100","--out",str(dest)]
            with patch("sys.argv",args),patch("predictive_matchup.utcnow",return_value=NOW_SIM),contextlib.redirect_stdout(io.StringIO()):
                main()
            q=json.loads(dest.read_text())
            self.assertTrue(q["ready"]);self.assertTrue(q["private"])
            self.assertEqual(q["provenance"]["input_sha256"],sha256(stats))
            with patch("sys.argv",args[:-1]+[str(roster)]),contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):main()

    def test_cli_input_failure_replaces_stale_report_with_blocker(self):
        import contextlib,io
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"private";root.mkdir()
            dest=root/"prediction.json";dest.write_text('{"ready":true}')
            args=["predictive_matchup.py","--stats",str(root/"missing.csv"),"--source-as-of",SOURCE.isoformat(),
                  "--rosters",str(root/"rosters.json"),"--matchups",str(root/"matchups.json"),"--out",str(dest)]
            with patch("sys.argv",args),contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit):main()
            q=json.loads(dest.read_text())
            self.assertFalse(q["ready"])
            self.assertEqual(q["source_status"],"input_validation_failed")

    def test_adapter_preflight_flags_are_false(self):
        data={"leagueKey":LID,"matchups":[{"week":9,"home":{"teamId":"1"},"away":{"teamId":"2"}}]}
        q=adapt(data,LID,"1",CAPTURE)
        self.assertEqual(q["captured_at_utc"],CAPTURE.isoformat())
        self.assertFalse(q["validation"]["baseline_aligned"])
        self.assertFalse(q["validation"]["future_starts_verified"])
        self.assertEqual(q["ours"]["remaining_starts_by_id"],{})

    def test_adapter_rejects_nonfinite_and_conflicting_totals(self):
        data={"categories":[{"statId":"12","value":"NaN"},{"statId":"10","value":"1"},
                            {"statId":"10","value":"2"}]}
        n,errors,missing=totals(data,LID)
        self.assertEqual(len(errors),2)
        self.assertIn("pts",missing)
        self.assertEqual(n["3pm"],1)


class CertifiedInputTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.out=self.root/"output"
        g=game()
        def fetch(endpoint,params):
            if endpoint=="scoreboard":
                return {"events":[g] if nba_date(g).strftime("%Y%m%d")==params["dates"] else []}
            return summary(g)
        collect(self.out,self.root/"cache.json",now=NOW,target_date=D,fetcher=fetch,pause=lambda _:None,
                season_start=START,clock=lambda:NOW)
        db=self.root/"cache.sqlite3"
        export=self.out/"nba_store.sqlite3"
        result=import_certified(self.out,db,D,now=NOW)
        export_database(db,export)
        result.update({"target_nba_date":D.isoformat(),"database_sha256":sha256(export),"public_nba_data_only":True})
        atomic_json(self.out/"store_validation.json",result)
        report=certified_report(self.out,D,now=NOW)
        p=self.out/"player_performance.json"
        atomic_json(p,report)
        atomic_json(self.out/"performance_validation.json",{"status":"READY","schema_version":1,"target_nba_date":D.isoformat(),
            "confirmed_rows":2,"source_manifest_sha256":report["source_manifest_sha256"],
            "source_database_sha256":report["source_database_sha256"],"performance_sha256":sha256(p)})

    def test_certified_inputs_reconcile(self):
        rows,as_of,provenance=certified_inputs(self.out,D,now=NOW)
        self.assertEqual(len(rows),2)
        self.assertEqual(as_of,NOW.isoformat())
        self.assertEqual(provenance["performance_sha256"],sha256(self.out/"player_performance.json"))

    def test_tampered_performance_or_missing_phase52_blocks(self):
        (self.out/"player_performance.json").write_text("{}")
        with self.assertRaisesRegex(ValueError,"do not reconcile"):
            certified_inputs(self.out,D,now=NOW)

    def test_stale_artifact_blocks(self):
        with self.assertRaisesRegex(ValueError,"stale"):
            certified_inputs(self.out,D,now=NOW+timedelta(hours=13))


if __name__=="__main__":unittest.main()
