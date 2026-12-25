#!/usr/bin/env python3
"""Read-only release review: recover receipts, re-score finals, inspect observed CI/schedule evidence."""
import argparse
import json
import re
import tempfile
import zipfile
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from collect import timestamp, utcnow
from conditional_forecast import LEAGUES, read_archive
from prediction_accuracy import canonical, digest, private_path, MIN_REVIEW_MATCHUPS
from scheduled_analysis import ERRORS, HEX, index_archives, new_output, restore
from shadow_accuracy import accuracy, signature
from identity_review import write_private
from postgame_trigger import verify_bound

REPO = "Borgz824/nba-fantasy-data"
CI_NAME = "Validate Fantasy Data"
MANILA = ZoneInfo("Asia/Manila")
COMMIT = re.compile(r"[0-9a-f]{40}")
MARKER = "SHADOW_UAT_RECEIPT_V1"
# Hourly condition watches may be dispatched shortly before their nominal slot.
# Bounded, not configurable by evidence; retain actual timestamps unmodified.
MAX_EARLY_DISPATCH = timedelta(minutes=20)
LIMITS = [
    "CI and automation snapshots must come from authorized connectors for the exact queried commit/task; local JSON is not signed attestation.",
    "Recovery proves only the expected inventory supplied by the authorized Library lookup, not that an unknown earlier receipt never existed.",
    "One observed successful scheduled execution is an operational review gate, not a reliability guarantee.",
    "Schedule validation uses the approved hourly condition-watch anchor, matching completed result, and revalidated completed-slate authorization; observed dispatch may start at most 20 minutes before its nominal slot. Quiet polls, pre-game checks and manual runs never clear the primary gate.",
    "One evaluated prospective final per league is an end-to-end evaluation gate; 30 distinct finals and positive paired Brier skill per league/model are a separate statistical review gate.",
    "No production promotion, model fitting, legally verified future starts, transaction validation, merge or roster mutation is implemented.",
]


def gate(ok, reason, **extra):
    return {"status": "PASS" if ok else "BLOCKED", "reason": reason, **extra}


def recover_inventory(entries, root):
    """Restore into a new empty directory; detect missing, wrong, duplicate or damaged ZIPs."""
    if not isinstance(entries, list) or not entries:
        raise ValueError("nonempty expected Library inventory required")
    seen = set(); recovered = []; blocked = []
    for e in entries:
        aid = e["archive_id"]
        if not HEX.fullmatch(aid) or aid in seen:
            raise ValueError("invalid or duplicate expected archive ID")
        seen.add(aid)
        try:
            path = private_path(e["zip_path"])
            expected = e["zip_sha256"]
            if not HEX.fullmatch(expected) or digest(path.read_bytes()) != expected:
                raise ValueError("ZIP hash mismatch")
            # Restore into isolated temp, only then accept exact expected ID.
            with tempfile.TemporaryDirectory(prefix=".inventory-", dir=root) as work:
                q = restore(path, Path(work))
                if q["archive_id"] != aid:
                    raise ValueError("expected archive ID mismatch")
            q = restore(path, root)
            recovered.append(q["archive_id"])
        except (*ERRORS, zipfile.BadZipFile):
            blocked.append(aid)
    idx = index_archives(root)
    ok = not blocked and not idx["invalid_archives"] and bool(idx["groups"])
    return gate(ok, "all expected receipts restored" if ok else "missing, incorrect or invalid expected receipt",
                expected_count=len(seen), restored_count=len(recovered),
                recovered_archive_ids=sorted(recovered), blocked_archive_ids=sorted(blocked))


def ci_gate(e, candidate):
    try:
        if e["repository"] != REPO or e["queried_commit"] != candidate or e["event"] != "pull_request":
            raise ValueError("wrong CI query")
        runs = [r for r in e["workflow_runs"] if r["name"] == CI_NAME]
        r = max(runs, key=lambda x: x["id"])
        ok = r["status"] == "completed" and r["conclusion"] == "success"
        return gate(ok, "latest exact-candidate PR validation succeeded" if ok else "latest candidate validation not successful",
                    workflow_run_id=r["id"])
    except ERRORS:
        return gate(False, "no matching exact-candidate CI observation")


def schedule_marker(report, receipt, candidate, archive_path):
    """Bind a full two-league READY_SHADOW report to its recovered forecast receipt."""
    if not COMMIT.fullmatch(candidate) or report["private"] is not True or report["basis"] != "scheduled_shadow":
        raise ValueError("invalid report or commit")
    if report["status"] != "READY_SHADOW" or report["source"]["status"] != "READY":
        raise ValueError("daily report did not pass")
    a = report["forecast_archive"]
    if a["status"] not in ("ARCHIVED_SHADOW", "ALREADY_ARCHIVED") or a["archive_id"] != receipt["archive_id"]:
        raise ValueError("archive mismatch")
    if report["target_nba_date"] != receipt["report"]["target_nba_date"]:
        raise ValueError("target mismatch")
    run = timestamp(report["run_utc"]);issued = timestamp(receipt["issued_utc"])
    if not run <= issued <= run+timedelta(minutes=5):
        raise ValueError("report/receipt time mismatch")
    by_lid = {x["league_id"]:x for x in receipt["report"]["leagues"] if x["status"]=="SHADOW_READY"}
    if len(report["leagues"]) != len(LEAGUES) or set(by_lid) != set(LEAGUES):
        raise ValueError("both leagues required")
    if {x["league_id"] for x in report["leagues"]} != set(LEAGUES):
        raise ValueError("league coverage mismatch")
    for l in report["leagues"]:
        if (l["scoreboard"]["status"] != "READY" or l["post_game"]["status"] != "READY"
                or l["pre_game"] != by_lid[l["league_id"]]):
            raise ValueError("daily report incomplete or does not match archived forecast")
    verify_bound(report, Path(archive_path)/"public")
    return " ".join((MARKER, candidate, receipt["archive_id"], digest(canonical(report))))


def schedule_gate(observation, report, root, candidate, task_id, first_due, now):
    """Only conclude an observed release-bound scheduled result from actual task run metadata."""
    try:
        if observation["id"] != task_id or observation["is_enabled"] is not True or observation["schedule_status"] != "active":
            raise ValueError("wrong or inactive task")
        anchor = timestamp(first_due).astimezone(MANILA)
        if anchor.second or anchor.microsecond:
            raise ValueError("condition-watch anchor must be a whole minute")
        expected_schedule = [
            "BEGIN:VEVENT", "DTSTART;TZID=Asia/Manila:"+anchor.strftime("%Y%m%dT%H%M%S"),
            "RRULE:FREQ=HOURLY", "END:VEVENT",
        ]
        if (observation["default_timezone"] != "Asia/Manila"
                or observation["timing_mode"] != "condition_watch"
                or observation["schedule"].strip().splitlines() != expected_schedule):
            raise ValueError("observed condition-watch schedule does not match approved first-due anchor")
        d = observation["run_details"];z = d["latest_result"];r = d["last_run"]
        # Later quiet polls are not successes, but a matched earlier completed
        # report can still be reviewed if the connector returns its actual record.
        if r is None or r["id"] != z["run_id"]:
            matches=[x for x in d.get("run_history",{}).get("runs",[]) if x["id"]==z["run_id"]]
            if len(matches)!=1:raise ValueError("no matching actual historical run")
            r=matches[0]
        if (r["recorded_status"] != "completed" or z["run_id"] != r["id"] or z["is_failure_message"] is not False
                or z["requires_user_action"] is not False or z["content_truncated"] is not False):
            raise ValueError("no complete matching scheduled result")
        due = timestamp(r["scheduled_for"]);start = timestamp(r["started_at"]);end = timestamp(r["completed_at"])
        if (due < anchor or (due-anchor).total_seconds()%3600!=0
                or not due-MAX_EARLY_DISPATCH <= start <= end <= now or timestamp(z["scheduled_for"]) != due
                or not start <= timestamp(z["created_at"]) <= now):
            raise ValueError("not observed at configured schedule")
        if not start <= timestamp(report["run_utc"]) <= end or timestamp(report["run_utc"]) > timestamp(z["created_at"]):
            raise ValueError("report outside scheduled run")
        aid=report["forecast_archive"]["archive_id"]
        if not HEX.fullmatch(aid):raise ValueError("invalid scheduled archive ID")
        rec=read_archive(root/aid)
        marker=schedule_marker(report,rec,candidate,root/aid)
        if marker not in z["content_text"].replace("`","").splitlines():
            raise ValueError("scheduled result lacks exact archived report marker")
        return gate(True, "matching completed scheduled result and archived two-league report observed", run_id=r["id"], scheduled_for=due.isoformat(),
                    started_at=start.isoformat(), start_offset_seconds=(start-due).total_seconds())
    except ERRORS:
        return gate(False, "no matching completed scheduled result for this candidate")


def assess(manifest, ci, observation, report, finals, prior, root, candidate, task_id, first_due, now):
    now=timestamp(now)
    if not COMMIT.fullmatch(candidate):
        raise ValueError("exact candidate commit required")
    recovery=recover_inventory(manifest, root)
    q=accuracy(root, finals, prior, now)
    idx=index_archives(root)
    latest={}
    for group in idx["groups"]:
        for aid in group["archive_ids"]:
            rec=read_archive(root/aid);lid=group["identity"]["league_id"]
            t=timestamp(rec["issued_utc"])
            if lid not in latest or t>latest[lid][0]:
                latest[lid]=(t,signature(rec))
    evaluated={r["identity"]["league_id"] for r in q["primary_matchup_records"]
               if r["status"]=="EVALUATED_SHADOW"}
    clean = recovery["status"]=="PASS" and not(q["conflicting_finals"] or q["invalid_finals"] or q["invalid_archives"])
    per_league={}
    for lid in LEAGUES:
        sig=latest.get(lid,(None,None))[1]
        m=next((g for g in q["metrics_by_league_model"]
                if g["league_id"]==lid and g["model_fingerprint"]==sig),None)
        per_league[lid]={"model_fingerprint":sig,"n":m["metrics"]["matchup_outcomes"]["n"] if m else 0,
                         "brier_skill":m["brier_skill_vs_current_leader"] if m else None,
                         "review_status":m["review_status"] if m else "NO_MODEL_EVIDENCE"}
    gates={
        "ci":ci_gate(ci,candidate),
        "private_recovery":recovery,
        "scheduled_execution":schedule_gate(observation,report,root,candidate,task_id,first_due,now),
        "prospective_finals":gate(clean and evaluated==set(LEAGUES),"official prospective final evaluation required in both leagues",
                                   finalized_distinct_matchups=q["finalized_distinct_matchups"],conflicting_finals=q["conflicting_finals"],
                                   invalid_finals=q["invalid_finals"]),
        "statistical_review":gate(clean and all(v["review_status"]=="REVIEW_ELIGIBLE_NOT_PROMOTED" for v in per_league.values()),
                                  "distinct finalized outcomes and positive paired Brier skill required for each latest league/model",
                                  review_threshold=MIN_REVIEW_MATCHUPS,leagues=per_league),
        "verified_future_starts_and_transactions":gate(False,"conditional provider estimates do not establish legal counted starts or transactions"),
        "explicit_production_approval":gate(False,"staged rollout; separate user approval and release review required"),
    }
    operational=all(gates[k]["status"]=="PASS" for k in ("ci","private_recovery","scheduled_execution","prospective_finals"))
    return {"schema_version":1,"private":True,"basis":"production_readiness_review","checked_utc":now.isoformat(),
            "candidate_commit":candidate,"gates":gates,"operational_review_ready":operational,
            "production_approved":False,"promotion":"KEEP_STAGED","distinct_matchups":q["distinct_matchups"],
            "limitations":LIMITS}


def main():
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest="command",required=True)
    a=sub.add_parser("marker")
    a.add_argument("--report",required=True);a.add_argument("--archive",required=True);a.add_argument("--commit",required=True)
    a=sub.add_parser("audit")
    for arg in ("manifest","observations","commit","task-id","first-due","out"):
        a.add_argument("--"+arg,required=True)
    a.add_argument("--scheduled-report");a.add_argument("--finals");a.add_argument("--prior-evaluation",action="append",default=[])
    v=p.parse_args()
    try:
        if v.command=="marker":
            print(schedule_marker(json.loads(private_path(v.report).read_text()),read_archive(v.archive),v.commit,private_path(v.archive)));return 0
        inp=[private_path(x) for x in (v.manifest,v.observations,v.scheduled_report,v.finals,*v.prior_evaluation) if x]
        dest=new_output(v.out,inp);dest.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        read=lambda x:json.loads(private_path(x).read_text()) if x else {}
        ob=read(v.observations)
        with tempfile.TemporaryDirectory(prefix=".readiness-",dir=dest.parent) as root:
            q=assess(read(v.manifest)["receipts"],ob.get("ci",{}),ob.get("automation",{}),read(v.scheduled_report),
                     read(v.finals).get("finals",[]),[read(x) for x in v.prior_evaluation],Path(root),
                     v.commit,v.task_id,v.first_due,timestamp(utcnow()))
        write_private(dest,q);print("KEEP_STAGED");return 0 if q["operational_review_ready"] else 2
    except (*ERRORS,zipfile.BadZipFile):
        print("BLOCKED — invalid readiness evidence");return 2

if __name__=="__main__":raise SystemExit(main())
