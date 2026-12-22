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
        self.assertIn(self.aid,schedule_marker(self.report,rec,SHA))
        self.report["leagues"][0]["pre_game"]["week"]=-1
        with self.assertRaises(ValueError):schedule_marker(self.report,rec,SHA)
    def test_schedule_completed_and_marker_required(self):
        # Synthetic schedule metadata is test-only, never part of live UAT.
        from zoneinfo import ZoneInfo
        due=ISSUE.astimezone(ZoneInfo("Asia/Manila")).replace(hour=14,minute=0,second=0,microsecond=0)
        if due>ISSUE:due-=timedelta(days=1)
        now=ISSUE+timedelta(minutes=1)
        rec=read_archive(self.root/self.aid)
        marker=schedule_marker(self.report,rec,SHA)
        r={"id":"r1","recorded_status":"completed","scheduled_for":due.isoformat(),"started_at":due.isoformat(),"completed_at":now.isoformat()}
        z={"run_id":"r1","scheduled_for":due.isoformat(),"created_at":now.isoformat(),"content_text":marker,
           "is_failure_message":False,"requires_user_action":False,"content_truncated":False}
        a={"id":TASK,"is_enabled":True,"schedule_status":"active","default_timezone":"Asia/Manila",
           "timing_mode":"exact_schedule","schedule":"BEGIN:VEVENT\nDTSTART;TZID=Asia/Manila:"+due.strftime("%Y%m%dT%H%M%S")+"\nRRULE:FREQ=DAILY\nEND:VEVENT",
           "run_details":{"last_run":r,"latest_result":z}}
        check=lambda: schedule_gate(a,self.report,self.root,SHA,TASK,due,now)["status"]
        self.assertEqual(check(),"PASS")
        z["run_id"]="other";self.assertEqual(check(),"BLOCKED");z["run_id"]="r1"
        z["content_text"]="completed";self.assertEqual(check(),"BLOCKED");z["content_text"]=marker
        r["recorded_status"]="failed";self.assertEqual(check(),"BLOCKED");r["recorded_status"]="completed"
        z["content_truncated"]=True;self.assertEqual(check(),"BLOCKED");z["content_truncated"]=False
        observed=a["schedule"];a["schedule"]=observed.replace("T140000","T220000")
        self.assertEqual(check(),"BLOCKED");a["schedule"]=observed
        a["timing_mode"]="condition_watch";self.assertEqual(check(),"BLOCKED");a["timing_mode"]="exact_schedule"
        self.assertEqual(schedule_gate(a,self.report,self.root,SHA,TASK,due+timedelta(days=1),now)["status"],"BLOCKED")
        old=r["scheduled_for"];r["scheduled_for"]=(due-timedelta(hours=8)).isoformat()
        z["scheduled_for"]=r["scheduled_for"];self.assertEqual(check(),"BLOCKED")
        r["scheduled_for"]=old;z["scheduled_for"]=old;self.assertEqual(check(),"PASS")
    def test_both_prospective_finals_not_statistical_release(self):
        now=ISSUE+timedelta(days=6);caps=[]
        for e in self.b["leagues"]:
            c=copy.deepcopy(e["matchup"]);c["captured_at_utc"]=now.isoformat();c["payload"]["data"]["matchups"][0]["status"]="postevent";caps.append(c)
        q=assess(self.manifest,self.ci,{},self.report,caps,[],self.dest,SHA,TASK,ISSUE,now)
        self.assertEqual(q["gates"]["prospective_finals"]["status"],"PASS")
        self.assertEqual(q["gates"]["statistical_review"]["status"],"BLOCKED")
        self.assertFalse(q["production_approved"])

if __name__=="__main__":unittest.main()
