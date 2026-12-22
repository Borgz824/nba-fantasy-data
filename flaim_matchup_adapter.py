#!/usr/bin/env python3
"""Convert a manually supplied Flaim matchup response to auditable current totals.

No schedule, future starts, or roster membership is inferred.
Input is a JSON export of the get_matchups data object; do not commit private exports.
"""
import argparse,json
from pathlib import Path
from collect import integer, timestamp
from identity_review import write_private

METRIC_IDS={"9004003":("fgm","fga"),"9007006":("ftm","fta"),"6":("fta",),"7":("ftm",),"9":("3pa",),"10":("3pm",),"12":("pts",),"13":("oreb",),"14":("dreb",),"15":("reb",),"16":("ast",),"17":("stl",),"18":("blk",),"19":("to",)}
CATS={"478.l.31010":("fgm","fga","ftm","fta","3pm","pts","reb","ast","stl","blk","to"),"478.l.33011":("fgm","fga","ftm","fta","3pm","3pa","pts","oreb","dreb","reb","ast","stl","blk","to")}

def totals(side,league_id):
    values={};errors=[]
    for item in side.get("categories",[]):
        stat=str(item.get("statId",""))
        if stat not in METRIC_IDS:continue
        keys=METRIC_IDS[stat]
        try:
            raw=str(item["value"])
            chunks=raw.split("/")
            if len(chunks)!=len(keys):raise ValueError("wrong component count")
            parsed={k:integer(v) for k,v in zip(keys,chunks)}
            if any(k in values and values[k]!=v for k,v in parsed.items()):
                raise ValueError("conflicting duplicate Yahoo total")
            values.update(parsed)
        except (KeyError,TypeError,ValueError):
            errors.append({"statId":stat,"reason":"missing or invalid Yahoo value"})
    missing=sorted(set(CATS[league_id])-set(values))
    return values,errors,missing

def adapt(payload,league_id,team_id,captured_at_utc=None):
    if league_id not in CATS:raise ValueError("Unsupported league")
    if payload.get("leagueKey")!=league_id:raise ValueError("League key mismatch")
    matches=[m for m in payload.get("matchups",[]) if team_id in (str(m.get("home",{}).get("teamId")),str(m.get("away",{}).get("teamId")))]
    if len(matches)!=1:raise ValueError("Expected exactly one matchup for team")
    match=matches[0]
    ours=match["home"] if str(match["home"]["teamId"])==team_id else match["away"]
    opponent=match["away"] if ours is match["home"] else match["home"]
    our_totals,our_errors,our_missing=totals(ours,league_id)
    opp_totals,opp_errors,opp_missing=totals(opponent,league_id)
    return {"projection_schema_version":1,"league_id":league_id,"week":match.get("week"),"status":match.get("status"),
            "captured_at_utc":timestamp(captured_at_utc).isoformat() if captured_at_utc is not None else None,
            "ours":{"team_id":team_id,"team_name":ours.get("teamName"),"current_totals":our_totals,"player_ids":[],"remaining_games":{},"remaining_starts_by_id":{}},
            "opponent":{"team_id":str(opponent["teamId"]),"team_name":opponent.get("teamName"),"current_totals":opp_totals,"player_ids":[],"remaining_games":{},"remaining_starts_by_id":{}},
            "validation":{"current_totals_complete":not(our_errors or opp_errors or our_missing or opp_missing),
                          "ours_missing":our_missing,"opponent_missing":opp_missing,"ours_errors":our_errors,"opponent_errors":opp_errors,
                          "future_starts_verified":False,"rosters_verified":False,"availability_reviewed":False,
                          "scoring_rules_verified":False,"no_live_games":False,"baseline_aligned":False,
                          "note":"Supply the real capture time and complete both roster ID lists and remaining_starts_by_id only after verifying lineup, schedule, current totals and baseline alignment. Legacy name-keyed remaining_games is not used by Phase 5.3."}}

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--flaim",required=True);ap.add_argument("--league-id",required=True);ap.add_argument("--team-id",required=True);ap.add_argument("--out",required=True)
    ap.add_argument("--captured-at-utc",help="Actual timezone-aware Flaim export time; never substitute conversion time")
    a=ap.parse_args()
    out=Path(a.out).resolve()
    if ("private" not in out.parts or any(p in ("output","collector-cache") for p in out.parts)
            or out==Path(a.flaim).resolve()):
        ap.error("choose a private output outside public collector/cache, distinct from the source")
    payload=json.loads(Path(a.flaim).read_text(encoding="utf-8"))
    result=adapt(payload.get("data",payload),a.league_id,a.team_id,a.captured_at_utc)
    write_private(out,result)
    print(json.dumps(result["validation"],indent=2))
    if not result["validation"]["current_totals_complete"]:raise SystemExit("Missing current Yahoo totals")

if __name__=="__main__":main()
