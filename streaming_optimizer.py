#!/usr/bin/env python3
"""Private, read-only immediate streaming scenario optimizer.

Rank feasible simultaneous swaps versus a fixed, verified HOLD lineup.
No Yahoo mutations, schedule inference, waiver claims, or calibrated probabilities.
"""
import argparse
import itertools
import json
import math
import random
import sqlite3
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from bridge import load_stats, METRICS
from collect import sha256, timestamp, utcnow
from identity_engine import load_crosswalk, normalize
from identity_review import write_private
from player_performance import prepare
from predictive_matchup import (preflight, certified_inputs, numeric_id, compare_category,
                                count_score, overall, probability_counts, sample_totals,
                                OUTCOMES, LIMITATIONS as PREDICTION_LIMITS, MIN_GAMES)
from matchup_engine import NETMON, PWT

SCHEMA_VERSION=1
DEFAULT_TRIALS=2000
MAX_SCENARIOS=100
REQUIRED_ATTESTATIONS=("market_verified","drop_eligibility_verified","transaction_rules_verified",
                       "calendar_verified","immediate_effective_verified","game_cap_verified",
                       "other_constraints_accounted_for","baseline_aligned")
LIMITATIONS=PREDICTION_LIMITS+[
    "Immediate simultaneous one-for-one swaps only; no waiver, delayed add, trade, sequential cycling, or open-slot-only addition.",
    "All retained HOLD assignments are preserved. New additions are matched to free verified slots chronologically, up to the supplied remaining game cap; not a globally optimal lineup or selective benching solver.",
    "Calendar edges are user-verified eligible counted NBA game opportunities, not automatically verified provider schedule or position eligibility.",
    "No future free-agent availability or drop reversibility is assumed. Protected/locked/undroppable and unverified players are excluded.",
    "Ranking uses paired simulated matchup-win gain first, then expected category-win gain, then fewer moves. A review candidate must clear a heuristic 1 percentage-point or 2.58 Monte Carlo standard-error threshold (whichever is larger), without reducing expected category wins; not a calibrated or multiplicity-adjusted confidence test.",
    "No move is executed. Recheck Yahoo availability, roster rules, eligible starts, injury news and long-term player value before acting."
]


def bound_int(value,lo,hi,label):
    if not isinstance(value,int) or isinstance(value,bool) or not lo<=value<=hi:
        raise ValueError(f"{label} must be an integer from {lo} to {hi}")
    return value


def eligible_market(rows,league,snapshot,checked,opt,source,crosswalk):
    """Resolve candidates independently; bad candidates do not poison baseline."""
    market=opt.get("free_agents")
    drops=opt.get("drop_candidates")
    if not isinstance(market,list) or not isinstance(drops,list):
        raise ValueError("explicit free_agents and drop_candidates lists required")
    ours=set(checked["parts"]["ours"]["ids"])
    all_owned=ours|set(checked["parts"]["opponent"]["ids"])
    owned_athletes={p["espn_athlete_id"] for p in checked["player_audit"] if p["espn_athlete_id"]}
    names={p["player_id"]:p["player"] for p in checked["player_audit"]}
    unresolved_names={normalize(p["player"]) for p in checked["player_audit"] if not p["espn_athlete_id"]}
    excluded=[];droppable=[];drop_seen=set()
    for d in drops:
        pid=numeric_id(d.get("player_id"))
        if pid not in ours or pid in drop_seen:
            raise ValueError("drop candidate must be unique and on our roster")
        drop_seen.add(pid)
        if d.get("can_drop_now") is True and d.get("protected") is False and d.get("locked") is False:
            droppable.append(pid)
        else:
            excluded.append({"type":"drop","player_id":pid,"player":names[pid],
                             "reason":"protected, locked, undroppable or missing drop verification"})
    _,index,_=prepare(rows,source)
    candidates={};candidate_ids=set()
    for p in market:
        pid=numeric_id(p.get("playerId"))
        if pid in candidate_ids or pid in all_owned:
            raise ValueError("duplicate or currently rostered ID in free-agent list")
        candidate_ids.add(pid)
        reason=None
        if (p.get("acquisitionState")!="free_agent" or p.get("available_now") is not True
                or p.get("effective_for_all_remaining_dates") is not True):
            reason="not verified immediate free agent for entire remaining horizon"
        elif p.get("availability_reviewed") is not True or p.get("status"):
            reason="unverified availability or unresolved injury designation"
        else:
            match=index.resolve(league["league_id"],{**p,"playerId":pid},crosswalk)
            if match["status"]!="matched" or match["warning"] or len(match["games"])<MIN_GAMES:
                reason="identity, current team or five-appearance sample not validated"
            elif match["espn_athlete_id"] in owned_athletes or normalize(p.get("name")) in unresolved_names:
                reason="candidate ESPN identity already rostered or overlaps unresolved roster identity"
            elif timestamp(source)-timestamp(match["games"][-1]["game_date_utc"])>timedelta(days=14):
                reason="no observed appearance within 14 days"
            else:
                games=[tuple(r[k] for k in METRICS) for r in match["games"]]
                candidates[pid]={"player":p.get("name"),"athlete":match["espn_athlete_id"],
                                 "identity_method":match["method"],"games":games,"recent":games[-10:]}
        if reason:
            excluded.append({"type":"add","player_id":pid,"player":p.get("name"),"reason":reason})
    dup=Counter(c["athlete"] for c in candidates.values())
    for pid,c in list(candidates.items()):
        if dup[c["athlete"]]>1:
            excluded.append({"type":"add","player_id":pid,"player":c["player"],
                             "reason":"duplicate ESPN athlete across candidate identities"})
            del candidates[pid]
    return sorted(droppable),candidates,candidate_ids,names,excluded


def validate_calendar(opt,checked,all_candidates):
    """Require a complete date/slot calendar and reproduce the HOLD verification."""
    cal=opt.get("calendar")
    if not isinstance(cal,dict):
        raise ValueError("verified lineup calendar is required")
    try:
        tz=ZoneInfo(cal["timezone"])
        end=date.fromisoformat(cal["end_date"])
    except Exception as exc:
        raise ValueError("valid lineup timezone and horizon end date required") from exc
    start=timestamp(checked["captured_at_utc"]).astimezone(tz).date()
    duration=(end-start).days+1
    if not 1<=duration<=30:
        raise ValueError("calendar horizon must include capture date and span 1–30 days")
    days=[(start+timedelta(days=i)).isoformat() for i in range(duration)]
    slots=cal.get("slots_by_date");edges=cal.get("eligible_slots_by_player");hold=cal.get("hold_assignments")
    ours=checked["parts"]["ours"]
    if not isinstance(slots,dict) or set(slots)!=set(days) or not isinstance(hold,dict) or set(hold)!=set(days):
        raise ValueError("slot and HOLD maps must cover every remaining lineup date")
    if not isinstance(edges,dict) or set(edges)!=set(ours["ids"])|all_candidates:
        raise ValueError("calendar must cover every own roster ID and supplied candidate")
    for day in days:
        s=slots[day]
        if (not isinstance(s,list) or len(s)>30 or any(not isinstance(x,str) or not x.strip() for x in s)
                or len(set(s))!=len(s)):
            raise ValueError("date slots must be distinct nonempty identifiers")
    for pid,by_date in edges.items():
        if not isinstance(by_date,dict) or set(by_date)!=set(days):
            raise ValueError("each player needs an explicit eligibility list for every date")
        for day,els in by_date.items():
            if (not isinstance(els,list) or any(not isinstance(x,str) for x in els)
                    or len(set(els))!=len(els) or not set(els).issubset(slots[day])):
                raise ValueError("eligible slots must be distinct slots on the specified date")
    counts=Counter()
    for day in days:
        assign=hold[day]
        if not isinstance(assign,dict) or not set(assign).issubset(slots[day]):
            raise ValueError("HOLD assigns an unknown lineup slot")
        assigned=set()
        for slot,pid in assign.items():
            if not isinstance(pid,str) or pid not in ours["ids"] or pid in assigned or slot not in edges[pid][day]:
                raise ValueError("HOLD player duplicated, not rostered or ineligible on a date")
            assigned.add(pid);counts[pid]+=1
    if any(counts[pid]!=count for pid,count in ours["starts"].items()):
        raise ValueError("HOLD dated assignments do not reconcile to Phase 5.3 ID-keyed remaining starts")
    if "remaining_game_cap" not in cal:
        raise ValueError("explicit remaining_game_cap (null if none) required")
    cap=cal["remaining_game_cap"]
    if cap is not None:
        bound_int(cap,0,900,"remaining_game_cap")
        if sum(counts.values())>cap:
            raise ValueError("verified HOLD exceeds remaining game cap")
    return {"days":days,"slots":slots,"edges":edges,"hold":hold,"cap":cap}


def matching(add_ids,available,edges,day):
    """Deterministic maximum-cardinality slot matching for additions on one day."""
    occupied={}
    def place(pid,seen):
        for slot in sorted(set(edges[pid][day])&available):
            if slot in seen:
                continue
            seen.add(slot)
            if slot not in occupied or place(occupied[slot],seen):
                occupied[slot]=pid
                return True
        return False
    for pid in sorted(add_ids):
        place(pid,set())
    return occupied


def build_plan(drop_ids,add_ids,cal,baseline):
    drop=set(drop_ids)
    assign={day:{slot:pid for slot,pid in cal["hold"][day].items() if pid not in drop}
            for day in cal["days"]}
    counts={pid:n for pid,n in baseline.items() if pid not in drop}
    counts.update({pid:0 for pid in add_ids})
    room=900 if cal["cap"] is None else cal["cap"]-sum(counts.values())
    for day in cal["days"]:
        if room<=0:break
        avail=set(cal["slots"][day])-set(assign[day])
        free=matching(add_ids,avail,cal["edges"],day)
        for slot,pid in sorted(free.items())[:room]:
            assign[day][slot]=pid;counts[pid]+=1;room-=1
    # An addition with no feasible counted game is not a streaming candidate.
    if any(counts[p]==0 for p in add_ids):
        return None
    return {"drop_ids":list(drop_ids),"add_ids":list(add_ids),"moves":len(add_ids),
            "starts_by_id":counts,"lineup_assignments":assign,
            "total_remaining_starts":sum(counts.values()),
            "net_remaining_starts":sum(counts.values())-sum(baseline.values())}


def tally(cats,a,b):
    leaders=[compare_category(a,b,c)[0] for c in cats]
    score=count_score(leaders)
    return leaders,overall(score),score["ours"]


def sample_player(games,recent,count,rng,weight):
    values=[0]*len(METRICS);prefix=[tuple(values)]
    for _ in range(count):
        r=rng.choice(recent if rng.random()<weight else games)
        for i,v in enumerate(r):values[i]+=v
        prefix.append(tuple(values))
    return prefix


def accumulator(cats):
    return {"overall":Counter(),"categories":{c:Counter() for c in cats},"cat_wins":0,
            "gain":0,"gain_sq":0,"improved":0,"worsened":0}


def record(acc,cats,leaders,out,wins,base_out=None):
    acc["overall"][out]+=1;acc["cat_wins"]+=wins
    for c,v in zip(cats,leaders):acc["categories"][c][v]+=1
    if base_out is not None:
        d=int(out=="ours")-int(base_out=="ours")
        acc["gain"]+=d;acc["gain_sq"]+=d*d
        acc["improved"]+=d==1;acc["worsened"]+=d==-1


def summarize(acc,trials):
    return {"matchup_simulation_frequency":probability_counts(acc["overall"],trials),
            "category_simulation_frequency":{c:probability_counts(v,trials) for c,v in acc["categories"].items()},
            "expected_category_wins":acc["cat_wins"]/trials}


def run_paired(checked,candidates,plans,trials,seed,weight):
    cats=NETMON if checked["league_id"]=="478.l.31010" else PWT
    ours,opp=checked["parts"]["ours"],checked["parts"]["opponent"]
    acc=accumulator(cats);plan_acc=[accumulator(cats) for _ in plans]
    # Same sampled historical appearances per player and trial across every
    # alternative. Opponent and retained player contributions never change.
    sources={pid:(s[1],s[2]) for pid,s in ours["samples_by_id"].items()}
    sources.update({pid:(c["games"],c["recent"]) for pid,c in candidates.items()})
    max_counts=dict(ours["starts"])
    for plan in plans:
        for pid,n in plan["starts_by_id"].items():max_counts[pid]=max(max_counts.get(pid,0),n)
    rngs={pid:random.Random(f"{seed}:ours:{pid}") for pid,n in max_counts.items() if n}
    opponent_rng=random.Random(f"{seed}:opponent")
    for _ in range(trials):
        pfx={pid:sample_player(*sources[pid],n,rngs[pid],weight)
             for pid,n in sorted(max_counts.items()) if n}
        a=list(ours["base"]);b=sample_totals(opp,opponent_rng,weight)
        for pid,n in ours["starts"].items():
            if n:
                for i,v in enumerate(pfx[pid][n]):a[i]+=v
        leaders,out,wins=tally(cats,a,b);record(acc,cats,leaders,out,wins)
        for plan,pa in zip(plans,plan_acc):
            alt=a.copy()
            for pid in plan["drop_ids"]:
                n=ours["starts"][pid]
                if n:
                    for i,v in enumerate(pfx[pid][n]):alt[i]-=v
            for pid in plan["add_ids"]:
                for i,v in enumerate(pfx[pid][plan["starts_by_id"][pid]]):alt[i]+=v
            leaders,out2,wins=tally(cats,alt,b);record(pa,cats,leaders,out2,wins,out)
    base=summarize(acc,trials)
    for plan,pa in zip(plans,plan_acc):
        result=summarize(pa,trials)
        delta=pa["gain"]/trials
        var=max(0,(pa["gain_sq"]-pa["gain"]**2/trials)/(trials-1))
        se=math.sqrt(var/trials)
        catdelta=result["expected_category_wins"]-base["expected_category_wins"]
        ranking=not(acc["overall"]["unknown"] or pa["overall"]["unknown"])
        threshold=max(.01,2.58*se)
        plan.update(result)
        plan.update({"paired_matchup_win_frequency_gain":delta,"paired_monte_carlo_se":se,
                     "paired_win_switch_gain":pa["improved"]/trials,"paired_win_switch_loss":pa["worsened"]/trials,
                     "expected_category_wins_gain":catdelta,"heuristic_review_threshold":threshold,
                     "eligible_for_ranking":ranking,"review_candidate":ranking and delta>=threshold and catdelta>=-1e-12,
                     "category_win_frequency_gain":{k:result["category_simulation_frequency"][k]["ours"]-
                                                     base["category_simulation_frequency"][k]["ours"] for k in cats}})
        plan["category_improvements"]={k:v for k,v in plan["category_win_frequency_gain"].items() if v>1e-12}
        plan["category_regressions"]={k:v for k,v in plan["category_win_frequency_gain"].items() if v<-1e-12}
    return base


def optimize(rows,league,snapshot,opt,source_as_of,source_status="exploratory_unverified",crosswalk=None,
             trials=DEFAULT_TRIALS,seed=42,recent_weight=.5,max_moves=1,max_scenarios=MAX_SCENARIOS,now=None):
    report={"schema_version":SCHEMA_VERSION,"private":True,"league_id":league.get("league_id"),
            "source_status":source_status,"ready":False,"recommendation":"HOLD — validation incomplete",
            "blockers":[],"scenarios":[],"limitations":LIMITATIONS}
    try:
        now=timestamp(now or utcnow())
        bound_int(trials,100,10000,"trials");bound_int(max_moves,1,2,"max_moves")
        bound_int(max_scenarios,1,MAX_SCENARIOS,"max_scenarios")
        if not isinstance(seed,int) or isinstance(seed,bool) or isinstance(recent_weight,bool) or not isinstance(recent_weight,(int,float)) or not 0<=recent_weight<=1:
            raise ValueError("integer seed and recent weight in [0,1] required")
        checked=preflight(rows,league,snapshot,source_as_of,source_status,crosswalk,now)
        if checked["blockers"]:
            report["blockers"]=checked["blockers"];return report
        if (not isinstance(opt,dict) or opt.get("optimizer_schema_version")!=SCHEMA_VERSION
                or opt.get("league_id")!=checked["league_id"] or opt.get("week")!=checked["week"]):
            raise ValueError("optimizer schema, league or matchup week mismatch")
        flags=opt.get("validation",{})
        missing=[k for k in REQUIRED_ATTESTATIONS if flags.get(k) is not True]
        if missing:raise ValueError("missing optimizer verification: "+", ".join(missing))
        captured=timestamp(opt.get("captured_at_utc"))
        baseline_time=timestamp(checked["captured_at_utc"])
        if captured<baseline_time or captured-baseline_time>timedelta(hours=1) or captured>timestamp(now or utcnow()):
            raise ValueError("market snapshot must be aligned within one hour after matchup snapshot and not future-dated")
        moves=bound_int(opt.get("moves_remaining"),0,30,"moves_remaining")
        limit=bound_int(opt.get("roster_limit"),1,50,"roster_limit")
        ours=checked["parts"]["ours"]
        if len(ours["ids"])>limit:raise ValueError("current roster exceeds verified roster limit")
        drops,candidates,all_candidates,names,excluded=eligible_market(rows,league,snapshot,checked,opt,source_as_of,crosswalk)
        cal=validate_calendar(opt,checked,all_candidates)
        n=min(max_moves,moves,len(drops),len(candidates))
        if str(snapshot.get("status","")).lower() in ("postevent","final","completed","complete"):n=0
        raw=sum(math.comb(len(drops),i)*math.comb(len(candidates),i) for i in range(1,n+1))
        if raw>max_scenarios:
            raise ValueError(f"{raw} possible combinations exceed screening cap {max_scenarios}; explicitly shortlist candidates or reduce max_moves")
        plans=[];skipped=0
        for i in range(1,n+1):
            for ds in itertools.combinations(drops,i):
                for adds in itertools.combinations(sorted(candidates),i):
                    plan=build_plan(ds,adds,cal,ours["starts"])
                    if plan is None:
                        skipped+=1;continue
                    plan["drop_players"]=[names[p] for p in ds]
                    plan["add_players"]=[candidates[p]["player"] for p in adds]
                    plan["added_player_identity_methods"]={p:candidates[p]["identity_method"] for p in adds}
                    plans.append(plan)
        baseline=run_paired(checked,candidates,plans,trials,seed,recent_weight)
        plans.sort(key=lambda p:(not p["eligible_for_ranking"],-p["paired_matchup_win_frequency_gain"],
                                 -p["expected_category_wins_gain"],p["moves"],p["drop_ids"],p["add_ids"]))
        review=next((p for p in plans if p["review_candidate"]),None)
        report.update({"ready":True,"week":checked["week"],"source_as_of_utc":checked["source_as_of_utc"],
                       "matchup_captured_at_utc":checked["captured_at_utc"],"market_captured_at_utc":captured.isoformat(),
                       "source_counts":checked["source_counts"],"moves_remaining":moves,
                       "roster_limit":limit,"remaining_game_cap":cal["cap"],
                       "model":{"trials":trials,"seed":seed,"season_weight":1-recent_weight,
                                "last10_weight":recent_weight,"paired":True,"calibrated":False,
                                "max_moves_per_plan":max_moves,"screening_cap":max_scenarios},
                       "hold":{"remaining_starts_by_id":ours["starts"],"lineup_assignments":cal["hold"],**baseline},
                       "eligible_drop_count":len(drops),"eligible_add_count":len(candidates),"excluded_candidates":excluded,
                       "potential_combinations":raw,"no_feasible_new_start_combinations":skipped,
                       "evaluated_scenarios":len(plans),"scenarios":plans,
                       "recommendation":("REVIEW_MOVE" if source_status=="certified_post_game" else "REVIEW_SCENARIO_ONLY") if review else "HOLD",
                       "review_plan":{"drop_ids":review["drop_ids"],"add_ids":review["add_ids"],
                                      "drop_players":review["drop_players"],"add_players":review["add_players"]} if review else None})
        return report
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError) as exc:
        report["blockers"]=[{"reason":str(exc)}]
        return report


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    mode=ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--certified-dir",type=Path)
    mode.add_argument("--stats",type=Path)
    ap.add_argument("--target-date",type=date.fromisoformat)
    ap.add_argument("--source-as-of")
    ap.add_argument("--rosters",type=Path,required=True)
    ap.add_argument("--matchup",type=Path,required=True)
    ap.add_argument("--optimizer",type=Path,required=True)
    ap.add_argument("--crosswalk",type=Path)
    ap.add_argument("--out",type=Path,required=True)
    ap.add_argument("--trials",type=int,default=DEFAULT_TRIALS)
    ap.add_argument("--seed",type=int,default=42)
    ap.add_argument("--recent-weight",type=float,default=.5)
    ap.add_argument("--max-moves",type=int,default=1)
    ap.add_argument("--max-scenarios",type=int,default=MAX_SCENARIOS)
    a=ap.parse_args();dest=a.out.resolve()
    if ("private" not in dest.parts or any(p in ("output","collector-cache") for p in dest.parts)
            or (a.certified_dir and dest.is_relative_to(a.certified_dir.resolve()))
            or any(dest==p.resolve() for p in (a.stats,a.rosters,a.matchup,a.optimizer,a.crosswalk) if p is not None)):
        ap.error("choose distinct private report outside public artifact/cache")
    try:
        if a.certified_dir:
            if not a.target_date or a.source_as_of:ap.error("certified mode requires target-date")
            rows,source,provenance=certified_inputs(a.certified_dir,a.target_date);mode_label="certified_post_game"
        else:
            if not a.source_as_of or a.target_date:ap.error("exploratory mode requires source-as-of")
            h=sha256(a.stats);rows=load_stats(a.stats)
            if sha256(a.stats)!=h:raise ValueError("statistics changed during read")
            source=a.source_as_of;provenance={"input_sha256":h};mode_label="exploratory_unverified"
        leagues=json.loads(a.rosters.read_text())["leagues"]
        snap=json.loads(a.matchup.read_text());market=json.loads(a.optimizer.read_text())
        matches=[l for l in leagues if l["league_id"]==snap["league_id"]]
        if len(matches)!=1:raise ValueError("exactly one matching combined roster required")
        report=optimize(rows,matches[0],snap,market,source,mode_label,load_crosswalk(a.crosswalk),
                        a.trials,a.seed,a.recent_weight,a.max_moves,a.max_scenarios)
        report["provenance"]=provenance
    except (OSError,KeyError,ValueError,TypeError,AttributeError,sqlite3.Error) as exc:
        report={"schema_version":SCHEMA_VERSION,"private":True,"ready":False,"recommendation":"HOLD",
                "blockers":[{"reason":str(exc)}],"scenarios":[],"source_status":"input_validation_failed"}
    write_private(dest,report)
    print(json.dumps({"ready":report["ready"],"recommendation":report["recommendation"],
                      "evaluated_scenarios":len(report["scenarios"])}))
    if not report["ready"]:raise SystemExit("Optimizer blocked; inspect private report.")


if __name__=="__main__":main()
