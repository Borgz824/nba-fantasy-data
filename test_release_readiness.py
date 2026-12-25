import copy
import json
import tempfile
import unittest
import zipfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import test_prediction_accuracy as ledger_tests
from test_collect import game,summary,D
from test_conditional_forecast import bundle,entry,real_teams,PWT,LID
from test_prediction_accuracy import ISSUE
from prediction_accuracy import digest
from collect import NBA_TZ
from postgame_trigger import authorize,bind,slate_status
from conditional_forecast import read_archive
from scheduled_analysis import export_zip,run_daily,index_archives
from release_readiness import assess,recover_inventory,schedule_gate,schedule_marker,ci_gate,REPO,CI_NAME

SHA="a"*40
TASK="example"
class ReadinessTests(unittest.TestCase):
    def setUp(self):
        with patch.object(ledger_tests,"game",side_effect=lambda *a,**k:real_teams(game(*a,**k))),patch.object(ledger_tests,"summary",side_effect=lambda g:real_teams(summary(g))):
            ledger_tests.LedgerTests.setUp(self)
        self.b=bundle();self.b["leagues"].append(entry(PWT))
        self.input=self.private/"capture.json";self.input.write_text(json.dumps(self.b))
        self.root=self.private/"shadow"
        self.report=run_daily(self.out,D,self.input,self.root,self.private/"report.json",clock=lambda:ISSUE,trials=100)
        today=ISSUE.astimezone(NBA_TZ).date()
        self.schedule={"generated_at":ISSUE.isoformat(),"date_from":(today-timedelta(days=3)).isoformat(),"date_to":today.isoformat(),
                       "games":[{"id":"complete","scheduled":"2026-12-22T00:00:00Z","home":"BOS","away":"NYK","status":"closed"}]}
        self.authorization=authorize(self.schedule,[],self.out,ISSUE)
        self.report=bind(self.report,self.authorization)
        self.aid=self.report["forecast_archive"]["archive_id"]
        self.z=self.private/"archive.zip";export_zip(self.root/self.aid,self.z)
        self.manifest=[{"archive_id":self.aid,"zip_path":str(self.z),"zip_sha256":digest(self.z.read_bytes())}]
        self.ci={"repository":REPO,"queried_commit":SHA,"event":"pull_request",
                 "workflow_runs":[{"id":1,"name":CI_NAME,"status":"completed","conclusion":"success"}]}
        self.dest=self.private/"recovered";self.dest.mkdir(mode=0o700)
    def test_recovery_restores_exact_inventory(self):
        q=recover_inventory(self.manifest,self.dest)
        self.assertEqual(q["status"],"PASS")
        self.assertEqual(index_archives(self.root),index_archives(self.dest))
    def test_missing_archive_fails(self):
        self.z.unlink()
        self.assertEqual(recover_inventory(self.manifest,self.dest)["status"],"BLOCKED")
    def test_modified_archive_fails_even_with_new_zip_hash(self):
        tmp=self.private/"tampered.zip"
        with zipfile.ZipFile(self.z) as orig,zipfile.ZipFile(tmp,"w") as new:
            for n in orig.namelist():
                new.writestr(n,b"{}" if n.endswith("/input.json") else orig.read(n))
        self.manifest[0].update(zip_path=str(tmp),zip_sha256=digest(tmp.read_bytes()))
        self.assertEqual(recover_inventory(self.manifest,self.dest)["status"],"BLOCKED")
        self.assertEqual(index_archives(self.dest)["groups"],[])
    def test_wrong_inventory_id_fails(self):
        self.manifest[0]["archive_id"]="b"*64
        self.assertEqual(recover_inventory(self.manifest,self.dest)["status"],"BLOCKED")
        self.assertFalse((self.dest/self.aid).exists())
    def test_ci_latest_failed_or_wrong_candidate(self):
        self.assertEqual(ci_gate(self.ci,SHA)["status"],"PASS")
        self.assertEqual(ci_gate(self.ci,"b"*40)["status"],"BLOCKED")
        self.ci["workflow_runs"].append({"id":2,"name":CI_NAME,"status":"completed","conclusion":"failure"})
        self.assertEqual(ci_gate(self.ci,SHA)["status"],"BLOCKED")
    def test_no_run_no_finals_stays_staged(self):
        q=assess(self.manifest,self.ci,{},self.report,[],[],self.dest,SHA,TASK,ISSUE,ISSUE+timedelta(minutes=1))
        self.assertEqual(q["gates"]["private_recovery"]["status"],"PASS")
        self.assertEqual(q["gates"]["prospective_finals"]["status"],"BLOCKED")
        self.assertEqual(q["gates"]["scheduled_execution"]["status"],"BLOCKED")
        self.assertFalse(q["production_approved"])
    def test_schedule_marker_needs_full_exact_report(self):
        rec=read_archive(self.root/self.aid)
        self.assertIn(self.aid,schedule_marker(self.report,rec,SHA,self.root/self.aid))
        self.report["leagues"][0]["pre_game"]["week"]=-1
        with self.assertRaises(ValueError):schedule_marker(self.report,rec,SHA,self.root/self.aid)
    def test_schedule_completed_and_marker_required(self):
        # Synthetic schedule metadata is test-only, never part of live UAT.
        from zoneinfo import ZoneInfo
        due=ISSUE.astimezone(ZoneInfo("Asia/Manila")).replace(minute=0,second=0,microsecond=0)
        anchor=due-timedelta(hours=12)
        now=ISSUE+timedelta(minutes=1)
        rec=read_archive(self.root/self.aid)
        marker=schedule_marker(self.report,rec,SHA,self.root/self.aid)
        r={"id":"r1","recorded_status":"completed","scheduled_for":due.isoformat(),"started_at":due.isoformat(),"completed_at":now.isoformat()}
        z={"run_id":"r1","scheduled_for":due.isoformat(),"created_at":now.isoformat(),"content_text":marker,
           "is_failure_message":False,"requires_user_action":False,"content_truncated":False}
        a={"id":TASK,"is_enabled":True,"schedule_status":"active","default_timezone":"Asia/Manila",
           "timing_mode":"condition_watch","schedule":"BEGIN:VEVENT\nDTSTART;TZID=Asia/Manila:"+anchor.strftime("%Y%m%dT%H%M%S")+"\nRRULE:FREQ=HOURLY\nEND:VEVENT",
           "run_details":{"last_run":r,"latest_result":z}}
        check=lambda: schedule_gate(a,self.report,self.root,SHA,TASK,anchor,now)["status"]
        self.assertEqual(check(),"PASS")
        z["run_id"]="other";self.assertEqual(check(),"BLOCKED");z["run_id"]="r1"
        z["content_text"]="completed";self.assertEqual(check(),"BLOCKED");z["content_text"]=marker
        r["recorded_status"]="failed";self.assertEqual(check(),"BLOCKED");r["recorded_status"]="completed"
        z["content_truncated"]=True;self.assertEqual(check(),"BLOCKED");z["content_truncated"]=False
        observed=a["schedule"];a["schedule"]=observed.replace("FREQ=HOURLY","FREQ=DAILY")
        self.assertEqual(check(),"BLOCKED");a["schedule"]=observed
        a["timing_mode"]="exact_schedule";self.assertEqual(check(),"BLOCKED");a["timing_mode"]="condition_watch"
        self.assertEqual(schedule_gate(a,self.report,self.root,SHA,TASK,anchor+timedelta(days=1),now)["status"],"BLOCKED")
        old=r["scheduled_for"];r["scheduled_for"]=(due-timedelta(minutes=5)).isoformat()
        z["scheduled_for"]=r["scheduled_for"];self.assertEqual(check(),"BLOCKED")
        r["scheduled_for"]=old;z["scheduled_for"]=old;self.assertEqual(check(),"PASS")
        # Subsequent quiet polls may not erase a completed report's review evidence.
        a["run_details"]["last_run"]={"id":"quiet","recorded_status":"no_update"}
        a["run_details"]["run_history"]={"runs":[r]}
        self.assertEqual(check(),"PASS")
        a["run_details"]["run_history"]={"runs":[]};self.assertEqual(check(),"BLOCKED")
    def test_condition_watch_early_dispatch_uses_actual_time_not_nominal(self):
        # Synthetic metadata only. Use an actual bound fixture issued before
        # the nominal hour; never rewrite timestamps of an archived report.
        from zoneinfo import ZoneInfo
        due=(ISSUE+timedelta(minutes=10)).astimezone(ZoneInfo("Asia/Manila"))
        issue=ISSUE
        now=due-timedelta(minutes=2)
        anchor=due-timedelta(hours=12)
        root=self.root
        report=self.report
        marker=schedule_marker(report,read_archive(root/self.aid),SHA,root/self.aid)
        run={"id":"early-run","recorded_status":"completed","scheduled_for":due.isoformat(),
             "started_at":(due-timedelta(minutes=15,seconds=30)).isoformat(),
             "completed_at":(issue+timedelta(minutes=4)).isoformat()}
        result={"run_id":"early-run","scheduled_for":due.isoformat(),"created_at":(issue+timedelta(minutes=3)).isoformat(),
                "content_text":marker,"is_failure_message":False,"requires_user_action":False,"content_truncated":False}
        obs={"id":TASK,"is_enabled":True,"schedule_status":"active","default_timezone":"Asia/Manila",
             "timing_mode":"condition_watch","schedule":"BEGIN:VEVENT\nDTSTART;TZID=Asia/Manila:"+anchor.strftime("%Y%m%dT%H%M%S")+"\nRRULE:FREQ=HOURLY\nEND:VEVENT",
             "run_details":{"last_run":run,"latest_result":result}}
        check=lambda a=obs,r=report,c=SHA: schedule_gate(a,r,root,c,TASK,anchor,now)
        q=check()
        self.assertEqual(q["status"],"PASS")
        self.assertEqual(q["start_offset_seconds"],-930)
        self.assertEqual(q["scheduled_for"],(ISSUE+timedelta(minutes=10)).isoformat())
        # At the inclusive bound, but never a fraction of a second earlier.
        for seconds,expected in ((1200,"PASS"),(1200.000001,"BLOCKED"),(3600,"BLOCKED")):
            with self.subTest(early_seconds=seconds):
                a=copy.deepcopy(obs);a["run_details"]["last_run"]["started_at"]=(due-timedelta(seconds=seconds)).isoformat()
                self.assertEqual(check(a)["status"],expected)
        # Other evidence cannot be bypassed by an accepted dispatch offset.
        for target,field,value in (
            ("run","recorded_status","no_update"),
            ("run","completed_at",(issue-timedelta(seconds=1)).isoformat()),
            ("run","started_at",(issue+timedelta(seconds=1)).isoformat()),
            ("run","completed_at",(now+timedelta(seconds=1)).isoformat()),
            ("result","created_at",(issue-timedelta(seconds=1)).isoformat()),
            ("result","scheduled_for",(due+timedelta(hours=1)).isoformat()),
            ("result","run_id","manual-test"),
            ("result","requires_user_action",True),
            ("result","is_failure_message",True),
            ("result","content_text","no report"),
            ("result","content_truncated",True),
        ):
            with self.subTest(target=target,field=field,value=value):
                a=copy.deepcopy(obs);a["run_details"]["last_run" if target=="run" else "latest_result"][field]=value
                self.assertEqual(check(a)["status"],"BLOCKED")
        self.assertEqual(check(c="b"*40)["status"],"BLOCKED")
        a=copy.deepcopy(obs);a["id"]="another-monitor";self.assertEqual(check(a)["status"],"BLOCKED")
        a=copy.deepcopy(obs);a["run_details"]["last_run"]={"id":"quiet","recorded_status":"no_update"}
        a["run_details"]["run_history"]={"runs":[run,copy.deepcopy(run)]}
        self.assertEqual(check(a)["status"],"BLOCKED")
        a["run_details"]["run_history"]={"runs":[run]}
        self.assertEqual(check(a)["status"],"PASS")
        bad=copy.deepcopy(report);bad["postgame_trigger"]["schedule"]["games"][0]["status"]="live"
        self.assertEqual(check(r=bad)["status"],"BLOCKED")
    def test_completed_slate_required_before_artifact(self):
        s=copy.deepcopy(self.schedule);s["games"].append({"id":"pending","scheduled":"2026-12-22T03:00:00Z","home":"LAL","away":"GSW","status":"live"})
        self.assertEqual(authorize(s,[],self.out,ISSUE)["status"],"WAIT_SLATE")
        s["games"][1]["status"]="closed"
        self.assertEqual(authorize(s,[],self.out,ISSUE)["status"],"WAIT_CERTIFIED_ARTIFACT")
        s["games"].pop();self.assertEqual(authorize(s,[str(D)],self.out,ISSUE)["status"],"ALREADY_REPORTED")
        s["games"][0]["away"]="LAL"
        self.assertEqual(authorize(s,[],self.out,ISSUE)["status"],"WAIT_CERTIFIED_ARTIFACT")
    def test_new_started_slate_blocks_previous_final(self):
        now=ISSUE+timedelta(hours=9)
        s=copy.deepcopy(self.schedule);s["generated_at"]=now.isoformat()
        s["games"].append({"id":"new","scheduled":"2026-12-22T12:00:00Z","home":"LAL","away":"GSW","status":"live"})
        self.assertEqual(slate_status(s,[],now)["status"],"WAIT_SLATE")
        self.assertEqual(slate_status(s,[],now)["target_nba_date"],"2026-12-22")
    def test_stale_schedule_rejected_and_trigger_tamper_rejected(self):
        s=copy.deepcopy(self.schedule);s["generated_at"]=(ISSUE-timedelta(hours=2)).isoformat()
        with self.assertRaises(ValueError):authorize(s,[],self.out,ISSUE)
        rec=read_archive(self.root/self.aid);r=copy.deepcopy(self.report)
        r["postgame_trigger"]["schedule"]["games"][0]["status"]="live"
        with self.assertRaises(ValueError):schedule_marker(r,rec,SHA,self.root/self.aid)
    def test_both_prospective_finals_not_statistical_release(self):
        now=ISSUE+timedelta(days=6);caps=[]
        for e in self.b["leagues"]:
            c=copy.deepcopy(e["matchup"]);c["captured_at_utc"]=now.isoformat();c["payload"]["data"]["matchups"][0]["status"]="postevent";caps.append(c)
        q=assess(self.manifest,self.ci,{},self.report,caps,[],self.dest,SHA,TASK,ISSUE,now)
        self.assertEqual(q["gates"]["prospective_finals"]["status"],"PASS")
        self.assertEqual(q["gates"]["statistical_review"]["status"],"BLOCKED")
        self.assertFalse(q["production_approved"])

if __name__=="__main__":unittest.main()
