import copy
import json
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import test_prediction_accuracy as ledger_tests
from test_collect import game,summary,D,NOW
from test_prediction_accuracy import CAP,ISSUE,OBS
from conditional_forecast import (analyze,archive,read_archive,evaluate_final,match_slots,
                                  schedule_days,reported_unavailability)

LID="478.l.31010"
PWT="478.l.33011"


def real_teams(value):
    return json.loads(json.dumps(value).replace('"AAA"','"BOS"').replace('"BBB"','"NY"'))


def wrapped(data,when=CAP):
    return {"captured_at_utc":when.isoformat(),"payload":{"success":True,"data":data}}


def entry(lid=LID):
    def side(pid):
        cats=[("9004003","10/20"),("9007006","4/5"),("10","2"),("12","26"),("15","10"),
              ("16","5"),("17","2"),("18","1"),("19","4"),("5",".500"),("8",".800")]
        display={"9004003","9007006"}
        if lid==PWT:
            cats.extend([("7","4"),("6","5"),("9","5"),("11",".400"),("13","2"),("14","8")])
            display.update(("6","9"))
        return {"teamId":pid,"teamKey":lid+".t."+pid,"teamName":"Team "+pid,"gamesRemaining":1,
                "categoryScore":{"wins":0,"losses":0,"ties":13 if lid==PWT else 9},
                "categories":[{"statId":i,"value":v,"isDisplayOnly":i in display,
                               "result":None if i in display else "tie"} for i,v in cats]}
    m={"leagueKey":lid,"currentWeek":9,"matchupWeek":9,"matchups":[{"week":9,"status":"in_progress","home":side("1"),"away":side("2")}]}
    rules={"leagueKey":lid,"currentWeek":9,"scoringType":"head","rosterPositions":[{"position":"Util","count":1,"positionType":"P"}]}
    def roster(tid,pid,name,team):
        return {"teamKey":lid+".t."+tid,"snapshot":{"type":"current"},
                "players":[{"playerId":pid,"name":name,"team":team,"eligiblePositions":["Util"],"selectedPosition":"Util"}]}
    return {"league_id":lid,"team_id":"1","matchup":wrapped(m),"rules":wrapped(rules),
            "ours_roster":wrapped(roster("1","11","Player A","BOS")),
            "opponent_roster":wrapped(roster("2","22","Player B","NY"))}


def bundle():
    return {"conditional_schema_version":1,"leagues":[entry()],
            "schedule":{"generated_at":ISSUE.isoformat(),"date_from":"2026-12-22","date_to":"2026-12-27",
                        "games":[{"id":"g1","scheduled":"2026-12-23T00:00:00Z","home":"BOS","away":"NYK","status":"scheduled"},
                                 {"id":"g2","scheduled":"2026-12-25T00:00:00Z","home":"BOS","away":"NYK","status":"scheduled"}]}}


class ConditionalTests(unittest.TestCase):
    def setUp(self):
        with patch.object(ledger_tests,"game",side_effect=lambda *a,**k:real_teams(game(*a,**k))),patch.object(ledger_tests,"summary",side_effect=lambda g:real_teams(summary(g))):
            ledger_tests.LedgerTests.setUp(self)
        self.b=bundle()
        self.input=self.private/"conditional.json"
        self.dir=self.private/"shadow"

    def run_case(self):
        return analyze(self.out,D,self.b,ISSUE,trials=100)

    def issue(self):
        self.input.write_text(json.dumps(self.b))
        return archive(self.out,D,self.input,self.dir,trials=100,clock=lambda:ISSUE)

    def test_both_leagues_and_model_separation(self):
        self.b["leagues"].append(entry(PWT))
        q=self.run_case()
        self.assertFalse(q["starts_verified"])
        self.assertFalse(q["authoritative_matchup_end_verified"])
        for i,r in enumerate(q["leagues"]):
            self.assertEqual(r["status"],"SHADOW_READY",r)
            self.assertEqual(r["plans"]["ours"]["slot_maximum"],2)
            self.assertEqual(r["plans"]["ours"]["estimated_starts"],1)
            self.assertEqual(len(r["scenarios"]["estimated"]["categories"]),9 if i==0 else 13)
            self.assertEqual(r["scenarios"]["uncapped_slots"]["remaining_starts"]["ours"],2)
            self.assertEqual(r["scenarios"]["ours_reduced"]["remaining_starts"]["ours"],0)
            self.assertFalse(r["scenarios"]["estimated"]["starts_verified"])

    def test_stale_capture_blocks_without_contaminating_other_league(self):
        self.b["leagues"].append(entry(PWT))
        self.b["leagues"][0]["ours_roster"]["captured_at_utc"]=(NOW-timedelta(minutes=1)).isoformat()
        q=self.run_case()
        self.assertEqual([r["status"] for r in q["leagues"]],["BLOCKED","SHADOW_READY"])

    def test_stale_duplicate_live_or_incomplete_schedule(self):
        for change in ("stale","duplicate","live","range"):
            self.b=bundle()
            s=self.b["schedule"]
            if change=="stale":s["generated_at"]=(ISSUE-timedelta(hours=3)).isoformat()
            elif change=="duplicate":s["games"].append(dict(s["games"][0]))
            elif change=="live":s["games"][0]["status"]="in_progress"
            else:s["date_to"]="2026-12-26"
            with self.assertRaises(ValueError):self.run_case()

    def test_bad_category_or_roster_membership_blocked(self):
        self.b["leagues"][0]["matchup"]["payload"]["data"]["matchups"][0]["home"]["categories"][-1]["result"]="win"
        self.assertEqual(self.run_case()["leagues"][0]["status"],"BLOCKED")
        self.b=bundle();self.b["leagues"][0]["ours_roster"]["payload"]["data"]["teamKey"]="wrong"
        self.assertEqual(self.run_case()["leagues"][0]["status"],"BLOCKED")

    def test_injury_tag_and_official_date_specific_exclusions(self):
        self.b["leagues"][0]["ours_roster"]["payload"]["data"]["players"][0]["status"]="O"
        q=self.run_case()["leagues"][0]
        self.assertEqual(q["plans"]["ours"]["estimated_starts"],0)
        self.b=bundle()
        self.b["injury_report"]={"source_url":"https://ak-static.cms.nba.com/referee/injury/example.pdf",
             "reported_at_utc":CAP.isoformat(),"entries":[{"nba_date":"2026-12-22","team":"BOS","player":"Player A","status":"Out"}]}
        q=self.run_case()["leagues"][0]
        self.assertEqual(q["plans"]["ours"]["slot_maximum"],1)

    def test_matching_does_not_double_count_multislot_players(self):
        q=match_slots({"a":["G","Util"],"b":["G"],"c":["Util"]},{"a":30,"b":20,"c":10})
        self.assertEqual(len(q),2);self.assertEqual(len(set(q.values())),2)
        self.assertIn("a",q.values());self.assertIn("b",q.values())

    def test_archive_idempotence_and_evidence_tampering(self):
        r=self.issue();self.assertEqual(r["status"],"ARCHIVED_SHADOW")
        p=self.dir/r["archive_id"]
        self.assertEqual(self.issue()["status"],"ALREADY_ARCHIVED")
        record=read_archive(p)
        self.assertEqual(record["basis"],"estimated_conditional")
        self.assertFalse(self.ledger.exists())
        (p/"input.json").write_text("{}")
        with self.assertRaisesRegex(ValueError,"evidence hash"):read_archive(p)

    def test_same_final_outcome_evaluation_and_nonfinal_rejection(self):
        r=self.issue()
        p=self.dir/r["archive_id"]
        final=copy.deepcopy(self.b["leagues"][0]["matchup"])
        final["captured_at_utc"]=(ISSUE+timedelta(days=6)).isoformat()
        now=ISSUE+timedelta(days=6,minutes=1)
        with self.assertRaises(ValueError):evaluate_final(p,final,now)
        final["payload"]["data"]["matchups"][0]["status"]="postevent"
        q=evaluate_final(p,final,now)
        self.assertEqual(q["metrics"]["finalized_matchups"],1)
        self.assertEqual(q["basis"],"estimated_conditional")
        self.assertEqual(q["actual"]["score"]["tie"],9)
        self.assertFalse(self.ledger.exists())

    def test_no_private_archive_in_public_artifact(self):
        self.input.write_text(json.dumps(self.b))
        with self.assertRaises(ValueError):archive(self.out,D,self.input,self.out/"private",clock=lambda:ISSUE)

    def test_block_unknown_scheduled_identity_without_archival(self):
        self.b["leagues"][0]["ours_roster"]["payload"]["data"]["players"][0]["name"]="Different Name"
        q=self.issue();self.assertEqual(q["status"],"BLOCKED")
        self.assertEqual(list(self.dir.iterdir()),[])


if __name__=="__main__":unittest.main()
