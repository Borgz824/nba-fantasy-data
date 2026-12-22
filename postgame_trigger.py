#!/usr/bin/env python3
"""Fail-closed primary post-game condition gate, independent of wall-clock hour."""
import argparse
import json
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

from collect import NBA_TZ, timestamp, utcnow
from conditional_forecast import TEAMS
from identity_engine import normalize_team
from predictive_matchup import certified_inputs
from prediction_accuracy import canonical, private_path
from scheduled_analysis import ERRORS, new_output
from identity_review import write_private

FINAL = {"final", "closed", "complete", "completed"}
EXCLUDED = {"canceled", "cancelled", "postponed"}
WAIT = {"created", "scheduled", "inprogress", "in_progress", "live", "halftime", "delayed", "suspended", "time-tbd"}

def result(status, target=None, **extra):
    return {"status":status,"target_nba_date":target.isoformat() if target else None,**extra}

def slate_status(schedule, delivered, now):
    """Select newest begun Eastern slate; never fall back past an in-progress slate."""
    now=timestamp(now);today=now.astimezone(NBA_TZ).date()
    generated=timestamp(schedule["generated_at"]);lo=date.fromisoformat(schedule["date_from"]);hi=date.fromisoformat(schedule["date_to"])
    if not (now-timedelta(hours=1)<=generated<=now and lo==today-timedelta(days=3) and today<=hi<=today+timedelta(days=1)):
        raise ValueError("schedule range or freshness invalid; request ET today minus 3 days through today")
    done={date.fromisoformat(x) for x in delivered}
    games=defaultdict(list);ids=set();teams_by_day=defaultdict(set)
    for g in schedule["games"]:
        t=timestamp(g["scheduled"]);d=t.astimezone(NBA_TZ).date()
        h,a=normalize_team(g["home"]),normalize_team(g["away"]);status=g["status"].lower()
        if (not isinstance(g["id"],str) or not g["id"] or g["id"] in ids or not lo<=d<=hi
                or h==a or h not in TEAMS or a not in TEAMS or h in teams_by_day[d] or a in teams_by_day[d]):
            raise ValueError("invalid/duplicate game or schedule coverage")
        if status not in FINAL|EXCLUDED|WAIT:
            raise ValueError("unknown schedule status")
        ids.add(g["id"]);teams_by_day[d].update((h,a));games[d].append((t,h,a,status))
    candidates=[d for d,rows in games.items() if d<=today and any(t<=now for t,_,_,_ in rows)]
    if not candidates:return result("WAIT_NO_STARTED_SLATE")
    target=max(candidates)
    if target in done:return result("ALREADY_REPORTED",target)
    rows=games[target]
    finals=[(h,a) for t,h,a,s in rows if s in FINAL and t<=now]
    excluded=[(h,a) for _,h,a,s in rows if s in EXCLUDED]
    pending=len(rows)-len(finals)-len(excluded)
    if pending or not finals:
        return result("WAIT_SLATE",target,expected_games=len(rows),final_games=len(finals),excluded_games=len(excluded),pending_games=pending)
    return result("SLATE_COMPLETE",target,expected_games=len(rows),final_games=len(finals),excluded_games=len(excluded),
                  pending_games=0,final_team_pairs=sorted([sorted(x) for x in finals]))

def authorize(schedule, delivered, release, now):
    """Match current independent schedule to a certified same-slate release and final team pairs."""
    now=timestamp(now);q=slate_status(schedule,delivered,now)
    if q["status"]!="SLATE_COMPLETE":return q
    target=date.fromisoformat(q["target_nba_date"])
    try:
        rows,source,prov=certified_inputs(Path(release),target,now)
        c=json.loads((Path(release)/"coverage.json").read_text())["target_slate"]
        if tuple(c[k] for k in ("scheduled_games","validated_final_games","excluded_games","pending_games")) != tuple(q[k] for k in ("expected_games","final_games","excluded_games","pending_games")):
            raise ValueError("independent slate counts disagree")
        by_game=defaultdict(set)
        for row in rows:
            if timestamp(row["game_date_utc"]).astimezone(NBA_TZ).date()==target:
                by_game[str(row["game_id"])].add(normalize_team(row["team"]))
        pairs=sorted(sorted(t) for t in by_game.values())
        if pairs!=q["final_team_pairs"]:raise ValueError("independent slate teams disagree")
    except ERRORS:
        return {**q,"status":"WAIT_CERTIFIED_ARTIFACT","reason":"missing, invalid, stale or mismatched certified release"}
    return {"schema_version":1,"private":True,"basis":"conditional_postgame_gate",
            **q,"status":"READY","observed_utc":now.isoformat(),"source_as_of_utc":source,
            "source":prov,"schedule":schedule,"delivered_dates":sorted(delivered)}

def bind(report, authorization):
    """Attach gate evidence without changing any forecasting or scoring result."""
    if (authorization.get("status")!="READY" or report.get("basis")!="scheduled_shadow"
            or report.get("private") is not True or report.get("target_nba_date")!=authorization["target_nba_date"]
            or report["source"]["status"]!="READY" or report["source"]["provenance"]!=authorization["source"]
            or timestamp(report["source"]["as_of_utc"])!=timestamp(authorization["source_as_of_utc"])
            or not timestamp(authorization["observed_utc"])<=timestamp(report["run_utc"])<=timestamp(authorization["observed_utc"])+timedelta(minutes=30)):
        raise ValueError("report does not match authorized completed slate and source")
    if "postgame_trigger" in report:raise ValueError("already bound")
    return {**report,"postgame_trigger":authorization}

def verify_bound(report, archive_public):
    """Revalidate exact gate evidence at the observation clock against archived public bytes."""
    a=report["postgame_trigger"]
    r={k:v for k,v in report.items() if k!="postgame_trigger"}
    recomputed=authorize(a["schedule"],a["delivered_dates"],archive_public,timestamp(a["observed_utc"]))
    if canonical(recomputed)!=canonical(a) or canonical(bind(r,a))!=canonical(report):
        raise ValueError("invalid archived post-game trigger")

def main():
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest="command",required=True)
    for cmd in ("inspect","authorize"):
        a=sub.add_parser(cmd);a.add_argument("--schedule",required=True);a.add_argument("--delivered",required=True);a.add_argument("--out",required=True)
        if cmd=="authorize":a.add_argument("--certified-dir",required=True)
    a=sub.add_parser("bind");a.add_argument("--report",required=True);a.add_argument("--authorization",required=True);a.add_argument("--out",required=True)
    v=p.parse_args()
    try:
        read=lambda x:json.loads(private_path(x).read_text())
        if v.command=="bind":
            q=bind(read(v.report),read(v.authorization));forbidden=(private_path(v.report),private_path(v.authorization))
        else:
            schedule=read(v.schedule);seen=read(v.delivered)["delivered_dates"];now=timestamp(utcnow())
            if not isinstance(seen,list) or len(set(seen))!=len(seen):raise ValueError("invalid delivered date inventory")
            q=slate_status(schedule,seen,now) if v.command=="inspect" else authorize(schedule,seen,v.certified_dir,now)
            forbidden=(private_path(v.schedule),private_path(v.delivered))
            if v.command=="authorize":forbidden+= (Path(v.certified_dir).resolve(),)
        write_private(new_output(v.out,forbidden),q)
        print(q["status"]);return 0 if q["status"] in ("READY","READY_SHADOW","SLATE_COMPLETE") else 2
    except ERRORS:
        print("BLOCKED — invalid or missing post-game evidence");return 2
if __name__=="__main__":raise SystemExit(main())
