#!/usr/bin/env python3
"""One-swap conditional streaming comparisons from private certified shadow receipts."""
import argparse
import json
from collections import Counter
from datetime import timedelta,date
from pathlib import Path
from statistics import mean

from bridge import METRICS,build
from collect import timestamp,utcnow
from conditional_forecast import (LEAGUES,TEAMS,read_archive,provider,get_match,active_slots,
    schedule_days,reported_unavailability,plan_side,analyze_one)
from flaim_matchup_adapter import adapt
from identity_engine import normalize_team,normalize
from identity_review import write_private
from player_performance import prepare
from prediction_accuracy import private_path,digest
from predictive_matchup import certified_inputs,numeric_id,validate_totals,MIN_GAMES,validate_model_settings
from scheduled_analysis import ERRORS,new_output
from streaming_optimizer import build_plan,run_paired

LIMITS=[
 "Shadow one-for-one comparisons only; every future counted start and swap effective date is assumed, not verified.",
 "The observed provider market distinguishes free agents from waivers; it does not guarantee a legal immediate add or drop. No remaining-add count is required for the hypothetical comparison; execution is not authorized.",
 "Market position tokens are used as literal slot matches only; no inferred G/F/Util eligibility. Future roster membership, lineup locks and health are unknown.",
 "Protect tagged/injury-slot/keeper/undroppable/noneditable players, high-minute profiles, and top 40% league-category per-game impact in season or last10 cohorts. Protection is a heuristic, not a long-term value or keeper valuation.",
 "The provider remaining-games count is a heuristic cap, not a verified league game cap. Retained HOLD assignments are fixed.",
 "Only a bounded ranked market sample and shortlist are compared; paired Monte Carlo uncertainty is simulation noise, not model or market uncertainty. No calibrated probability or validated recommendation."
]


def exact_positions(p):
    x=p.get("eligiblePositions")
    if x is None:
        raw=p.get("position")
        if not isinstance(raw,str):return set()
        x=[k.strip() for k in raw.split(",")]
    if not isinstance(x,list) or any(not isinstance(k,str) for k in x):return set()
    return set(x)&{"PG","SG","G","SF","PF","F","C","Util"}


def sample_history(index,lid,p,source):
    q=index.resolve(lid,p)
    if q["status"]!="matched" or q["warning"] or len(q["games"])<MIN_GAMES:return None
    rows=q["games"]
    if timestamp(source)-timestamp(rows[-1]["game_date_utc"])>timedelta(days=14):return None
    g=[tuple(r[k] for k in METRICS) for r in rows]
    return {"athlete":q["espn_athlete_id"],"games":g,"recent":g[-10:],
            "recent_minutes":mean(r["minutes"] for r in rows[-10:]),"season_minutes":mean(r["minutes"] for r in rows)}


def value_protection(performance,lid):
    """Protect top 40% of each certified category-z-score cohort, ties included."""
    cats=LEAGUES[lid];protected_ids=set();covered=set()
    windows={}
    for w in ("season","last10"):
        vals={}
        for aid,profile in performance["players"].items():
            imp=profile["category_impact"][w]
            z=imp["z_score"]
            if imp["cohort_eligible"] and all(isinstance(z.get(k),(int,float)) and not isinstance(z[k],bool) for k in cats):
                vals[aid]=sum(z[k] for k in cats)
        if not vals:raise ValueError("certified category impact cohort unavailable")
        cutoff=sorted(vals.values(),reverse=True)[max(0,(len(vals)*4+9)//10-1)]
        protected_ids.update(aid for aid,v in vals.items() if v>=cutoff)
        windows[w]=set(vals)
    covered=windows["season"]&windows["last10"]
    return protected_ids,covered


def protected(p,h,protected_ids,covered):
    if p.get("isUndroppable") is not False or p.get("isEditable") is not True:return "drop flags not favorable"
    if p.get("isKeeper",{}).get("status") is not False:return "keeper status not explicitly false"
    if p.get("status") or str(p.get("selectedPosition","")).upper() in ("IL","IL+","IR"):return "status or injury slot"
    if h is None:return "insufficient resolved history"
    if h["recent_minutes"]>=25 or h["season_minutes"]>=28:return "protected workload"
    if h["athlete"] not in covered:return "uncertain category impact"
    if h["athlete"] in protected_ids:return "protected top-40-percent category impact"
    return None


def compare_league(entry,market,original,rows,source,days,end,now,trials,seed,weight,injuries,max_candidates,performance):
    lid=entry["league_id"];our_id=numeric_id(entry["team_id"])
    d,cap=provider(entry["matchup"],now,timestamp(source));m,a,b=get_match(d,lid,our_id)
    market_data,market_time=provider(market,now,timestamp(source))
    if market_data.get("leagueKey")!=lid or abs((market_time-cap).total_seconds())>600:
        raise ValueError("market league or snapshot alignment mismatch")
    pp=market_data.get("freeAgents")
    if not isinstance(pp,list) or len(pp)>100 or not pp:raise ValueError("expected bounded market list")
    # Reuse Phase 6.2 gates, then verify exact deterministic HOLD plans match the archived receipt.
    fresh=analyze_one(entry,rows,source,days,end,now,100,seed,weight,injuries)
    if fresh["plans"]!=original["plans"] or fresh["identity"]!=original["identity"]:
        raise ValueError("HOLD plan differs from archived conditional baseline")
    rules,_=provider(entry["rules"],now,timestamp(source));slots=active_slots(rules,lid,m["week"])
    roster={}
    for side in ("ours","opponent"):
        r,_=provider(entry[side+"_roster"],now,timestamp(source));roster[side]=r["players"]
    all_people=roster["ours"]+roster["opponent"]
    owned={numeric_id(p["playerId"]) for p in all_people}
    owned_names={normalize(p["name"]) for p in all_people}
    confirmed,index,_=prepare(rows,source)
    joined,_=build(confirmed,[{"league_id":lid,"players":all_people}])
    by={p["yahoo_player_id"]:p for p in joined[lid]}
    owned_athletes={p["espn_athlete_id"] for p in joined[lid] if p["espn_athlete_id"]}
    plans={};histories={}
    for side,t in (("ours",a),("opponent",b)):
        plans[side],histories[side]=plan_side(roster[side],t,days,slots,index,by,source,injuries)
    if plans!=original["plans"]:raise ValueError("reconstructed HOLD mismatch")
    snap=adapt(d,lid,our_id,cap)
    parts={}
    for side in ("ours","opponent"):
        starts=plans[side]["scenarios"]["estimated"];hs=histories[side]
        samples={pid:(n,hs[pid],hs[pid][-10:]) for pid,n in starts.items() if n}
        parts[side]={"starts":starts,"base":validate_totals(snap[side]["current_totals"],lid),
                     "samples":list(samples.values()),"samples_by_id":samples}
    # Recover the exact date/slot subset used by the primary phase 6.2 volume trim.
    priority={};drops=[];drop_exclusions=[]
    protected_ids,covered=value_protection(performance,lid)
    for p in roster["ours"]:
        pid=numeric_id(p["playerId"]);h=sample_history(index,lid,p,source)
        if h:priority[pid]=h["recent_minutes"]
        why=protected(p,h,protected_ids,covered)
        if why:drop_exclusions.append({"player":p["name"],"reason":why})
        else:drops.append((h["recent_minutes"],pid,p["name"]))
    drops=sorted(drops)[:3]
    draft=plans["ours"]["draft_assignments"]
    pairs=sorted(((day,slot,pid) for day,ss in draft.items() for slot,pid in ss.items()),
                 key=lambda x:(-priority[x[2]],x[0],x[1],x[2]))
    hold={day:{} for day in days}
    for day,slot,pid in pairs[:plans["ours"]["estimated_starts"]]:hold[day][slot]=pid
    counts=Counter(pid for s in hold.values() for pid in s.values())
    if any(counts[pid]!=n for pid,n in parts["ours"]["starts"].items()):raise ValueError("primary HOLD assignments not reconciled")
    market_counts=Counter();candidates={};seen=set()
    for p in pp:
        pid=numeric_id(p.get("playerId") or p.get("id"))
        if pid in seen:raise ValueError("duplicate market player identity")
        seen.add(pid)
        if p.get("id") is not None and numeric_id(p["id"])!=pid:raise ValueError("market ID mismatch")
        if pid in owned or normalize(p.get("name")) in owned_names:
            market_counts["rostered_conflict_excluded"]+=1;continue
        if p.get("acquisitionState")!="free_agent":
            market_counts["waiver_or_unknown_excluded"]+=1;continue
        if p.get("status") or p.get("injuryStatus"):
            market_counts["tagged_excluded"]+=1;continue
        team=normalize_team(p.get("team"));pos=exact_positions(p)
        available=[s for s,v in slots.items() if v in pos]
        if team not in TEAMS or not available:
            market_counts["team_or_exact_position_excluded"]+=1;continue
        edges={day:available if team in teams and injuries.get((day,team,normalize(p["name"]))) not in ("Out","Doubtful","Questionable") else [] for day,teams in days.items()}
        games=sum(bool(v) for v in edges.values())
        if not games:market_counts["no_scheduled_opportunity"]+=1;continue
        h=sample_history(index,lid,{**p,"playerId":pid},source)
        if not h or h["athlete"] in owned_athletes:
            market_counts["identity_or_sample_excluded"]+=1;continue
        candidates[pid]={**h,"player":p["name"],"team":team,"edges":edges,"schedule_games":games,
                         "market_state":"provider_reported_free_agent","eligibility_basis":"explicit provider position tokens only",
                         "availability_verified":False}
    duplicates=Counter(c["athlete"] for c in candidates.values())
    market_counts["duplicate_athlete_excluded"]=sum(duplicates[c["athlete"]]>1 for c in candidates.values())
    candidates={pid:c for pid,c in candidates.items() if duplicates[c["athlete"]]==1}
    # Deliberate bounded shortlist, not full league market optimization.
    order=sorted(candidates,key=lambda pid:(-candidates[pid]["schedule_games"],-candidates[pid]["recent_minutes"],pid))
    selected={pid:candidates[pid] for pid in order[:max_candidates]}
    cal={"days":list(days),"slots":{day:list(slots) for day in days},"hold":hold,
         "edges":{pid:c["edges"] for pid,c in selected.items()},"cap":plans["ours"]["provider_games_remaining"]}
    comparisons=[]
    for mins,pid,name in drops:
        for add,c in selected.items():
            plan=build_plan([pid],[add],cal,parts["ours"]["starts"])
            if plan is None:continue
            plan.update({"drop_player":name,"add_player":c["player"],"add_team":c["team"],
                         "drop_recent_minutes":mins,"add_recent_minutes":c["recent_minutes"],
                         "add_season_minutes":c["season_minutes"],"add_scheduled_games":c["schedule_games"],
                         "verified_move":False})
            comparisons.append(plan)
    base=run_paired({"league_id":lid,"parts":parts},selected,comparisons,trials,seed,weight)
    comparisons.sort(key=lambda p:(-p["paired_matchup_win_frequency_gain"],-p["expected_category_wins_gain"],p["drop_player"],p["add_player"]))
    for p in comparisons:p["shadow_review_candidate"]=p.pop("review_candidate")
    return {"league_id":lid,"week":m["week"],"status":"SHADOW_COMPARED" if comparisons else "SHADOW_HOLD",
            "decision":"HOLD — no verified transaction","market_capture_utc":market_time.isoformat(),"market_rows":len(pp),
            "eligible_market_candidates":len(candidates),"simulated_market_candidates":len(selected),
            "market_exclusions":dict(market_counts),"drop_shortlist":[{"player":n,"recent_minutes":v} for v,_,n in drops],
            "protected_or_excluded_drops":drop_exclusions,"scenarios_compared":len(comparisons),
            "hold":base,"top_comparisons":comparisons[:5],"all_comparisons":comparisons,
            "limits":LIMITS,"trials":trials,"seed":seed,"recent_weight":weight}


def run_streaming(archive_path,market_path,now,trials=2000,max_candidates=20):
    if type(max_candidates) is not int or not 1<=max_candidates<=30:raise ValueError("candidate shortlist 1–30 required")
    p=private_path(archive_path);rec=read_archive(p);raw=private_path(market_path).read_bytes()
    data=json.loads(raw)
    if data.get("market_schema_version")!=1 or not isinstance(data["markets"],list):
        raise ValueError("market capture schema required")
    markets=data["markets"];ids=[v["league_id"] for v in markets]
    if len(ids)!=len(set(ids)) or not set(ids)<=set(LEAGUES):raise ValueError("invalid market league selection")
    for f in ("conditional_forecast.py","predictive_matchup.py"):
        if digest((Path(__file__).parent/f).read_bytes())!=rec["evidence"]["code/"+f]:
            raise ValueError("local conditional model differs from archived model")
    target=date.fromisoformat(rec["report"]["target_nba_date"]);now=timestamp(now)
    rows,source,_=certified_inputs(p/"public",target,now)
    performance=json.loads((p/"public"/"player_performance.json").read_text())
    b=json.loads((p/"input.json").read_text());days,end,_=schedule_days(b["schedule"],now,target)
    injuries,_=reported_unavailability(b.get("injury_report"),days,now)
    settings=rec["report"]["settings"];seed=settings["seed"];weight=settings["weight"]
    validate_model_settings(trials,seed,weight)
    if trials>10000:raise ValueError("streaming trial limit is 10000")
    out={"schema_version":1,"private":True,"basis":"conditional_streaming_shadow",
         "verified_move":False,"baseline_archive_id":rec["archive_id"],"run_utc":now.isoformat(),
         "market_sha256":digest(raw),"market_capture":data,"model_hashes":{name:digest((Path(__file__).parent/name).read_bytes()) for name in ("shadow_streaming.py","streaming_optimizer.py","conditional_forecast.py","predictive_matchup.py")},
         "leagues":[],"limits":LIMITS}
    for l in rec["report"]["leagues"]:
        lid=l["league_id"]
        if l["status"]!="SHADOW_READY":continue
        try:
            e=next(e for e in b["leagues"] if e["league_id"]==lid)
            market=next(e for e in markets if e["league_id"]==lid)
            q=compare_league(e,market,l,rows,source,days,end,now,trials,seed,weight,injuries,max_candidates,performance)
        except ERRORS as exc:
            q={"league_id":lid,"status":"BLOCKED","decision":"HOLD","reason":str(exc)}
        out["leagues"].append(q)
    out["status"]="SHADOW_READY" if out["leagues"] and all(l["status"]!="BLOCKED" for l in out["leagues"]) else "PARTIAL" if any(l["status"]!="BLOCKED" for l in out["leagues"]) else "BLOCKED"
    return out


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--archive",required=True);p.add_argument("--market",required=True);p.add_argument("--out",required=True)
    p.add_argument("--trials",type=int,default=2000);p.add_argument("--max-candidates",type=int,default=20)
    a=p.parse_args()
    try:
        dest=new_output(a.out,(private_path(a.archive),private_path(a.market)))
        q=run_streaming(a.archive,a.market,timestamp(utcnow()),a.trials,a.max_candidates)
        write_private(dest,q);print(q["status"]);return 0 if q["status"]=="SHADOW_READY" else 2
    except ERRORS:
        print("BLOCKED — invalid or stale private evidence");return 2

if __name__=="__main__":raise SystemExit(main())
