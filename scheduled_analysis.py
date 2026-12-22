#!/usr/bin/env python3
"""Private daily Flaim/GitHub shadow worker. Authorized caller supplies fresh captures."""
import argparse
import json
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import date, timedelta
from pathlib import Path

from collect import timestamp, utcnow
from conditional_forecast import (LEAGUES, archive, evaluate_final, get_match,
                                  leaders, provider, read_archive, active_slots)
from daily_analysis import roster_view
from flaim_matchup_adapter import adapt
from player_performance import prepare
from predictive_matchup import certified_inputs, count_score, numeric_id, validate_totals, compare_category
from prediction_accuracy import FINAL, NONFINAL, PUBLIC_FILES, MODEL_FILES, private_path, canonical, digest
from identity_review import write_private

NAMES={"478.l.31010":"NetMon","478.l.33011":"PWT"}
ERRORS=(ValueError,TypeError,KeyError,AttributeError,OverflowError,OSError,sqlite3.Error,StopIteration)
HEX=re.compile(r"[0-9a-f]{64}")
ARCHIVE_PATHS={"input.json","receipt.json","receipt.sha256",
               *("public/"+name for name in PUBLIC_FILES),
               *("code/"+name for name in (*MODEL_FILES,"prediction_accuracy.py","conditional_forecast.py"))}
LIMITS=["Read-only shadow report: no verified future starts, optimizer, or transactions.",
        "Current roster NBA slate appearances are not proof of past fantasy lineup contributions.",
        "Provider scores may include later/live games; certified NBA baseline has its own timestamp.",
        "Forecasts are estimated, uncalibrated, and blocked if evidence is missing or stale."]


def owner_dir(path):
    p=private_path(path);p.mkdir(mode=0o700,parents=True,exist_ok=True)
    if os.name=="posix" and p.stat().st_mode&0o077:
        raise ValueError("private destination must be owner-only")
    return p


def new_output(path, forbidden=()):
    p=private_path(path)
    if p.exists() or any(p==f or p.is_relative_to(f) for f in forbidden):
        raise ValueError("new separate private output required")
    return p


def score_entry(e,now):
    lid=e["league_id"];tid=numeric_id(e["team_id"])
    if lid not in LEAGUES:raise ValueError("unsupported league")
    d,t=provider(e["matchup"],now,now-timedelta(minutes=30))
    m,a,b=get_match(d,lid,tid);status=str(m["status"]).lower()
    if status not in FINAL|NONFINAL:raise ValueError("unknown provider status")
    for side in (a,b):
        if side["teamKey"]!=lid+".t."+str(side["teamId"]):raise ValueError("team key mismatch")
    la,lb=leaders(a,lid),leaders(b,lid)
    if any({"ours":"opponent","opponent":"ours","tie":"tie"}[v]!=lb[k] for k,v in la.items()):
        raise ValueError("provider category leaders conflict")
    snap=adapt(d,lid,tid,t)
    if not snap["validation"]["current_totals_complete"]:raise ValueError("provider totals incomplete")
    vals={k:validate_totals(snap[k]["current_totals"],lid) for k in ("ours","opponent")}
    cats={}
    for k in LEAGUES[lid]:
        lead,av,bv,margin=compare_category(vals["ours"],vals["opponent"],k)
        cats[k]={"ours":av,"opponent":bv,"provider_leader":la[k],"computed_leader":lead,
                 "signed_margin":margin}
    return {"status":"READY","week":m["week"],"provider_status":status,"captured_utc":t.isoformat(),
            "ours_name":a.get("teamName"),"opponent_name":b.get("teamName"),
            "score":count_score(la.values()),"categories":cats},snap,a,b,t


def slate_entry(e,score,snap,a,b,t,rows,source,perf,confirmed,now,target):
    if t<timestamp(source):raise ValueError("provider capture predates certified baseline")
    rules,rt=provider(e["rules"],now,timestamp(source))
    active_slots(rules,e["league_id"],score["week"])
    if abs((rt-t).total_seconds())>600:raise ValueError("rules unaligned")
    limit=sum(x["count"] for x in rules["rosterPositions"])
    combined=[]
    for side,team in (("ours",a),("opponent",b)):
        r,rt=provider(e[side+"_roster"],now,timestamp(source))
        if (abs((rt-t).total_seconds())>600 or r["teamKey"]!=team["teamKey"]
                or r["snapshot"]["type"]!="current" or r.get("playersTruncated") is True):
            raise ValueError("roster identity, freshness or completeness not supported")
        pp=r["players"]
        if not isinstance(pp,list) or not 0<len(pp)<=limit:raise ValueError("invalid roster size")
        ids=[numeric_id(p["playerId"]) for p in pp]
        snap[side]["player_ids"]=ids
        combined.extend(pp)
    # The flag describes only this mechanically checked current provider roster.
    snap["validation"]["rosters_verified"]=True
    q=roster_view(snap,{"league_id":e["league_id"],"players":combined},perf,confirmed,{},target)
    return {"status":"PARTIAL" if q["unresolved_players"] or q["identity_warnings"] else "READY",**q}


def run_daily(release,target,input_path,shadow_dir,out,clock=utcnow,trials=5000):
    release=Path(release).resolve();inp=private_path(input_path);root=private_path(shadow_dir)
    dest=new_output(out,(release,inp,root))
    if inp.is_relative_to(release) or root.is_relative_to(release) or inp.is_relative_to(root):
        raise ValueError("private capture/archive outside certified release required")
    root=owner_dir(root)
    now=timestamp(clock());raw=inp.read_bytes();bundle=json.loads(raw)
    entries=bundle["leagues"]
    if bundle.get("conditional_schema_version")!=1 or not isinstance(entries,list) or not 1<=len(entries)<=2:
        raise ValueError("invalid capture schema")
    ids=[e["league_id"] for e in entries]
    if len(set(ids))!=len(ids) or not set(ids)<=set(LEAGUES):raise ValueError("invalid league selection")
    report={"schema_version":1,"private":True,"run_utc":now.isoformat(),"target_nba_date":target.isoformat(),
            "basis":"scheduled_shadow","limitations":LIMITS,"leagues":[],"source":{"status":"BLOCKED"},
            "forecast_archive":{"status":"BLOCKED"}}
    # Freeze the exact source before producing any slate outputs or archiving.
    with tempfile.TemporaryDirectory(prefix=".scheduled-",dir=root.parent) as temp:
        w=Path(temp);frozen=w/"release";frozen.mkdir();capture=w/"capture.json";capture.write_bytes(raw)
        try:
            for name in PUBLIC_FILES:shutil.copyfile(release/name,frozen/name)
            rows,source,prov=certified_inputs(frozen,target,now)
            perf=json.loads((frozen/"player_performance.json").read_text())
            confirmed,_,counts=prepare(rows,source)
            if (perf["source_status"]!="certified_post_game" or perf["target_nba_date"]!=target.isoformat()
                    or timestamp(perf["as_of_utc"])!=timestamp(source) or perf["source_counts"]!=counts
                    or counts["unknown_participation_excluded"] or counts["rows_after_cutoff_excluded"]):
                raise ValueError("performance metadata/count mismatch")
            report["source"]={"status":"READY","as_of_utc":source,"provenance":prov,"counts":counts}
        except ERRORS:
            report["source"]={"status":"BLOCKED","reason":"certified source missing, stale or invalid"}
        for e in entries:
            lid=e["league_id"];l={"league_id":lid,"name":NAMES[lid],"scoreboard":{"status":"BLOCKED"},
                               "post_game":{"status":"BLOCKED"},"pre_game":{"status":"BLOCKED"},
                               "decision":"HOLD — shadow only"}
            report["leagues"].append(l)
            try:
                score,snap,a,b,t=score_entry(e,now);l["scoreboard"]=score
            except ERRORS:
                l["scoreboard"]["reason"]="invalid or stale league scoreboard"
                continue
            if report["source"]["status"]=="READY":
                try:l["post_game"]=slate_entry(e,score,snap,a,b,t,rows,source,perf,confirmed,now,target)
                except ERRORS:l["post_game"]["reason"]="current roster or certified slate not reconciled"
            else:l["post_game"]["reason"]="no certified public slate"
            if score["provider_status"] in FINAL:
                l["pre_game"]={"status":"SKIPPED_FINAL"};l["decision"]="NO MOVE — matchup final"
        if report["source"]["status"]=="READY" and any(
                l["scoreboard"].get("provider_status") in NONFINAL for l in report["leagues"]):
            try:
                q=archive(frozen,target,capture,root,trials=trials,clock=clock)
                report["forecast_archive"]={"status":q["status"],"archive_id":q.get("archive_id")}
                for l in report["leagues"]:
                    if l["pre_game"]["status"]=="SKIPPED_FINAL":continue
                    r=next((x for x in q["report"]["leagues"] if x["league_id"]==l["league_id"]),None)
                    if r and r["status"]=="SHADOW_READY":l["pre_game"]={"status":"SHADOW_READY",**r}
                    elif r:l["pre_game"]={"status":"BLOCKED","reason":r.get("reason","uncertified forecast")}
            except ERRORS:
                report["forecast_archive"]={"status":"BLOCKED","reason":"forecast evidence or timing gate failed"}
    complete=all(l["scoreboard"]["status"]=="READY" and l["post_game"]["status"]=="READY"
                 and l["pre_game"]["status"] in ("SHADOW_READY","SKIPPED_FINAL") for l in report["leagues"])
    report["status"]="READY_SHADOW" if complete else "PARTIAL" if any(
        l["scoreboard"]["status"]=="READY" for l in report["leagues"]) else "BLOCKED"
    write_private(dest,report)
    return report


def restore(zip_path,shadow_dir):
    """Restore a previously saved exact receipt ZIP. Never execute archived code."""
    root=owner_dir(shadow_dir)
    with zipfile.ZipFile(zip_path) as z, tempfile.TemporaryDirectory(prefix=".restore-",dir=root) as tmp:
        infos=z.infolist()
        if len(infos)!=len(ARCHIVE_PATHS) or sum(i.file_size for i in infos)>100_000_000:
            raise ValueError("unexpected archive size or member count")
        ids={i.filename.split("/")[0] for i in infos}
        if len(ids)!=1 or not HEX.fullmatch(next(iter(ids))):raise ValueError("invalid receipt archive ID")
        key=next(iter(ids));names=[i.filename[len(key)+1:] for i in infos]
        if set(names)!=ARCHIVE_PATHS or len(set(names))!=len(names):raise ValueError("unexpected or duplicate ZIP paths")
        work=Path(tmp)/key;work.mkdir(mode=0o700)
        for i,name in zip(infos,names):
            p=work/name;p.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            p.write_bytes(z.read(i));p.chmod(0o600)
        rec=read_archive(work)
        if set(rec["evidence"])!=ARCHIVE_PATHS-{"receipt.json","receipt.sha256"}:
            raise ValueError("incomplete archive evidence list")
        dest=root/key
        if dest.exists():
            if read_archive(dest)!=rec:raise ValueError("conflicting existing archive")
            return {"status":"ALREADY_RESTORED","archive_id":key}
        os.rename(work,dest)
        return {"status":"RESTORED","archive_id":key}


def export_zip(archive_path,destination):
    p=private_path(archive_path);r=read_archive(p)
    dest=new_output(destination,(p,))
    if dest.suffix.lower()!=".zip":raise ValueError("ZIP output required")
    if set(r["evidence"])!=ARCHIVE_PATHS-{"receipt.json","receipt.sha256"}:raise ValueError("incomplete evidence")
    fd=os.open(dest,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    with os.fdopen(fd,"wb") as f, zipfile.ZipFile(f,"w",compression=zipfile.ZIP_DEFLATED) as z:
        for name in sorted(ARCHIVE_PATHS):z.write(p/name,p.name+"/"+name)
    with zipfile.ZipFile(dest) as z:
        if z.testzip() is not None:raise ValueError("ZIP CRC verification failed")
    return dest


def index_archives(shadow_dir):
    root=owner_dir(shadow_dir);groups={};bad=[]
    for p in sorted(root.iterdir()):
        if not HEX.fullmatch(p.name):continue
        try:
            r=read_archive(p)
            for l in r["report"]["leagues"]:
                if l["status"]!="SHADOW_READY":continue
                i=l["identity"];key=(i["league_id"],i["week"],i["ours_team_id"],i["opponent_team_id"])
                groups.setdefault(key,[]).append((timestamp(r["issued_utc"]),p.name,i,l))
        except ERRORS:bad.append(p.name)
    result=[]
    for key,items in sorted(groups.items()):
        ordered=sorted(items,key=lambda x:(x[0],x[1]))
        result.append({"identity":ordered[0][2],"primary_archive_id":ordered[0][1],
                       "archive_ids":[x[1] for x in ordered],"earliest_issued_utc":ordered[0][0].isoformat()})
    return {"basis":"estimated_conditional","groups":result,"invalid_archives":bad,
            "primary_policy":"earliest available prospective receipt per distinct matchup; repeated daily runs are not independent"}


def evaluate_archives(shadow_dir,final_captures,now):
    idx=index_archives(shadow_dir);root=private_path(shadow_dir);results=[]
    for group in idx["groups"]:
        i=group["identity"];lid=i["league_id"];week=i["week"]
        matches=[]
        for cap in final_captures:
            try:
                d,_=provider(cap,now,now-timedelta(hours=12),age=timedelta(hours=12))
                if d["leagueKey"]==lid and any(m["week"]==week and
                       i["ours_team_id"] in (str(m["home"]["teamId"]),str(m["away"]["teamId"]))
                       for m in d["matchups"]):matches.append(cap)
            except ERRORS:continue
        item={"identity":i,"primary_archive_id":group["primary_archive_id"],"status":"PENDING_FINAL",
              "evaluations":[]}
        if len(matches)==1:
            for aid in group["archive_ids"]:
                try:
                    q=evaluate_final(root/aid,matches[0],now)
                    item["evaluations"].append({"archive_id":aid,"status":"EVALUATED",
                        "primary":aid==group["primary_archive_id"],"result":q})
                except ERRORS:
                    item["evaluations"].append({"archive_id":aid,"status":"PENDING_OR_BLOCKED",
                        "primary":aid==group["primary_archive_id"]})
            if any(x["primary"] and x["status"]=="EVALUATED" for x in item["evaluations"]):
                item["status"]="EVALUATED_SHADOW"
        elif len(matches)>1:item["status"]="BLOCKED_DUPLICATE_FINAL_CAPTURE"
        results.append(item)
    return {"schema_version":1,"private":True,"evaluated_utc":now.isoformat(),**idx,"results":results,
            "independent_matchups_evaluated":sum(x["status"]=="EVALUATED_SHADOW" for x in results),
            "limitations":["Only exact same-week official final provider captures are evaluated. An archive may be missing from the available private state.",
            "Repeated daily predictions are correlated; primary metric uses the earliest available receipt per matchup. No calibration claim."]}


def main():
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest="cmd",required=True)
    a=sub.add_parser("daily")
    a.add_argument("--certified-dir",required=True);a.add_argument("--target-date",type=date.fromisoformat,required=True)
    a.add_argument("--capture",required=True);a.add_argument("--shadow-dir",required=True);a.add_argument("--out",required=True)
    a.add_argument("--trials",type=int,default=5000)
    a=sub.add_parser("restore");a.add_argument("--zip",required=True);a.add_argument("--shadow-dir",required=True)
    a=sub.add_parser("export");a.add_argument("--archive",required=True);a.add_argument("--zip",required=True)
    a=sub.add_parser("pending");a.add_argument("--shadow-dir",required=True);a.add_argument("--out",required=True)
    a=sub.add_parser("evaluate");a.add_argument("--shadow-dir",required=True);a.add_argument("--finals",required=True);a.add_argument("--out",required=True)
    args=p.parse_args()
    try:
        if args.cmd=="daily":
            q=run_daily(args.certified_dir,args.target_date,args.capture,args.shadow_dir,args.out,trials=args.trials)
            print(q["status"]);return 0 if q["status"]=="READY_SHADOW" else 2
        if args.cmd=="restore":print(restore(args.zip,args.shadow_dir)["status"]);return 0
        if args.cmd=="export":export_zip(args.archive,args.zip);print("EXPORTED");return 0
        root=private_path(args.shadow_dir)
        if args.cmd=="pending":
            dest=new_output(args.out,(root,));q=index_archives(root)
        else:
            f=private_path(args.finals);dest=new_output(args.out,(root,f));caps=json.loads(f.read_text())["finals"]
            if not isinstance(caps,list):raise ValueError("finals array required")
            q=evaluate_archives(root,caps,timestamp(utcnow()))
        write_private(dest,q);print("PRIVATE_REPORT_WRITTEN");return 0
    except (*ERRORS,zipfile.BadZipFile):
        print("BLOCKED — invalid private input, evidence or destination");return 2

if __name__=="__main__":raise SystemExit(main())
