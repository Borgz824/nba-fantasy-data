import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from collect import collect, atomic_json, sha256
from identity_engine import validate_crosswalk
from player_performance import (analyze, attach_rosters, certified_report, main,
                                minutes_played, prepare)
from player_store import import_certified, export_database
from test_collect import game, summary, nba_date, NOW, D, START

ASOF = datetime(2026,12,22,12,tzinfo=timezone.utc)
BASE = datetime(2026,12,1,0,tzinfo=timezone.utc)


def row(i=0, aid="1", team="BOS", name="Test Player", minutes="24:30",
        fgm=5,fga=10,ftm=2,fta=2,three=1,threea=3,oreb=1,dreb=4,ast=4,stl=1,blk=1,to=2):
    return {"game_id":str(100+i), "athlete_id":aid,"player":name,"team":team,"opponent":"NY",
            "game_date_utc":(BASE+timedelta(days=i)).isoformat(),"minutes":minutes,
            "fgm":fgm,"fga":fga,"ftm":ftm,"fta":fta,"3pm":three,"3pa":threea,
            "oreb":oreb,"dreb":dreb,"reb":oreb+dreb,"ast":ast,"stl":stl,"blk":blk,"to":to,
            "pts":2*fgm+three+ftm,"fg_pct":"","ft_pct":"","three_pct":""}


def games(n,**kw):
    return [row(i,**kw) for i in range(n)]


class PerformanceTests(unittest.TestCase):
    def report(self, rows):
        return analyze(rows,ASOF)[0]

    def test_minutes_formats(self):
        self.assertEqual(minutes_played("30:30"),30.5)
        self.assertEqual(minutes_played("23"),23)
        self.assertEqual(minutes_played("0"),0)
        for v in ("1:60","-1","--","NaN","1:2:3",None,True):
            with self.subTest(v=v), self.assertRaises((ValueError,TypeError)):
                minutes_played(v)

    def test_latest_windows_sorted_by_game_date_not_id(self):
        rows=games(12)
        for i,r in enumerate(rows):r["game_id"]=str(200-i)
        p=self.report(rows[::-1])["players"]["1"]
        self.assertEqual([p["windows"][k]["games"] for k in ("season","last5","last10","last20")],[12,5,10,12])
        self.assertEqual(p["windows"]["last5"]["first_game_utc"],(BASE+timedelta(days=7)).isoformat())

    def test_aggregate_ratios_not_mean_of_percentages(self):
        rows=[row(0,fgm=1,fga=1,three=0,threea=0),row(1,fgm=1,fga=9,three=0,threea=0)]
        s=self.report(rows)["players"]["1"]["windows"]["season"]
        self.assertAlmostEqual(s["ratios"]["fg_pct"],.2)
        self.assertIsNone(s["ratios"]["three_pct"])

    def test_per36_uses_total_minutes(self):
        s=self.report([row(0,minutes="12"),row(1,minutes="36")])["players"]["1"]["windows"]["season"]
        self.assertAlmostEqual(s["per36"]["pts"],26*36/48)
        self.assertEqual(s["per_game"]["minutes"],24)

    def test_zero_minutes_no_division(self):
        s=self.report([row(minutes="0")])["players"]["1"]["windows"]["season"]
        self.assertIsNone(s["per36"]["pts"])

    def test_consistency_and_single_game(self):
        s=self.report([row(0,minutes="20"),row(1,minutes="30")])["players"]["1"]["windows"]["season"]
        self.assertEqual(s["variation"]["minutes"],{"median":25,"stddev":5,"min":20,"max":30})
        s=self.report([row()])["players"]["1"]["windows"]["season"]
        self.assertIsNone(s["variation"]["minutes"]["stddev"])
        self.assertEqual(s["sample_quality"],"limited")

    def test_nonoverlapping_form_and_role_change(self):
        rows=games(5,minutes="20")+[row(i,minutes="30",fgm=7) for i in range(5,10)]
        t=self.report(rows)["players"]["1"]["recent_form"]
        self.assertEqual(t["minutes_signal"],"increasing")
        self.assertEqual(t["per_game_delta"]["pts"],4)
        self.assertEqual(t["per_game_delta"]["minutes"],10)
        self.assertEqual((t["recent_games"],t["prior_games"]),(5,5))

    def test_short_form_no_trend(self):
        t=self.report(games(9))["players"]["1"]["recent_form"]
        self.assertEqual(t["status"],"insufficient_sample")
        self.assertIsNone(t["per_game_delta"])

    def test_trade_comparison_contiguous_stint(self):
        rows=games(5)+[row(i,team="LAL",minutes="34") for i in range(5,10)]
        rows += [row(10,team="BOS")]
        p=self.report(rows)["players"]["1"]
        self.assertEqual(p["windows"]["season"]["games"],11)
        self.assertEqual(p["team_context"]["observed_stints"],3)
        self.assertEqual(p["team_context"]["latest_stint"]["games"],1)
        self.assertEqual(p["team_context"]["prior_stint"]["games"],5)
        self.assertEqual(p["team_context"]["comparison"]["status"],"insufficient_sample")
        self.assertTrue(p["recent_form"]["crosses_team_change"])

    def test_cutoff_excludes_future_appearances(self):
        rows=games(5)+[row(40)]
        p=self.report(rows)
        self.assertEqual(p["source_counts"]["rows_after_cutoff_excluded"],1)
        self.assertEqual(p["players"]["1"]["windows"]["season"]["games"],5)
        self.assertEqual(p["players"]["1"]["days_since_last_observed_game"],17.5)

    def test_unknown_not_zero_game(self):
        unknown=row(1,minutes="--",fgm=0,fga=0,three=0,threea=0,ftm=0,fta=0,
                    oreb=0,dreb=0,ast=0,stl=0,blk=0,to=0)
        r=self.report([row(),unknown])
        self.assertEqual(r["source_counts"]["unknown_participation_excluded"],1)
        self.assertEqual(r["players"]["1"]["windows"]["season"]["games"],1)

    def test_bad_count_or_duplicate_blocks(self):
        for rows in ([row(),row()], [row(minutes="--")],
                     [dict(row(),pts=99)], [dict(row(),ast=float("nan"))],
                     [dict(row(),fgm=11)], [dict(row(),reb=8)]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.report(rows)

    def test_weighted_category_impact_and_turnovers_reversed(self):
        a=games(5,aid="1",fgm=5,fga=10,to=1)
        b=games(5,aid="2",name="Other",fgm=8,fga=10,to=3)
        c=games(5,aid="3",name="No shots",fgm=0,fga=0,three=0,threea=0,to=2)
        q=self.report(a+b+c)
        self.assertAlmostEqual(q["benchmarks"]["season"]["pooled_shooting_ratios"]["fg_pct"],.65)
        aa=q["players"]["1"]["category_impact"]["season"]
        bb=q["players"]["2"]["category_impact"]["season"]
        cc=q["players"]["3"]["category_impact"]["season"]
        self.assertAlmostEqual(aa["raw_effect"]["fg_pct"],-1.5)
        self.assertAlmostEqual(bb["raw_effect"]["fg_pct"],1.5)
        self.assertEqual(cc["raw_effect"]["fg_pct"],0)
        self.assertGreater(aa["z_score"]["to"],bb["z_score"]["to"])
        self.assertIsNone(aa["z_score"]["ast"])

    def test_small_sample_excluded_from_benchmark(self):
        r=self.report(games(5)+[row(aid="2",name="Other",fgm=10)])
        self.assertEqual(r["benchmarks"]["season"]["eligible_players"],1)
        self.assertIsNone(r["players"]["2"]["category_impact"]["season"]["raw_effect"])
        self.assertIsNone(r["players"]["1"]["category_impact"]["season"]["z_score"]["pts"])

    def test_no_attempts_cohort_null_ratios(self):
        r=self.report(games(5,fgm=0,fga=0,three=0,threea=0,ftm=0,fta=0))
        self.assertIsNone(r["benchmarks"]["season"]["pooled_shooting_ratios"]["fg_pct"])
        self.assertIsNone(r["players"]["1"]["category_impact"]["season"]["raw_effect"]["fg_pct"])

    def test_private_view_unmatched_profile_is_null_and_status_retained(self):
        report,rows=analyze(games(5),ASOF)
        leagues=[{"league_id":"478.l.31010","players":[
            {"name":"Test Player","team":"BOS","playerId":"22","status":"INJ"},
            {"name":"Missing","team":"BOS","playerId":"33"}]}]
        v=attach_rosters(report,rows,leagues)
        self.assertTrue(v["private"])
        p,m=v["leagues"]["478.l.31010"]
        self.assertEqual(p["profile"]["espn_athlete_id"],"1")
        self.assertEqual(p["injury_status_snapshot"],"INJ")
        self.assertIsNone(m["profile"])
        self.assertEqual(len(v["identity_issues"]),1)

    def test_reviewed_roster_mapping_preserves_trade_history(self):
        report,rows=analyze(games(5),ASOF)
        cross=validate_crosswalk({"schema_version":1,"entries":[{"yahoo_player_key":"478.p.22",
            "espn_athlete_id":"1","reviewed_name":"Test Player","reviewed_at":ASOF.isoformat(),"evidence":"Reviewed synthetic profiles"}]})
        v=attach_rosters(report,rows,[{"league_id":"478.l.33011","players":[
            {"name":"Test Player","team":"LAL","playerId":"22"}]}],cross)
        p=v["leagues"]["478.l.33011"][0]
        self.assertEqual(p["identity_method"],"reviewed_crosswalk")
        self.assertTrue(p["identity_warning"])
        self.assertEqual(p["profile"]["windows"]["season"]["games"],5)


class CertifiedPerformanceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.out=self.root/"output"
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

    def test_certified_export_public_and_reconciled(self):
        q=certified_report(self.out,D,now=NOW)
        self.assertEqual(q["source_status"],"certified_post_game")
        self.assertEqual(q["source_counts"]["confirmed_rows"],2)
        self.assertEqual(q["player_count"],2)
        self.assertEqual(q["source_manifest_sha256"],sha256(self.out/"coverage.json"))
        self.assertNotIn("yahoo_player",json.dumps(q))

    def test_tampered_database_or_import_identity_rejected(self):
        p=self.out/"store_validation.json"
        report=json.loads(p.read_text())
        report["import_id"]="wrong"
        atomic_json(p,report)
        with self.assertRaisesRegex(ValueError,"does not match"):
            certified_report(self.out,D,now=NOW)

    def test_database_bytes_tamper_rejected(self):
        with (self.out/"nba_store.sqlite3").open("ab") as f:
            f.write(b"changed")
        with self.assertRaisesRegex(ValueError,"does not match"):
            certified_report(self.out,D,now=NOW)

    def test_legacy_manifest_cannot_be_certified(self):
        p=self.out/"coverage.json"
        manifest=json.loads(p.read_text())
        manifest["schema_version"]=1
        atomic_json(p,manifest)
        with self.assertRaisesRegex(ValueError,"not a certified"):
            certified_report(self.out,D,now=NOW)

    def test_stale_certified_release_rejected(self):
        with self.assertRaisesRegex(ValueError,"stale"):
            certified_report(self.out,D,now=NOW+timedelta(hours=13))

    def test_public_cli_writes_hash_report(self):
        with patch("quality_gate.utcnow",return_value=NOW), patch("sys.argv",[
            "player_performance.py","--certified-dir",str(self.out),"--target-date",D.isoformat()]),contextlib.redirect_stdout(io.StringIO()):
            main()
        q=json.loads((self.out/"performance_validation.json").read_text())
        self.assertEqual(q["performance_sha256"],sha256(self.out/"player_performance.json"))
        self.assertEqual(q["status"],"READY")

    def test_certified_private_cli_actual_bridge_and_separate_output(self):
        roster=self.root/"private"/"rosters.json"
        roster.parent.mkdir()
        roster.write_text(json.dumps({"leagues":[{"league_id":"478.l.31010","players":[
            {"name":"Player A","team":"AAA","playerId":"55","selectedPosition":"G"}]}]}))
        dest=roster.with_name("roster_performance.json")
        with patch("quality_gate.utcnow",return_value=NOW), patch("sys.argv",["player_performance.py",
            "--certified-dir",str(self.out),"--target-date",D.isoformat(),
            "--rosters",str(roster),"--out",str(dest)]),contextlib.redirect_stdout(io.StringIO()):
            main()
        result=json.loads(dest.read_text())
        self.assertEqual(result["source_status"],"certified_post_game")
        self.assertTrue(result["private"])
        self.assertEqual(result["leagues"]["478.l.31010"][0]["profile"]["espn_athlete_id"],"10")
        self.assertFalse((self.out/"player_performance.json").exists())

    def test_exploratory_private_output_cannot_overwrite_roster(self):
        dest=self.root/"private"/"rosters.json"
        with patch("sys.argv",["player_performance.py","--stats","data.csv","--rosters",str(dest),
                              "--out",str(dest)]),contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                main()

    def test_private_path_inside_public_artifact_blocked(self):
        with patch("sys.argv",["player_performance.py","--certified-dir",str(self.out),
            "--target-date",D.isoformat(),"--rosters","rosters.json","--out",str(self.out/"private"/"roster.json")]),contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                main()

if __name__=="__main__":
    unittest.main()
