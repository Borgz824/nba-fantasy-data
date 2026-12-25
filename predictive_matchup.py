#!/usr/bin/env python3
"""Private, conditional fantasy matchup simulator; never execute Yahoo moves.

Historical whole-game bootstrap, not a calibrated win-probability model.
"""
import argparse
import json
import math
import random
import sqlite3
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from statistics import mean

from bridge import build, load_stats, METRICS
from collect import integer, sha256, timestamp, utcnow
from flaim_matchup_adapter import CATS
from identity_engine import load_crosswalk
from identity_review import write_private
from matchup_engine import NETMON, PWT, RATIOS, LOWER
from player_performance import prepare
from quality_gate import verify_ready

SCHEMA_VERSION = 1
MIN_GAMES = 5
DEFAULT_TRIALS = 5000
MAX_SNAPSHOT_AGE = timedelta(hours=12)
METRIC_INDEX = {k:i for i,k in enumerate(METRICS)}
REQUIRED_ATTESTATIONS = ("current_totals_complete", "rosters_verified", "future_starts_verified",
                         "availability_reviewed", "scoring_rules_verified", "no_live_games",
                         "baseline_aligned")
OUTCOMES = ("ours", "opponent", "tie", "unknown")
LIMITATIONS = [
    "Conditional on the supplied remaining eligible counted starts actually occurring; no future injuries, lineup changes, or missed games are simulated.",
    "Current totals, team roster membership, schedule/counts, league rules and non-live aligned baseline are user-attested; no automatic Flaim/Yahoo verification.",
    "Samples whole historical appearances independently across players and games; teammate/opponent, pace, matchup, minutes/role and schedule dependencies are not modeled.",
    "Default equal season and last-10 mixture is a transparent heuristic, not fitted or calibrated. Limited samples and role changes can distort simulations.",
    "Intervals and outcome frequencies describe the simulated distribution, not calibrated confidence intervals or guaranteed win probabilities.",
    "Exact makes/attempts ratios are compared; provider rounding/tie rules can differ. No attempts means unknown, not zero percent.",
    "Corrected season snapshots are not point-in-time backtesting data. No transaction execution, waiver, or lineup changes."
]


def validate_totals(raw, league_id):
    if not isinstance(raw,dict):
        raise ValueError("current totals must be an object")
    required=CATS[league_id]
    if any(k not in raw for k in required):
        raise ValueError("missing required current category or shooting components")
    # Some components (e.g. 3PA in NetMon) are not required/scored.
    n={k:integer(raw[k]) for k in METRICS if k in raw}
    if (n["fgm"]>n["fga"] or n["ftm"]>n["fta"] or n["3pm"]>n["fgm"]
            or ("3pa" in n and (n["3pm"]>n["3pa"] or n["3pa"]>n["fga"]))
            or 2*n["fgm"]+n["3pm"]+n["ftm"]!=n["pts"]
            or (all(k in n for k in ("oreb","dreb","reb")) and n["oreb"]+n["dreb"]!=n["reb"])):
        raise ValueError("current shooting/point/rebound arithmetic is inconsistent")
    # Unscored/missing components remain absent in external outputs; internal
    # zero slots are unused by any scored category for this league.
    return tuple(n.get(k,0) for k in METRICS)


def count_starts(value):
    if not isinstance(value,int) or isinstance(value,bool) or not 0<=value<=30:
        raise ValueError("remaining starts must be an explicit integer from 0 to 30")
    return value


def numeric_id(value):
    if isinstance(value,bool) or not isinstance(value,(str,int)) or not str(value).isdigit():
        raise ValueError("invalid Yahoo player or team ID")
    return str(value)


def probability_counts(counts,trials):
    return {k:counts.get(k,0)/trials for k in OUTCOMES}


def quantile(values,q):
    if not values:
        return None
    s=sorted(values)
    pos=(len(s)-1)*q
    lo=int(pos);hi=min(lo+1,len(s)-1)
    return s[lo]+(s[hi]-s[lo])*(pos-lo)


def distribution(values):
    valid=[v for v in values if v is not None]
    return {"mean":mean(valid) if valid else None, "p10":quantile(valid,.1),
            "median":quantile(valid,.5), "p90":quantile(valid,.9),
            "defined_trials":len(valid)}


def category_value(t,cat):
    if cat in RATIOS:
        m,a=map(METRIC_INDEX.__getitem__,RATIOS[cat])
        return t[m]/t[a] if t[a] else None
    return t[METRIC_INDEX[cat]]


def compare_category(a,b,cat):
    av,bv=category_value(a,cat),category_value(b,cat)
    if av is None or bv is None:
        return "unknown",av,bv,None
    if cat in RATIOS:
        m,att=map(METRIC_INDEX.__getitem__,RATIOS[cat])
        diff=a[m]*b[att]-b[m]*a[att] # exact comparison without float tie error
    else:
        diff=av-bv
    if cat in LOWER:diff=-diff
    lead="ours" if diff>0 else "opponent" if diff<0 else "tie"
    return lead,av,bv,(-1 if cat in LOWER else 1)*(av-bv)


def count_score(leaders):
    c=Counter(leaders)
    return {k:c[k] for k in OUTCOMES}


def overall(score):
    if score["unknown"]:
        return "unknown"
    return "ours" if score["ours"]>score["opponent"] else "opponent" if score["ours"]<score["opponent"] else "tie"


def preflight(rows,league,snapshot,source_as_of,source_status,crosswalk=None,now=None):
    """Validate the entire private snapshot before simulating; never drop a starter."""
    if source_status not in ("certified_post_game","exploratory_unverified"):
        raise ValueError("unsupported source status")
    if not isinstance(snapshot,dict) or snapshot.get("projection_schema_version")!=SCHEMA_VERSION:
        raise ValueError("Phase 5.3 projection schema version 1 required")
    lid=snapshot.get("league_id")
    if lid not in CATS or league.get("league_id")!=lid:
        raise ValueError("unsupported or mismatched league")
    week=integer(snapshot.get("week"))
    if week<1:
        raise ValueError("positive matchup week required")
    if not isinstance(snapshot.get("validation"),dict):
        raise ValueError("validation attestations missing")
    flags=snapshot["validation"]
    missing=[k for k in REQUIRED_ATTESTATIONS if flags.get(k) is not True]
    if missing:
        raise ValueError("missing explicit verification: "+", ".join(missing))
    if any(flags.get(k) for k in ("ours_missing","opponent_missing","ours_errors","opponent_errors")):
        raise ValueError("Flaim adapter reports missing or conflicting current totals")
    captured=timestamp(snapshot.get("captured_at_utc"))
    source=timestamp(source_as_of)
    if captured<source or captured-source>MAX_SNAPSHOT_AGE:
        raise ValueError("statistics capture must precede aligned matchup capture by at most 12 hours")
    current=timestamp(now or utcnow())
    if captured>current or (source_status=="certified_post_game" and current-captured>MAX_SNAPSHOT_AGE):
        raise ValueError("matchup snapshot is future-dated or stale")
    confirmed,index,source_counts=prepare(rows,source)
    if source_counts["rows_after_cutoff_excluded"]:
        raise ValueError("source contains rows beyond its declared capture time")
    if not confirmed:
        raise ValueError("no confirmed NBA historical appearances")
    if source_status=="certified_post_game" and source_counts["unknown_participation_excluded"]:
        raise ValueError("certified player logs contain unverified participation")
    latest=max(timestamp(x["game_date_utc"]) for x in confirmed)
    if source-latest>timedelta(days=3):
        raise ValueError("latest observed game more than three days before source capture")
    parts={}
    seen=set()
    for side in ("ours","opponent"):
        data=snapshot[side]
        team=numeric_id(data.get("team_id"))
        if not isinstance(data.get("player_ids"),list) or not data["player_ids"]:
            raise ValueError(f"{side}: complete nonempty roster ID list required")
        ids=[numeric_id(p) for p in data["player_ids"]]
        if len(set(ids))!=len(ids) or seen.intersection(ids):
            raise ValueError("duplicate/overlapping player IDs across sides")
        seen.update(ids)
        counts=data.get("remaining_starts_by_id")
        if not isinstance(counts,dict) or set(counts)!=set(ids):
            raise ValueError(f"{side}: one ID-keyed verified remaining-start count per roster player required")
        starts={pid:count_starts(counts[pid]) for pid in ids}
        parts[side]={"team_id":team,"ids":ids,"starts":starts,"base":validate_totals(data.get("current_totals"),lid),
                     "samples":[],"samples_by_id":{}}
    if parts["ours"]["team_id"]==parts["opponent"]["team_id"]:
        raise ValueError("same team on both sides")
    if str(snapshot.get("status","")).lower() in ("postevent","final","completed","complete") and any(
            n for part in parts.values() for n in part["starts"].values()):
        raise ValueError("completed matchup cannot have remaining starts")
    people=league.get("players")
    if not isinstance(people,list):
        raise ValueError("combined roster for both teams required")
    by_pid={}
    for p in people:
        pid=numeric_id(p.get("playerId"))
        if pid in by_pid:
            raise ValueError("duplicate player in roster snapshot")
        by_pid[pid]={**p,"playerId":pid}
    if set(by_pid)!=seen:
        raise ValueError("roster snapshot and both complete team lists do not reconcile")
    normalized={**league,"players":list(by_pid.values())}
    joined,issues=build(confirmed,[normalized],crosswalk)
    by_join={p["yahoo_player_id"]:p for p in joined[lid]}
    audit=[];blockers=[]
    for side,part in parts.items():
        for pid in sorted(part["ids"]): # deterministic across input ordering
            starts=part["starts"][pid]
            person=by_pid[pid]
            j=by_join[pid]
            record={"side":side,"player_id":pid,"player":j["player"],"starts":starts,
                    "match_status":j["match_status"],"espn_athlete_id":j["espn_athlete_id"],"identity_method":j["identity_method"],
                    "identity_warning":j["identity_warning"],"games":j["games"],
                    "injury_status_snapshot":person.get("status")}
            if starts:
                if j["match_status"]!="matched" or j["games"]<MIN_GAMES:
                    blockers.append({**record,"reason":"identity or five-appearance sample not validated"})
                elif j["identity_warning"] or person.get("status"):
                    blockers.append({**record,"reason":"team or injury designation requires re-verification before positive starts"})
                else:
                    histories=index.by_id[j["espn_athlete_id"]]
                    if source-timestamp(histories[-1]["game_date_utc"])>timedelta(days=14):
                        blockers.append({**record,"reason":"no observed appearance within 14 days; no automatic projection"})
                    else:
                        games=[tuple(r[k] for k in METRICS) for r in histories]
                        part["samples"].append((starts,games,games[-10:]))
                        part["samples_by_id"][pid]=(starts,games,games[-10:])
                        record["recent_sample_games"]=len(games[-10:])
                        record["latest_observed_game_utc"]=histories[-1]["game_date_utc"]
            audit.append(record)
    return {"league_id":lid,"week":week,"source_status":source_status,
            "captured_at_utc":captured.isoformat(),"source_as_of_utc":source.isoformat(),
            "source_counts":source_counts,"latest_observed_game_utc":latest.isoformat(),
            "parts":parts,"player_audit":audit,"blockers":blockers,
            "identity_issues":issues}


def sample_totals(part,rng,recent_weight):
    result=list(part["base"])
    for starts,season,recent in part["samples"]:
        for _ in range(starts):
            game=rng.choice(recent if rng.random()<recent_weight else season)
            for i,v in enumerate(game):
                result[i]+=v
    return result


def comeback_target(cat,own_base,opponent_median):
    # Illustrative strict win against median opponent counting total, not
    # lineup feasibility or a recommended transaction.
    if cat in RATIOS or opponent_median is None:
        return None
    base=category_value(own_base,cat)
    if cat in LOWER:
        limit=math.ceil(opponent_median-base)-1
        return {"max_additional_for_strict_win":limit if limit>=0 else None,
                "already_above_or_equal_median_target":limit<0}
    return {"min_additional_for_strict_win":max(0,math.floor(opponent_median-base)+1)}


def validate_model_settings(trials,seed,recent_weight):
    if not isinstance(trials,int) or isinstance(trials,bool) or not 100<=trials<=50000:
        raise ValueError("trials must be an integer from 100 to 50000")
    if not isinstance(seed,int) or isinstance(seed,bool):
        raise ValueError("integer seed required")
    if isinstance(recent_weight,bool) or not isinstance(recent_weight,(float,int)) or not 0<=recent_weight<=1:
        raise ValueError("recent weight must lie in [0,1]")


def simulate(rows,league,snapshot,source_as_of,source_status="exploratory_unverified",crosswalk=None,
             trials=DEFAULT_TRIALS,seed=42,recent_weight=.5,now=None):
    validate_model_settings(trials,seed,recent_weight)
    try:
        checked=preflight(rows,league,snapshot,source_as_of,source_status,crosswalk,now)
    except (ValueError,TypeError,KeyError,AttributeError) as exc:
        return {"schema_version":SCHEMA_VERSION,"private":True,"ready":False,
                "league_id":league.get("league_id"),"source_status":source_status,
                "blockers":[{"reason":str(exc)}],"categories":[],"limitations":LIMITATIONS}
    return simulate_checked(checked,trials,seed,recent_weight)


def simulate_checked(checked,trials,seed,recent_weight,limitations=LIMITATIONS):
    """Internal shared statistical kernel; callers own input validation and labeling."""
    validate_model_settings(trials,seed,recent_weight)
    parts=checked["parts"]
    report={"schema_version":SCHEMA_VERSION,"private":True,**{k:v for k,v in checked.items() if k!="parts"},
            "ready":not checked["blockers"],"limitations":limitations,"categories":[]}
    if not report["ready"]:
        return report
    cats=NETMON if report["league_id"]=="478.l.31010" else PWT
    a,b=parts["ours"],parts["opponent"]
    report["remaining_starts"]={k:sum(v["starts"].values()) for k,v in parts.items()}
    current={cat:compare_category(a["base"],b["base"],cat) for cat in cats}
    report["current_score"]=count_score(x[0] for x in current.values())
    rng=random.Random(seed)
    obs={cat:{"ours":[],"opponent":[],"margin":[],"outcomes":Counter()} for cat in cats}
    match_outcomes=Counter()
    scorelines=Counter()
    for _ in range(trials):
        av=sample_totals(a,rng,recent_weight)
        bv=sample_totals(b,rng,recent_weight)
        leaders=[]
        for cat in cats:
            lead,ours,opp,margin=compare_category(av,bv,cat)
            leaders.append(lead)
            o=obs[cat]
            o["ours"].append(ours);o["opponent"].append(opp);o["margin"].append(margin)
            o["outcomes"][lead]+=1
        sc=count_score(leaders)
        match_outcomes[overall(sc)]+=1
        scorelines[tuple(sc[k] for k in OUTCOMES)]+=1
    for cat in cats:
        cur,cv,ov,cm=current[cat]
        o=obs[cat]
        freqs=probability_counts(o["outcomes"],trials)
        od=distribution(o["opponent"])
        report["categories"].append({"category":cat,"current":{"leader":cur,"ours":cv,"opponent":ov,
             "signed_margin":cm},"simulated_ours":distribution(o["ours"]),"simulated_opponent":od,
             "simulated_signed_margin":distribution(o["margin"]),"simulation_frequency":freqs,
             "comeback_frequency":freqs["ours"] if cur=="opponent" else None,
             "counting_target_at_opponent_median":comeback_target(cat,a["base"],od["median"])})
    report["comeback_categories"]=sorted(
        [r["category"] for r in report["categories"] if r["current"]["leader"]=="opponent"],
        key=lambda c:(-next(r["comeback_frequency"] for r in report["categories"] if r["category"]==c),c))
    report["matchup_simulation_frequency"]=probability_counts(match_outcomes,trials)
    report["matchup_comeback_frequency"]=(report["matchup_simulation_frequency"]["ours"]
                                           if overall(report["current_score"])=="opponent" else None)
    report["scoreline_distribution"]=[{**dict(zip(OUTCOMES,k)),"frequency":v/trials}
        for k,v in sorted(scorelines.items(),key=lambda item:(-item[1],item[0]))]
    report["model"]={"method":"independent whole-appearance empirical bootstrap",
                     "season_weight":1-recent_weight,"last10_weight":recent_weight,
                     "trials":trials,"seed":seed,"min_appearances":MIN_GAMES,
                     "calibrated":False,"percentiles":"p10/p50/p90, conditional on defined values"}
    return report


def certified_inputs(directory,target,now=None):
    directory=Path(directory)
    m=verify_ready(directory,target,now=now)
    manifest_hash=sha256(directory/"coverage.json")
    db=directory/"nba_store.sqlite3"
    db_hash=sha256(db)
    store=json.loads((directory/"store_validation.json").read_text())
    perf=json.loads((directory/"performance_validation.json").read_text())
    if (store.get("status") not in ("IMPORTED","ALREADY_IMPORTED") or store.get("import_id")!=manifest_hash
            or store.get("target_nba_date")!=target.isoformat() or store.get("database_sha256")!=db_hash
            or store.get("public_nba_data_only") is not True
            or perf.get("status")!="READY" or perf.get("schema_version")!=1
            or perf.get("target_nba_date")!=target.isoformat()
            or perf.get("source_manifest_sha256")!=manifest_hash or perf.get("source_database_sha256")!=db_hash
            or perf.get("confirmed_rows")!=m["player_game_rows"]
            or perf.get("performance_sha256")!=sha256(directory/"player_performance.json")):
        raise ValueError("Phase 5.2 certified artifact hashes/date/counts do not reconcile")
    rows=load_stats(db)
    if len(rows)!=m["player_game_rows"] or sha256(db)!=db_hash:
        raise ValueError("database appearance counts or hash changed")
    return rows,m["generated_utc"],{"manifest_sha256":manifest_hash,"database_sha256":db_hash,
                                    "performance_sha256":perf["performance_sha256"]}


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    mode=ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--certified-dir",type=Path)
    mode.add_argument("--stats",type=Path)
    ap.add_argument("--target-date",type=date.fromisoformat)
    ap.add_argument("--source-as-of",help="Attested capture UTC for exploratory mode")
    ap.add_argument("--rosters",type=Path,required=True)
    ap.add_argument("--matchups",type=Path,required=True)
    ap.add_argument("--crosswalk",type=Path)
    ap.add_argument("--out",type=Path,required=True)
    ap.add_argument("--trials",type=int,default=DEFAULT_TRIALS)
    ap.add_argument("--seed",type=int,default=42)
    ap.add_argument("--recent-weight",type=float,default=.5)
    a=ap.parse_args()
    dest=a.out.resolve()
    if ("private" not in dest.parts or any(p in ("output","collector-cache") for p in dest.parts)
            or (a.certified_dir and dest.is_relative_to(a.certified_dir.resolve()))
            or any(dest==p.resolve() for p in (a.stats,a.rosters,a.matchups,a.crosswalk) if p is not None)):
        ap.error("output must be a new private report outside public artifact/cache and input files")
    try:
        if a.certified_dir:
            if not a.target_date or a.source_as_of:
                ap.error("certified mode needs target-date and uses manifest capture time")
            rows,source,provenance=certified_inputs(a.certified_dir,a.target_date)
            mode_label="certified_post_game"
        else:
            if not a.source_as_of or a.target_date:
                ap.error("exploratory mode needs explicit source-as-of; no target-date")
            input_hash=sha256(a.stats)
            rows=load_stats(a.stats);source=a.source_as_of;mode_label="exploratory_unverified"
            if sha256(a.stats)!=input_hash:
                raise ValueError("exploratory input changed during read")
            provenance={"input_sha256":input_hash}
        roster_l=json.loads(a.rosters.read_text())["leagues"]
        by_league={l["league_id"]:l for l in roster_l}
        if len(by_league)!=len(roster_l):
            raise ValueError("duplicate roster league")
        raw=json.loads(a.matchups.read_text())
        snaps=raw["leagues"] if "leagues" in raw else [raw]
        if not snaps or len({s["league_id"] for s in snaps})!=len(snaps):
            raise ValueError("empty or duplicate matchup leagues")
        cross=load_crosswalk(a.crosswalk)
        results=[]
        for s in snaps:
            lid=s["league_id"]
            results.append(simulate(rows,by_league.get(lid,{"league_id":lid}),s,source,mode_label,
                                    cross,a.trials,a.seed,a.recent_weight))
        result={"schema_version":SCHEMA_VERSION,"private":True,"source_status":mode_label,
                "provenance":provenance,"leagues":results,"ready":all(r["ready"] for r in results)}
    except (OSError,KeyError,TypeError,ValueError,AttributeError,sqlite3.Error) as exc:
        result={"schema_version":SCHEMA_VERSION,"private":True,"ready":False,
                "source_status":"input_validation_failed","leagues":[],
                "blockers":[{"reason":str(exc)}],"limitations":LIMITATIONS}
    write_private(dest,result)
    print(json.dumps({"ready":result["ready"],"leagues":len(result["leagues"]),
                      "blocked_leagues":sum(not r["ready"] for r in result["leagues"])}))
    if not result["ready"]:
        raise SystemExit("Prediction blocked; review the private report.")


if __name__=="__main__":
    main()
