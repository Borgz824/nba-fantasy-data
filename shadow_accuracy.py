#!/usr/bin/env python3
"""Aggregate prospective conditional receipts without correlated forecast double counting."""
import argparse
import json
from collections import defaultdict
from pathlib import Path
from datetime import timedelta

from collect import timestamp,utcnow
from conditional_forecast import read_archive,evaluate_final,provider
from prediction_accuracy import evaluate_group, MIN_REVIEW_MATCHUPS, canonical,digest,private_path
from scheduled_analysis import index_archives,new_output,ERRORS
from identity_review import write_private

LIMITS=["Only original prospective conditional shadow archives and exact official final provider results are scored.",
        "Each distinct league/week/team matchup appears once, using the earliest available archived receipt; later predictions are correlated.",
        "Model code/settings fingerprints and league formats remain separate. Missing earlier receipts make the primary provisional.",
        "Saved historical final captures are revalidated against archived evidence; capture timestamps remain locally attested.",
        "Conflicting final totals or leaders are blocked for review, not silently overwritten. Actual changes require verified correction.",
        "A sample of 30 distinct completed matchups per league/model is a conservative review threshold, not permission to promote or fit a model."]


def signature(rec):
    # Keep independent estimates separate if code/model settings change.
    code={k:v for k,v in rec["evidence"].items() if k.startswith("code/")}
    return digest(canonical({"model":rec["report"]["model"],"settings":rec["report"]["settings"],"code":code}))


def get_prior_captures(reports):
    captures=[]
    for report in reports:
        if report.get("basis")!="estimated_conditional" or report.get("private") is not True:
            raise ValueError("prior report is not a private conditional evaluation")
        if "results" in report:
            for group in report["results"]:
                for item in group["evaluations"]:
                    if item.get("status")=="EVALUATED":
                        result=item["result"]
                        if result.get("basis")!="estimated_conditional":raise ValueError("prior result basis mismatch")
                        c=result["final_provider_capture"]
                        if timestamp(c["captured_at_utc"])!=timestamp(result["observed_utc"]):
                            raise ValueError("prior capture timestamp mismatch")
                        captures.append(c)
        else:
            for item in report["primary_matchup_records"]:
                if item["status"]=="EVALUATED_SHADOW":
                    c=item["final_provider_capture"]
                    if timestamp(c["captured_at_utc"])!=timestamp(item["final_observed_utc"]):
                        raise ValueError("prior capture timestamp mismatch")
                    captures.append(c)
                elif item["status"]=="BLOCKED_FINAL_CONFLICT":
                    captures.extend(item["conflicting_final_captures"])
    return captures


def accuracy(shadow_dir,fresh,prior,now):
    now=timestamp(now);root=private_path(shadow_dir);idx=index_archives(root)
    # Repeated identical provider receipts count once, irrespective of how many reports contain them.
    caps={}
    for c in get_prior_captures(prior):
        observed=timestamp(c["captured_at_utc"])
        if observed>now:raise ValueError("future historical final capture")
        caps[digest(canonical(c))]=(c,observed)
    for c in fresh:
        # Current data must be demonstrably fresh; reject future/old captures.
        _,observed=provider(c,now,now-timedelta(hours=12),age=timedelta(hours=12))
        caps[digest(canonical(c))]=(c,now)
    groups=defaultdict(list);records=[]
    for g in idx["groups"]:
        aid=g["primary_archive_id"];rec=read_archive(root/aid)
        i=g["identity"];lid=i["league_id"];sig=signature(rec)
        league=next(l for l in rec["report"]["leagues"] if l["status"]=="SHADOW_READY" and l["identity"]==i)
        forecast=league["scenarios"]["estimated"]
        item={"identity":i,"primary_archive_id":aid,"model_fingerprint":sig,
              "secondary_receipts":len(g["archive_ids"])-1,"status":"PENDING_FINAL"}
        successes={};invalid_finals=0
        for c,clock in caps.values():
            # Evaluate only the exact previous week/provider and orientation.
            try:
                d=c["payload"]["data"]
                if d["leagueKey"]!=lid or not any(
                    m["week"]==i["week"] and i["ours_team_id"] in (str(m["home"]["teamId"]),str(m["away"]["teamId"]))
                    for m in d["matchups"]):continue
                matching=[m for m in d["matchups"] if m["week"]==i["week"] and i["ours_team_id"] in
                          (str(m["home"]["teamId"]),str(m["away"]["teamId"]))]
                if not any(str(m["status"]).lower() in ("final","postevent","completed","complete") for m in matching):continue
                try:q=evaluate_final(root/aid,c,clock)
                except ERRORS:
                    invalid_finals+=1;continue
                k=digest(canonical(q["actual"]))
                successes.setdefault(k,q)
            except ERRORS:continue
        actual=None
        if len(successes)==1:
            q=next(iter(successes.values()));actual={"actual":q["actual"]}
            item.update({"status":"EVALUATED_SHADOW","final_observed_utc":q["observed_utc"],"actual":q["actual"],
                         "final_provider_capture":q["final_provider_capture"]})
        elif len(successes)>1:
            item["status"]="BLOCKED_FINAL_CONFLICT"
            item["conflicting_final_captures"]=[q["final_provider_capture"] for q in successes.values()]
        elif invalid_finals:item["status"]="BLOCKED_INVALID_FINAL"
        item["invalid_final_capture_count"]=invalid_finals
        groups[(lid,sig)].append(({"forecast":forecast},actual))
        records.append(item)
    summaries=[]
    for (lid,sig),samples in sorted(groups.items()):
        q=evaluate_group(samples);m=q["matchup_outcomes"]
        baseline=m["paired_current_leader_brier"];model=m["paired_model_brier"]
        skill=1-model/baseline if baseline is not None and baseline>0 else None
        enough=m["n"]>=MIN_REVIEW_MATCHUPS
        eligible=(enough and m["paired_baseline_n"]>=MIN_REVIEW_MATCHUPS and skill is not None and skill>0)
        status="REVIEW_ELIGIBLE_NOT_PROMOTED" if eligible else "INSUFFICIENT_SAMPLE" if not enough else "BASELINE_COMPARISON_NOT_PASSED"
        summaries.append({"league_id":lid,"model_fingerprint":sig,"metrics":q,"brier_skill_vs_current_leader":skill,
                          "review_threshold":MIN_REVIEW_MATCHUPS,"review_status":status,"production_approved":False})
    return {"schema_version":1,"private":True,"basis":"estimated_conditional","run_utc":now.isoformat(),
            "primary_matchup_records":records,"metrics_by_league_model":summaries,"invalid_archives":idx["invalid_archives"],
            "distinct_matchups":len(records),"finalized_distinct_matchups":sum(r["status"]=="EVALUATED_SHADOW" for r in records),
            "conflicting_finals":sum(r["status"]=="BLOCKED_FINAL_CONFLICT" for r in records),
            "invalid_finals":sum(r["status"]=="BLOCKED_INVALID_FINAL" for r in records),
            "production_approved":False,"limitations":LIMITS}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shadow-dir",required=True);p.add_argument("--finals");p.add_argument("--prior-evaluation",action="append",default=[])
    p.add_argument("--out",required=True);a=p.parse_args()
    try:
        root=private_path(a.shadow_dir)
        inputs=[private_path(x) for x in a.prior_evaluation]
        if a.finals:inputs.append(private_path(a.finals))
        dest=new_output(a.out,(root,*inputs))
        fresh=json.loads(private_path(a.finals).read_text())["finals"] if a.finals else []
        prior=[json.loads(private_path(x).read_text()) for x in a.prior_evaluation]
        if not isinstance(fresh,list):raise ValueError("finals array required")
        q=accuracy(root,fresh,prior,timestamp(utcnow()))
        write_private(dest,q);print("SHADOW_ACCURACY_WRITTEN")
        return 2 if q["conflicting_finals"] or q["invalid_finals"] or q["invalid_archives"] else 0
    except ERRORS:
        print("BLOCKED — invalid private evaluation evidence");return 2

if __name__=="__main__":raise SystemExit(main())
