import json
import tempfile
import unittest
from datetime import datetime,timezone
from pathlib import Path

from bridge import build, METRICS
from identity_engine import IdentityIndex, validate_crosswalk, load_crosswalk
from identity_review import confirm, review
from category_engine import evaluate

LEAGUE="478.l.31010"
NOW=datetime(2026,12,22,tzinfo=timezone.utc)

def record(aid="100",name="Test Player",team="NY",game="1",start="2026-11-01T00:00Z"):
    return {"athlete_id":aid,"player":name,"team":team,"game_id":game,"game_date_utc":start,
            **{k:1 for k in METRICS}}

def roster(pid="10",name="Test Player",team="NYK",**extra):
    return {"name":name,"team":team,"playerId":pid,**extra}

def league(*players):
    return [{"league_id":LEAGUE,"players":list(players)}]

def reviewed(key="478.p.10",aid="100",name="Test Player"):
    return {"yahoo_player_key":key,"espn_athlete_id":aid,"reviewed_name":name,
            "reviewed_at":NOW.isoformat(),"evidence":"Fixture: verified two source profiles"}

def registry(*entries):
    return validate_crosswalk({"schema_version":1,"entries":list(entries)})


class IdentityTests(unittest.TestCase):
    def test_trade_keeps_history_by_athlete_id(self):
        stats=[record(team="NY"),record(team="LAL",game="2",start="2026-12-01T00:00Z")]
        result,issues=build(stats,league(roster(team="LAL")))
        r=result[LEAGUE][0]
        self.assertEqual(issues,[])
        self.assertEqual(r["games"],2)
        self.assertEqual(r["historical_teams"],"LAL,NY")
        self.assertEqual(r["identity_method"],"provisional_name_latest_team")
        self.assertEqual(r["pts_total"],2)

    def test_old_team_does_not_match_provisionally(self):
        stats=[record(),record(team="LAL",game="2",start="2026-12-01T00:00Z")]
        result,issues=build(stats,league(roster(team="NYK")))
        self.assertEqual(result[LEAGUE][0]["match_status"],"team_conflict")
        self.assertEqual(result[LEAGUE][0]["pts_total"],"")
        self.assertEqual(issues[0]["candidates"][0]["latest_team"],"LAL")

    def test_reviewed_trade_before_first_new_game(self):
        stats=[record()]
        result,issues=build(stats,league(roster(team="BOS")),registry(reviewed()))
        r=result[LEAGUE][0]
        self.assertFalse(issues)
        self.assertEqual(r["identity_method"],"reviewed_crosswalk")
        self.assertEqual(r["games"],1)
        self.assertIn("differs",r["identity_warning"])

    def test_same_name_and_team_ambiguous(self):
        index=IdentityIndex([record(),record(aid="200",game="2")])
        self.assertEqual(index.resolve(LEAGUE,roster())["status"],"ambiguous")
        r=index.resolve(LEAGUE,roster(),registry(reviewed()))
        self.assertEqual(r["espn_athlete_id"],"100")
        self.assertEqual(r["method"],"reviewed_crosswalk")

    def test_missing_team_not_name_only_match(self):
        r=IdentityIndex([record()]).resolve(LEAGUE,roster(team=None))
        self.assertEqual(r["status"],"identity_unverified")
        self.assertEqual(r["games"],[])
        self.assertEqual(len(r["candidates"]),1)

    def test_id_collision_across_providers_does_not_match(self):
        r=IdentityIndex([record(aid="10",name="Another Player")]).resolve(LEAGUE,roster())
        self.assertEqual(r["status"],"no_game_logs")

    def test_wrong_season_explicit_key_rejected(self):
        r=IdentityIndex([record()]).resolve(LEAGUE,roster(playerKey="999.p.10"))
        self.assertEqual(r["status"],"identity_unverified")

    def test_registry_name_mismatch_blocks_fallback(self):
        r=IdentityIndex([record()]).resolve(LEAGUE,roster(),registry(reviewed(name="Other Player")))
        self.assertEqual(r["status"],"identity_conflict")

    def test_registry_missing_athlete_not_provisionally_remapped(self):
        r=IdentityIndex([record()]).resolve(LEAGUE,roster(),registry(reviewed(aid="999")))
        self.assertEqual(r["status"],"no_game_logs")
        self.assertEqual(r["games"],[])

    def test_same_athlete_cannot_get_second_yahoo_id(self):
        with self.assertRaisesRegex(ValueError,"conflicting"):
            registry(reviewed(),reviewed(key="478.p.20"))
        r=IdentityIndex([record()]).resolve(LEAGUE,roster(pid="20"),registry(reviewed()))
        self.assertEqual(r["status"],"identity_conflict")
        # Different Yahoo season/game namespace may use a different key.
        self.assertEqual(len(registry(reviewed(),reviewed(key="479.p.20"))),2)

    def test_duplicate_game_rows_block(self):
        r=IdentityIndex([record(),record()]).resolve(LEAGUE,roster())
        self.assertEqual(r["status"],"identity_conflict")

    def test_duplicate_athlete_in_roster_blocked(self):
        result,issues=build([record()],league(roster(),roster(pid="20")))
        self.assertEqual(len(issues),2)
        self.assertTrue(all(r["match_status"]=="identity_conflict" and r["games"]==0 for r in result[LEAGUE]))

    def test_bad_stat_not_silent_zero(self):
        data=record();data["pts"]=""
        result,issues=build([data],league(roster()))
        self.assertEqual(result[LEAGUE][0]["match_status"],"data_invalid")
        self.assertEqual(result[LEAGUE][0]["pts_total"],"")

    def test_engine_propagates_reviewed_registry(self):
        rows,issues=evaluate([record()],league(roster(team="BOS")),min_games=1,crosswalk=registry(reviewed()))
        self.assertFalse(issues)
        self.assertEqual(rows[LEAGUE][0]["identity_method"],"reviewed_crosswalk")

    def test_private_report_and_confirm(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"private"/"crosswalk.json"
            report=review([record()],league(roster(team="BOS")))
            self.assertEqual(report["needs_review"],1)
            self.assertEqual(report["players"][0]["candidates"][0]["espn_athlete_id"],"100")
            confirm([record()],path,"478.p.10","100","Test Player","checked source profiles",now=NOW)
            self.assertEqual(path.stat().st_mode&0o777,0o600)
            report=review([record()],league(roster(team="BOS")),load_crosswalk(path))
            self.assertEqual(report["reviewed"],1)
            with self.assertRaisesRegex(ValueError,"already exists"):
                confirm([record()],path,"478.p.10","100","Test Player","duplicate",now=NOW)
            with self.assertRaisesRegex(ValueError,"private"):
                confirm([record()],Path(d)/"private"/".."/"registry.json","478.p.10","100","Test Player","checked",now=NOW)


if __name__=="__main__":
    unittest.main()
