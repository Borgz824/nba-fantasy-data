#!/usr/bin/env python3
"""Exploratory next-appearance walk-forward on corrected public NBA game logs.

Only prior NBA calendar dates are allowed into each player's training history.
No claim of historical provider availability, roster starts, or fantasy accuracy.
"""
import argparse
import math
from collections import defaultdict
from pathlib import Path
from statistics import mean
from zoneinfo import ZoneInfo

from bridge import load_stats, METRICS
from collect import timestamp, sha256
from identity_review import write_private
from matchup_engine import NETMON,PWT,RATIOS
from player_performance import prepare
from prediction_accuracy import private_path

COUNT_CATS=tuple(dict.fromkeys(c for c in (*NETMON,*PWT) if c not in RATIOS))
ET=ZoneInfo("America/New_York")
MIN_GAMES=5
MODELS=("season","last10","blend_50_50")


def day_of(row):
    return timestamp(row["game_date_utc"]).astimezone(ET).date()


def rates(rows):
    return {k:mean(r[k] for r in rows) for k in (*METRICS,"minutes")}


def predicted(a,b,model):
    p=a if model=="season" else b if model=="last10" else {k:(a[k]+b[k])/2 for k in a}
    return {**{k:p[k] for k in (*COUNT_CATS,"minutes")},
            **{cat:p[m]/p[att] if p[att] else None for cat,(m,att) in RATIOS.items()}}


def actual(row):
    return {**{k:row[k] for k in (*COUNT_CATS,"minutes")},
            **{cat:row[m]/row[a] if row[a] else None for cat,(m,a) in RATIOS.items()}}


def error_summary(errors):
    if not errors:return {"n":0,"mae":None,"rmse":None,"bias":None}
    return {"n":len(errors),"mae":mean(abs(e) for e in errors),
            "rmse":math.sqrt(mean(e*e for e in errors)),"bias":mean(errors)}


def run(rows,as_of,min_games=MIN_GAMES):
    if not isinstance(min_games,int) or isinstance(min_games,bool) or not 2<=min_games<=20:
        raise ValueError("min_games must be integer from 2 to 20")
    confirmed,_,counts=prepare(rows,as_of)
    if not confirmed:raise ValueError("no confirmed appearances")
    by_day=defaultdict(list)
    for r in confirmed:by_day[day_of(r)].append(r)
    history=defaultdict(list)
    errors={m:defaultdict(list) for m in MODELS}
    paired={m:defaultdict(list) for m in MODELS}
    eligible=0;limited=0
    days=[];denominator_unknown=defaultdict(int)
    for day,slate in sorted(by_day.items()):
        tested=0
        # Predict every appearance before adding ANY result on the same NBA date.
        for row in sorted(slate,key=lambda r:(timestamp(r["game_date_utc"]),r["athlete_id"],r["game_id"])):
            hist=history[row["athlete_id"]]
            if len(hist)<min_games:
                limited+=1;continue
            eligible+=1;tested+=1
            a=rates(hist);b=rates(hist[-10:]);observed=actual(row)
            for cat,value in observed.items():
                if value is None:denominator_unknown[cat]+=1
            pred={m:predicted(a,b,m) for m in MODELS}
            for model in MODELS:
                for cat,p in pred[model].items():
                    if p is not None and observed[cat] is not None:errors[model][cat].append(p-observed[cat])
            for cat,value in observed.items():
                if value is not None and all(pred[m][cat] is not None for m in MODELS):
                    for model in MODELS:paired[model][cat].append(pred[model][cat]-value)
        days.append({"nba_date":day.isoformat(),"confirmed_appearances":len(slate),"evaluated_appearances":tested})
        for row in sorted(slate,key=lambda r:(timestamp(r["game_date_utc"]),r["athlete_id"],r["game_id"])):
            history[row["athlete_id"]].append(row)
    categories=(*COUNT_CATS,"minutes",*RATIOS)
    return {"schema_version":1,"source_status":"exploratory_corrected_history_not_point_in_time","as_of_utc":timestamp(as_of).isoformat(),
            "source_counts":counts,"min_prior_appearances":min_games,"evaluated_appearances":eligible,
            "early_sample_excluded":limited,"nba_days":len(days),"first_nba_date":days[0]["nba_date"],"last_nba_date":days[-1]["nba_date"],
            "actual_undefined_ratio_counts":dict(denominator_unknown),
            "daily_coverage":days,"models":{model:{k:error_summary(errors[model][k]) for k in categories} for model in MODELS},
            "paired_models":{model:{k:error_summary(paired[model][k]) for k in categories} for model in MODELS},
            "limitations":[
                "Strict prior-NBA-date training; no same-day results or later appearance rows used for a prediction.",
                "Corrected archive is not a snapshot of what was known at the prediction time. Unobserved corrections and release timing prevent point-in-time backtesting claims.",
                "Predicts only confirmed appearances, conditional on playing. No DNP/availability, opponent, schedule, Yahoo lineup or matchup forecast validation.",
                "Mean predictions from season, last ten, and a fixed equal mixture of expected counting totals (ratios use predicted makes/attempts). No model fitting or automatic winner selection.",
                "Metrics are per metric in native units; ratios are fractions. Missing attempts are not 0%; models may have different defined sample counts. No combined MAE across units.",
                "The same dataset compares fixed heuristics for exploration, not independent holdout evidence. Do not tune on this and then report the same scores as out-of-sample performance."
            ]}


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--stats",type=Path,required=True);ap.add_argument("--source-as-of",required=True)
    ap.add_argument("--out",type=Path,required=True);ap.add_argument("--min-games",type=int,default=MIN_GAMES)
    a=ap.parse_args();dest=private_path(a.out)
    if dest==a.stats.resolve():ap.error("report must not overwrite statistics")
    h=sha256(a.stats);rows=load_stats(a.stats)
    if sha256(a.stats)!=h:raise SystemExit("statistics changed during read")
    report=run(rows,a.source_as_of,a.min_games)
    report["source_sha256"]=h
    write_private(dest,report)
    print("Exploratory appearances evaluated:",report["evaluated_appearances"])


if __name__=="__main__":main()
