#!/usr/bin/env python3
"""Read-only, automatic conditional lineup estimates from fresh provider captures.

SEPARATE shadow path, never fabricates verified-start attestations or writes the
verified Phase 5.5 ledger. Fresh capture data is supplied by an authorized caller.
"""
import argparse
import json
import os
import shutil
import tempfile
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path
from statistics import mean

from bridge import METRICS, build
from collect import NBA_TZ, timestamp, utcnow
from flaim_matchup_adapter import adapt
from identity_engine import normalize_team, normalize
from identity_review import write_private
from matchup_engine import NETMON, PWT
from player_performance import prepare
from prediction_accuracy import (PUBLIC_FILES, MODEL_FILES, FINAL, NONFINAL, canonical, digest,
                                 private_path, match_identity, verified_final, evaluate_group)
from predictive_matchup import (certified_inputs, validate_totals, compare_category, count_score,
                                numeric_id, simulate_checked, MIN_GAMES, validate_model_settings)

VERSION=1
MODEL="conditional-start-estimate-v1"
LEAGUES={"478.l.31010":NETMON,"478.l.33011":PWT}
STAT={"5":"fg_pct","7":"ftm","8":"ft_pct","10":"3pm","11":"three_pct","12":"pts","13":"oreb",
      "14":"dreb","15":"reb","16":"ast","17":"stl","18":"blk","19":"to"}
RESULT={"win":"ours","loss":"opponent","tie":"tie"}
TEAMS={normalize_team(t) for t in ("ATL","BOS","BKN","CHA","CHI","CLE","DAL","DEN","DET","GSW","HOU",
                  "IND","LAC","LAL","MEM","MIA","MIL","MIN","NOP","NYK","OKC","ORL","PHI","PHX","POR",
                  "SAC","SAS","TOR","UTA","WAS")}
LIMITATIONS=[
 "Conditional shadow forecast; all future counted starts are estimated, never verified Yahoo lineups.",
 "Assumes the current NBA Eastern week ends Sunday; the provider has not independently verified the end date. Extended/shortened weeks require a new horizon.",
 "Current roster membership, position eligibility and status use fresh Flaim data. No injury tag does not establish health; future injuries, trades, lineup changes and transactions are unknown.",
 "Schedule coverage is trusted from the supplied schedule response; the engine cannot independently certify that no event was omitted.",
 "Optional fresh official injury report rows exclude an explicitly affected game date; absent rows do not establish availability.",
 "Conservative selection excludes status-tagged and injury-slot players throughout the horizon. Ranked by observed recent minutes then stable ID, not player-value or strategy optimization.",
 "Primary starts are slot-compatible estimates capped by reported team remaining games (heuristic, not a verified league game cap). Uncapped and reduced-volume scenarios measure sensitivity, not probability bounds.",
 "Whole historical appearances are sampled independently; no calibrated win probabilities, opponent pace or role model.",
 "Prospective local receipts are not trusted timestamps; only actual final provider results for the same matchup can evaluate them. Separate from verified-start accuracy and transaction optimization."
]


def provider(capture,now,min_time,age=timedelta(minutes=30)):
    t=timestamp(capture["captured_at_utc"])
    if not min_time<=t<=now or now-t>age:
        raise ValueError("stale, unaligned or future provider capture")
    p=capture["payload"]
    if p.get("success") is not True or not isinstance(p.get("data"),dict):
        raise ValueError("provider response did not succeed")
    return p["data"],t


def schedule_days(schedule,now,target):
    generated=timestamp(schedule["generated_at"])
    if not generated<=now or now-generated>timedelta(hours=2):
        raise ValueError("schedule stale or future-dated")
    current=now.astimezone(NBA_TZ).date()
    start=target+timedelta(days=1)
    end=current+timedelta(days=6-current.weekday())
    if not start<=current or current-start>timedelta(days=3):
        raise ValueError("target slate not a recent completed baseline")
    if schedule["date_from"]!=start.isoformat() or schedule["date_to"]!=end.isoformat():
        raise ValueError("schedule must span day after certified slate through assumed Sunday ET")
    days={(start+timedelta(days=i)).isoformat():{} for i in range((end-start).days+1)}
    events=set()
    for g in schedule["games"]:
        t=timestamp(g["scheduled"]);d=t.astimezone(NBA_TZ).date().isoformat()
        h,a=normalize_team(g["home"]),normalize_team(g["away"])
        if (not g["id"] or g["id"] in events or d not in days or h==a or h not in TEAMS or a not in TEAMS
                or h in days[d] or a in days[d]):
            raise ValueError("invalid or duplicate NBA schedule event/team/day")
        if g["status"]!="scheduled" or t<=now:
            raise ValueError("schedule contains started/non-scheduled game after certified baseline; refresh baseline")
        events.add(g["id"]);days[d].update({h:t.isoformat(),a:t.isoformat()})
    if not events:raise ValueError("no future scheduled games")
    return days,end,generated


def get_match(data,lid,ours):
    if data.get("leagueKey")!=lid or data.get("currentWeek")!=data.get("matchupWeek"):
        # Provider may omit matchupWeek on a current matchup read; allow only if
        # currentWeek is present and every selected match agrees.
        if data.get("leagueKey")!=lid or data.get("matchupWeek") is not None:
            raise ValueError("provider league/week mismatch")
    matches=[m for m in data["matchups"] if ours in (str(m["home"]["teamId"]),str(m["away"]["teamId"]))]
    if len(matches)!=1:raise ValueError("exactly one matchup required for selected team")
    m=matches[0]
    if m["week"]!=data["currentWeek"]:
        raise ValueError("matchup is not provider current week")
    a=m["home"] if str(m["home"]["teamId"])==ours else m["away"]
    return m,a,m["away"] if a is m["home"] else m["home"]


def leaders(side,lid):
    out={}
    for c in side["categories"]:
        if c.get("isDisplayOnly") is True:continue
        k=STAT.get(str(c["statId"]))
        if k is None or k in out or c.get("result") not in RESULT:raise ValueError("unknown/duplicate provider category outcome")
        out[k]=RESULT[c["result"]]
    if set(out)!=set(LEAGUES[lid]):raise ValueError("provider scoring categories do not match supported league")
    score=count_score(out.values());p=side["categoryScore"]
    if (score["ours"],score["opponent"],score["tie"])!=(p["wins"],p["losses"],p["ties"]):
        raise ValueError("provider category leaders contradict aggregate score")
    return out


def active_slots(rules,lid,week):
    if rules.get("leagueKey")!=lid or rules.get("currentWeek")!=week or rules.get("scoringType") not in ("head","headone"):
        raise ValueError("league settings/format mismatch")
    if rules.get("weeklyDeadline") not in (None,"","intraday","daily"):
        raise ValueError("non-daily lineup deadline is unsupported")
    slots={}
    for p in rules["rosterPositions"]:
        if p.get("positionType")!="P":continue
        pos=p["position"];n=p["count"]
        if pos not in ("PG","SG","G","SF","PF","F","C","Util") or type(n) is not int or not 1<=n<=10:
            raise ValueError("unsupported active roster position")
        for i in range(n):
            k=f"{pos}:{i+1}"
            if k in slots:raise ValueError("duplicate active roster slot")
            slots[k]=pos
    if not 1<=len(slots)<=20:raise ValueError("invalid active slots")
    return slots


def match_slots(candidates,priority):
    """Maximum cardinality; stable ranking prefers larger historical minute samples."""
    occupied={}
    def place(pid,seen):
        for slot in sorted(candidates[pid]):
            if slot in seen:continue
            seen.add(slot)
            if slot not in occupied or place(occupied[slot],seen):
                occupied[slot]=pid;return True
        return False
    for pid in sorted(candidates,key=lambda p:(-priority[p],p)):
        place(pid,set())
    return occupied


def trim(assignments,cap,priority):
    all_pairs=[(d,s,p) for d,slots in assignments.items() for s,p in slots.items()]
    if cap<0:raise ValueError("negative scenario capacity")
    # Drop lowest recent-minute assignments first; deterministic date/slot tie.
    keep=sorted(all_pairs,key=lambda x:(-priority[x[2]],x[0],x[1],x[2]))[:cap]
    return Counter(p for _,_,p in keep)


def reported_unavailability(report,days,now):
    if report is None:return {},{"status":"not_supplied"}
    issued=timestamp(report["reported_at_utc"])
    if not issued<=now or now-issued>timedelta(hours=24):
        raise ValueError("official injury report is stale/future-dated")
    if not report["source_url"].startswith("https://ak-static.cms.nba.com/referee/injury/"):
        raise ValueError("official NBA injury report URL required")
    exclusions={}
    for item in report["entries"]:
        day=item["nba_date"];team=normalize_team(item["team"]);name=normalize(item["player"])
        status=item["status"]
        if day not in days or team not in days[day] or not name or status not in ("Out","Doubtful","Questionable","Probable","Available"):
            raise ValueError("invalid official injury report row")
        key=(day,team,name)
        if key in exclusions:raise ValueError("duplicate official injury row")
        exclusions[key]=status
    return exclusions,{"status":"partial_date_specific_source","reported_at_utc":issued.isoformat(),
                       "source_url":report["source_url"],"explicit_rows":len(exclusions)}


def plan_side(players,provider_side,days,slots,index,joined,source,injuries):
    audit=[];priority={};histories={};eligible={}
    remaining=provider_side.get("gamesRemaining")
    if type(remaining) is not int or not 0<=remaining<=200:
        raise ValueError("provider remaining team game total missing or invalid")
    for p in players:
        pid=numeric_id(p["playerId"]);j=joined[pid]
        team=normalize_team(p.get("team"))
        if team not in TEAMS:raise ValueError("unknown NBA team for roster player")
        scheduled=[d for d,g in days.items() if team in g]
        affected={d:injuries[(d,team,normalize(p["name"]))] for d in scheduled if (d,team,normalize(p["name"])) in injuries}
        playable=[d for d in scheduled if affected.get(d) not in ("Out","Doubtful","Questionable")]
        allowed=p.get("eligiblePositions")
        if not isinstance(allowed,list) or not all(isinstance(x,str) for x in allowed):
            raise ValueError("missing player position eligibility")
        slot_options=[k for k,v in slots.items() if v in allowed]
        tagged=bool(p.get("status")) or str(p.get("selectedPosition","")).upper() in ("IL","IL+","IR")
        reason="provider status/IL; assume unavailable" if tagged else None
        if not tagged and playable:
            if j["match_status"]!="matched" or j["identity_warning"] or j["games"]<MIN_GAMES:
                raise ValueError("unresolved or insufficient eligible player history: "+str(p["name"]))
            rs=index.by_id[j["espn_athlete_id"]]
            if timestamp(source)-timestamp(rs[-1]["game_date_utc"])>timedelta(days=14):
                raise ValueError("eligible player absent from recent historical appearances: "+str(p["name"]))
            histories[pid]=[tuple(r[k] for k in METRICS) for r in rs]
            priority[pid]=mean(r["minutes"] for r in rs[-10:])
            if not slot_options:raise ValueError("scheduled player has no active eligible slot")
            eligible[pid]=(playable,slot_options)
        audit.append({"player_id":pid,"player":p["name"],"team":p["team"],"provider_status":p.get("status"),
                      "current_slot":p.get("selectedPosition"),"scheduled_dates":scheduled,"official_report_dates":affected,
                      "espn_athlete_id":j["espn_athlete_id"],"exclusion":reason})
    assignments={d:match_slots({pid:options for pid,(ds,options) in eligible.items() if d in ds},priority) for d in days}
    max_starts=sum(map(len,assignments.values()))
    primary=min(max_starts,remaining)
    scenarios={"estimated":trim(assignments,primary,priority),
               "uncapped_slots":trim(assignments,max_starts,priority),
               "reduced_volume":trim(assignments,int(primary*.8),priority)}
    for name,counts in scenarios.items():
        for pid in (a["player_id"] for a in audit):counts.setdefault(pid,0)
    for a in audit:a["estimated_starts"]=scenarios["estimated"][a["player_id"]]
    return {"provider_games_remaining":remaining,"slot_maximum":max_starts,"estimated_starts":primary,
            "unreconciled_provider_gap":remaining-max_starts,"draft_assignments":assignments,
            "player_audit":audit,"scenarios":{k:dict(v) for k,v in scenarios.items()}},histories


def analyze_one(entry,rows,source,days,end,now,trials,seed,weight,injuries):
    lid=entry["league_id"];ours=numeric_id(entry["team_id"])
    if lid not in LEAGUES:raise ValueError("unsupported league")
    data,cap=provider(entry["matchup"],now,timestamp(source))
    m,a,b=get_match(data,lid,ours)
    if str(m["status"]).lower() not in NONFINAL:raise ValueError("provider matchup not nonfinal")
    rules,rule_time=provider(entry["rules"],now,timestamp(source))
    slots=active_slots(rules,lid,m["week"])
    snap=adapt(data,lid,ours,cap)
    if not snap["validation"]["current_totals_complete"]:raise ValueError("incomplete provider totals")
    vals={k:validate_totals(snap[k]["current_totals"],lid) for k in ("ours","opponent")}
    observed=leaders(a,lid);opponent=leaders(b,lid)
    for k in LEAGUES[lid]:
        c=compare_category(vals["ours"],vals["opponent"],k)[0]
        if c!=observed[k] or {"ours":"opponent","opponent":"ours","tie":"tie"}[c]!=opponent[k]:
            raise ValueError("provider and computed current category leaders differ")
    roster_lists={}
    for side,t in (("ours",a),("opponent",b)):
        r,rt=provider(entry[side+"_roster"],now,timestamp(source))
        if (abs((rt-cap).total_seconds())>600 or r.get("teamKey")!=t.get("teamKey") or
                r.get("snapshot",{}).get("type")!="current"):
            raise ValueError("roster capture not current, aligned or correct team")
        pp=r["players"]
        if not isinstance(pp,list) or not pp:raise ValueError("empty roster")
        roster_limit=sum(x["count"] for x in rules["rosterPositions"])
        if len(pp)>roster_limit:raise ValueError("provider roster exceeds configured slots")
        roster_lists[side]=[{**p,"playerId":numeric_id(p["playerId"])} for p in pp]
    if abs((rule_time-cap).total_seconds())>600:raise ValueError("league rules capture unaligned")
    combined=roster_lists["ours"]+roster_lists["opponent"]
    if len({p["playerId"] for p in combined})!=len(combined):raise ValueError("duplicate roster identities")
    confirmed,index,counts=prepare(rows,source)
    if counts["unknown_participation_excluded"] or counts["rows_after_cutoff_excluded"]:raise ValueError("uncertified appearances")
    joined,issues=build(confirmed,[{"league_id":lid,"players":combined}])
    by={p["yahoo_player_id"]:p for p in joined[lid]}
    plans={};histories={}
    for side,t in (("ours",a),("opponent",b)):
        plans[side],histories[side]=plan_side(roster_lists[side],t,days,slots,index,by,source,injuries)
    out={"league_id":lid,"week":m["week"],"identity":match_identity(snap)[0],"basis":"estimated_conditional",
         "capture_utc":cap.isoformat(),"assumed_end_nba_date":end.isoformat(),"active_slots":len(slots),
         "current_score":count_score(observed.values()),"plans":plans,"identity_issues":issues,"scenarios":{}}
    if not sum(p["estimated_starts"] for p in plans.values()):raise ValueError("no estimated remaining starts")
    for name in ("estimated","uncapped_slots","reduced_volume","ours_reduced","opponent_reduced"):
        parts={}
        for side in ("ours","opponent"):
            scenario="reduced_volume" if name==side+"_reduced" else "estimated" if name in ("ours_reduced","opponent_reduced") else name
            starts=plans[side]["scenarios"][scenario];samples=[]
            for pid,n in sorted(starts.items()):
                if not n:continue
                h=histories[side][pid];samples.append((n,h,h[-10:]))
            parts[side]={"base":vals[side],"starts":starts,"samples":samples}
        checked={"league_id":lid,"week":m["week"],"source_status":"certified_nba_estimated_starts",
                 "captured_at_utc":cap.isoformat(),"source_as_of_utc":source,"blockers":[],"parts":parts,
                 "starts_verified":False,"forecast_basis":"estimated_conditional"}
        out["scenarios"][name]=simulate_checked(checked,trials,seed,weight,LIMITATIONS)
    out["status"]="SHADOW_READY"
    return out


def analyze(release,target,bundle,now,trials=5000,seed=42,weight=.5):
    validate_model_settings(trials,seed,weight)
    if bundle.get("conditional_schema_version")!=VERSION:raise ValueError("unsupported conditional input schema")
    rows,source,prov=certified_inputs(release,target,now=now)
    days,end,generated=schedule_days(bundle["schedule"],now,target)
    injuries,injury_provenance=reported_unavailability(bundle.get("injury_report"),days,now)
    if timestamp(source)>timestamp(bundle["schedule"]["generated_at"])+timedelta(hours=2):
        raise ValueError("schedule precedes certified source by too long")
    entries=bundle["leagues"]
    if not isinstance(entries,list) or not 1<=len(entries)<=2 or len({e["league_id"] for e in entries})!=len(entries):
        raise ValueError("one or two distinct leagues required")
    reports=[]
    for e in entries:
        try:reports.append(analyze_one(e,rows,source,days,end,now,trials,seed,weight,injuries))
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError) as exc:
            reports.append({"league_id":e.get("league_id"),"status":"BLOCKED","reason":str(exc)})
    return {"schema_version":VERSION,"private":True,"model":MODEL,"basis":"estimated_conditional",
            "starts_verified":False,"authoritative_matchup_end_verified":False,"target_nba_date":target.isoformat(),
            "schedule_generated_utc":generated.isoformat(),"assumed_end_nba_date":end.isoformat(),
            "earliest_future_tipoff_utc":min(t for g in days.values() for t in g.values()),
            "source":prov,"source_as_of_utc":source,"injury_report":injury_provenance,"settings":{"trials":trials,"seed":seed,"weight":weight},
            "leagues":reports,"limitations":LIMITATIONS}


def archive(release,target,input_file,archive_dir,trials=5000,seed=42,weight=.5,clock=utcnow):
    release=Path(release).resolve();input_file=private_path(input_file);root=private_path(archive_dir)
    if root.is_relative_to(release) or input_file.is_relative_to(release) or input_file.is_relative_to(root):
        raise ValueError("separate private input and archive paths outside release required")
    root.mkdir(parents=True,exist_ok=True,mode=0o700)
    if os.name=="posix" and root.stat().st_mode&0o077:raise ValueError("archive directory must be owner-only")
    with tempfile.TemporaryDirectory(dir=root,prefix=".new-") as tmp:
        work=Path(tmp);pub=work/"public";pub.mkdir();code=work/"code";code.mkdir()
        raw=input_file.read_bytes();(work/"input.json").write_bytes(raw)
        for name in PUBLIC_FILES:shutil.copyfile(release/name,pub/name)
        for name in (*MODEL_FILES,"prediction_accuracy.py","conditional_forecast.py"):
            shutil.copyfile(Path(__file__).parent/name,code/name)
        start=timestamp(clock())
        report=analyze(pub,target,json.loads(raw),start,trials,seed,weight)
        if not any(x["status"]=="SHADOW_READY" for x in report["leagues"]):
            return {"status":"BLOCKED","report":report}
        issued=timestamp(clock())
        if (issued<start or issued>=timestamp(report["earliest_future_tipoff_utc"]) or
                issued-timestamp(report["source_as_of_utc"])>timedelta(hours=12) or
                issued-start>timedelta(minutes=5)):
            raise ValueError("inputs expired or first future game started before archival")
        refs={str(p.relative_to(work)):digest(p.read_bytes()) for p in sorted(work.rglob("*")) if p.is_file()}
        key=digest(canonical({"evidence":refs,"target":target.isoformat(),"settings":report["settings"],"model":MODEL}))
        dest=root/key
        if dest.exists():
            old=read_archive(dest)
            return {"status":"ALREADY_ARCHIVED","archive_id":key,"report":old["report"]}
        record={"archive_id":key,"basis":"estimated_conditional","issued_utc":issued.isoformat(),
                "evidence":refs,"report":report}
        (work/"receipt.json").write_bytes(canonical(record))
        (work/"receipt.sha256").write_text(digest(canonical(record)))
        os.rename(work,dest)
        return {"status":"ARCHIVED_SHADOW","archive_id":key,"report":report}


def read_archive(path):
    p=private_path(path);raw=(p/"receipt.json").read_bytes()
    if digest(raw)!=(p/"receipt.sha256").read_text():raise ValueError("receipt hash mismatch")
    rec=json.loads(raw)
    if rec["archive_id"]!=p.name or rec["basis"]!="estimated_conditional":raise ValueError("archive identity mismatch")
    report=rec["report"]
    expected=digest(canonical({"evidence":rec["evidence"],"target":report["target_nba_date"],"settings":report["settings"],"model":MODEL}))
    if expected!=p.name or report.get("starts_verified") is not False:raise ValueError("archive record provenance mismatch")
    for name,h in rec["evidence"].items():
        ref=(p/name).resolve()
        if not ref.is_relative_to(p) or digest(ref.read_bytes())!=h:raise ValueError("archive evidence hash mismatch")
    return rec


def evaluate_final(path,final_capture,now):
    """Evaluate the primary estimate only, against official provider final status.
    No verified-end claim; no writes to the Phase 5.5 verified ledger."""
    rec=read_archive(path);issued=timestamp(rec["issued_utc"])
    data,observed=provider(final_capture,now,issued,age=timedelta(hours=12))
    lid=data["leagueKey"]
    report=next(r for r in rec["report"]["leagues"] if r["league_id"]==lid and r["status"]=="SHADOW_READY")
    identity=report["identity"];ours=identity["ours_team_id"]
    # Final data may be requested after current week rolled over.
    matches=[m for m in data["matchups"] if m["week"]==identity["week"] and ours in
             (str(m["home"]["teamId"]),str(m["away"]["teamId"]))]
    if len(matches)!=1 or str(matches[0]["status"]).lower() not in FINAL:raise ValueError("same official final matchup required")
    snap=adapt(data,lid,ours,observed)
    a=matches[0]["home"] if str(matches[0]["home"]["teamId"])==ours else matches[0]["away"]
    b=matches[0]["away"] if a is matches[0]["home"] else matches[0]["home"]
    la,lb=leaders(a,lid),leaders(b,lid)
    if any({"ours":"opponent","opponent":"ours","tie":"tie"}[v]!=lb[k] for k,v in la.items()):
        raise ValueError("provider final category leaders conflict")
    snap["outcome_schema_version"]=1;snap["category_leaders"]=la
    snap["validation"]["final_results_verified"]=True # mechanically checked provider final status/complete category results
    actual=verified_final(snap,identity)
    if observed<=issued or observed<timestamp(rec["report"]["earliest_future_tipoff_utc"]):
        raise ValueError("final capture predates prospective horizon")
    return {"basis":"estimated_conditional","archive_id":rec["archive_id"],"league_id":lid,"observed_utc":observed.isoformat(),
            "final_provider_capture":final_capture,"actual":actual,
            "metrics":evaluate_group([({"forecast":report["scenarios"]["estimated"]},{"actual":actual})])}


def main():
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest="command",required=True)
    a=sub.add_parser("forecast");a.add_argument("--certified-dir",required=True);a.add_argument("--target-date",type=date.fromisoformat,required=True)
    a.add_argument("--input",required=True);a.add_argument("--archive-dir",required=True);a.add_argument("--trials",type=int,default=5000)
    a.add_argument("--seed",type=int,default=42);a.add_argument("--recent-weight",type=float,default=.5)
    a=sub.add_parser("evaluate");a.add_argument("--archive",required=True);a.add_argument("--final",required=True);a.add_argument("--out",required=True)
    args=p.parse_args()
    try:
        if args.command=="forecast":
            q=archive(args.certified_dir,args.target_date,args.input,args.archive_dir,args.trials,args.seed,args.recent_weight)
            print(q["status"]);print("Archive: "+q.get("archive_id","none"))
            for l in q["report"]["leagues"]:print(l["league_id"],l["status"],l.get("reason",""))
            return 0 if q["status"]!="BLOCKED" and all(l["status"]=="SHADOW_READY" for l in q["report"]["leagues"]) else 2
        p=private_path(args.out);final=private_path(args.final);arch=private_path(args.archive)
        if p==final or p.is_relative_to(arch):raise ValueError("separate private evaluation output required")
        if p.exists():raise ValueError("evaluation output already exists")
        q=evaluate_final(arch,json.loads(final.read_text()),timestamp(utcnow()));write_private(p,q)
        print("SHADOW_EVALUATED");return 0
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError,OSError,StopIteration) as exc:
        print("BLOCKED — invalid input or archive");return 2


if __name__=="__main__":raise SystemExit(main())
