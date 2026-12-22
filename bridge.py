#!/usr/bin/env python3
"""Read-only bridge: join ESPN game logs to Flaim Yahoo roster JSON snapshots.
Usage: python bridge.py --stats output/player_game_logs.csv --rosters rosters.json --out analysis
Roster JSON schema: {"leagues":[{"league_id":"478.l.31010","team_id":"12","players":[{"name":"...","team":"...","playerId":"...","selectedPosition":"..."}]}]}
Never assumes ESPN athlete_id == Yahoo playerId. Ambiguous/unmatched players are excluded and reported.
"""
import argparse, csv, json, math
from datetime import datetime, timezone
from pathlib import Path

METRICS=("fgm","fga","ftm","fta","3pm","3pa","oreb","dreb","reb","ast","stl","blk","to","pts")
from identity_engine import IdentityIndex, normalize, load_crosswalk

def load_stats(path):
    if Path(path).suffix.lower() in (".sqlite3",".sqlite",".db"):
        from player_store import load_game_logs
        rows=load_game_logs(path)
        if not rows:raise ValueError("NBA database has no game logs")
        return rows
    with open(path,newline="",encoding="utf-8") as f: rows=list(csv.DictReader(f))
    required={"athlete_id","player","team","game_id","game_date_utc",*METRICS}
    if not rows or not required.issubset(rows[0]): raise ValueError("ESPN CSV missing required columns")
    return rows

def build(stats, leagues, crosswalk=None):
    index=IdentityIndex(stats)
    results={}; problems=[]
    for league in leagues:
        lid=league["league_id"]
        if lid not in ("478.l.31010","478.l.33011"): raise ValueError("Unexpected league "+lid)
        joined=[]
        for p in league["players"]:
            match=index.resolve(lid,p,crosswalk)
            status=match["status"]
            games=match["games"]
            sums={}
            if status=="matched":
                try:
                    # Missing/unusable numbers must not silently become zero.
                    for k in METRICS:
                        values=[float(r[k]) for r in games]
                        if any(not math.isfinite(v) or v<0 for v in values):
                            raise ValueError("invalid statistic")
                        sums[k]=sum(values)
                except (KeyError,ValueError,TypeError):
                    status="data_invalid";sums={};games=[]
            if status!="matched":
                problems.append({"league_id":lid,"name":p.get("name"),"team":p.get("team"),
                                 "reason":status,"yahoo_player_id":p.get("playerId"),
                                 "warning":match["warning"],"candidates":match["candidates"]})
            n=len(games) if status=="matched" else 0
            out={"league_id":lid,"yahoo_player_id":p.get("playerId"),"player":p.get("name"),
                 "team":p.get("team"),"slot":p.get("selectedPosition"),"match_status":status,
                 "espn_athlete_id":match["espn_athlete_id"] if status=="matched" else "",
                 "identity_method":match["method"] if status=="matched" else "",
                 "identity_warning":match["warning"] or "",
                 "games":n,"historical_teams":",".join(sorted({r["team"] for r in games})) if n else ""}
            for k in METRICS:out[k+"_total"]=sums.get(k,"")
            for k in ("pts","reb","ast","stl","blk","to","3pm","oreb","dreb"):
                out[k+"_per_game"]=round(sums[k]/n,3) if n else ""
            out["fg_pct"]=round(sums["fgm"]/sums["fga"],4) if n and sums["fga"] else ""
            out["ft_pct"]=round(sums["ftm"]/sums["fta"],4) if n and sums["fta"] else ""
            out["three_pct"]=round(sums["3pm"]/sums["3pa"],4) if n and sums["3pa"] else ""
            joined.append(out)
        # A roster must not double count an athlete via different Yahoo identities or duplicates.
        counts={}
        for row in joined:
            if row["match_status"]=="matched":
                counts[row["espn_athlete_id"]]=counts.get(row["espn_athlete_id"],0)+1
        for row in joined:
            if row["match_status"]=="matched" and counts[row["espn_athlete_id"]]>1:
                problems.append({"league_id":lid,"name":row["player"],"team":row["team"],
                                 "reason":"identity_conflict","yahoo_player_id":row["yahoo_player_id"],
                                 "warning":"duplicate ESPN athlete within league snapshot"})
                row["match_status"]="identity_conflict"; row["espn_athlete_id"]=""; row["identity_method"]=""
                row["games"]=0;row["historical_teams"]=""
                for k in row:
                    if k.endswith(("_total","_per_game")) or k in ("fg_pct","ft_pct","three_pct"): row[k]=""
        results[lid]=joined
    return results,problems

def main():
    ap=argparse.ArgumentParser();ap.add_argument("--stats",required=True);ap.add_argument("--rosters",required=True);ap.add_argument("--out",default="analysis");ap.add_argument("--crosswalk",help="Private reviewed identity JSON (optional)")
    args=ap.parse_args()
    stats=load_stats(args.stats)
    data=json.loads(Path(args.rosters).read_text(encoding="utf-8"))
    leagues=data["leagues"]
    result,issues=build(stats,leagues,load_crosswalk(args.crosswalk))
    out=Path(args.out);out.mkdir(parents=True,exist_ok=True)
    for lid,rows in result.items():
        if rows:
            with (out/(lid.replace(".","_")+"_roster_stats.csv")).open("w",newline="",encoding="utf-8") as f:
                w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
    latest=max(datetime.fromisoformat(r["game_date_utc"].replace("Z","+00:00")) for r in stats)
    age_days=(datetime.now(timezone.utc)-latest).total_seconds()/86400
    report={"source_games":len(set(r["game_id"] for r in stats)),"source_rows":len(stats),
            "latest_game_utc":latest.isoformat(),"source_age_days":round(age_days,2),"source_stale":age_days>3,
            "league_counts":{k:{"roster":len(v),"matched":sum(r["match_status"]=="matched" for r in v),"no_game_logs":sum(r["match_status"]=="no_game_logs" for r in v),"ambiguous":sum(r["match_status"]=="ambiguous" for r in v)} for k,v in result.items()},
            "issues":issues,"all_roster_players_matched":not issues,
            "identity_methods":{k:{"reviewed":sum(r["identity_method"]=="reviewed_crosswalk" for r in v),"provisional":sum(r["identity_method"]=="provisional_name_latest_team" for r in v)} for k,v in result.items()},
            "blocking_identity_issues":[x for x in issues if x["reason"]!="no_game_logs"],
            "no_game_logs":[x for x in issues if x["reason"]=="no_game_logs"],
            "limitations":["Name+latest observed team join is provisional; reviewed registry entries are user-attested, not independently verified",
                           "Current roster snapshot must be refreshed from Flaim separately",
                           "Historical statistics do not establish future schedule or injury availability",
                           "This does not write into Flaim or Yahoo"]}
    (out/"bridge_validation.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    print(json.dumps(report,indent=2))
    if any(x["reason"]!="no_game_logs" for x in issues):
        raise SystemExit("Ambiguous player identity: inspect bridge_validation.json")
    if issues:print("WARNING: Some roster players have no source game logs; do not treat their production as zero.")
    if age_days>3:raise SystemExit("Stale game-log source (>3 days): refresh collector before current GM analysis")
if __name__=="__main__":main()
