#!/usr/bin/env python3
"""Review candidate identities and record explicit user-attested mappings locally."""
import argparse
import json
import os
import tempfile
from pathlib import Path

from bridge import load_stats
from collect import utcnow
from identity_engine import IdentityIndex, load_crosswalk, normalize, validate_crosswalk


def write_private(path,payload):
    path=Path(path).resolve()
    if "private" not in path.resolve().parts:
        raise ValueError("choose a private/ directory")
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix=".identity-",dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump(payload,f,indent=2,allow_nan=False)
        os.replace(tmp,path)
    finally:
        Path(tmp).unlink(missing_ok=True)

def review(stats, leagues, crosswalk=None):
    index=IdentityIndex(stats)
    results=[]
    for league in leagues:
        for player in league["players"]:
            r=index.resolve(league["league_id"],player,crosswalk)
            results.append({"league_id":league["league_id"],"yahoo_player_id":player.get("playerId"),
                            "name":player.get("name"),"team":player.get("team"),
                            **{k:v for k,v in r.items() if k!="games"}})
    return {"private":True,"resolved":sum(r["status"]=="matched" for r in results),
            "reviewed":sum(r["method"]=="reviewed_crosswalk" for r in results),
            "provisional":sum(r["method"]=="provisional_name_latest_team" for r in results),
            "needs_review":sum(r["status"]!="matched" for r in results),"players":results}


def confirm(stats,path,key,aid,name,evidence,now=None):
    path=Path(path)
    # Keep registries in a private, git-ignored directory; never create parent
    # directories outside the caller's chosen private destination implicitly.
    if "private" not in path.resolve().parts:
        raise ValueError("choose a private/ directory for the reviewed crosswalk")
    index=IdentityIndex(stats)
    aid=str(aid)
    if aid not in index.by_id or aid in index.invalid or normalize(name) not in {
        normalize(r["player"]) for r in index.by_id[aid]}:
        raise ValueError("reviewed ESPN athlete and name do not match valid source records")
    old=load_crosswalk(path) if path.exists() else {}
    if key in old:
        raise ValueError("mapping already exists; review and edit private registry explicitly")
    entry={"yahoo_player_key":key,"espn_athlete_id":aid,
           "reviewed_name":name,"reviewed_at":(now or utcnow()).isoformat(),"evidence":evidence}
    payload={"schema_version":1,"entries":[*old.values(),entry]}
    validate_crosswalk(payload)
    write_private(path,payload)
    return entry


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    sub=ap.add_subparsers(dest="command",required=True)
    r=sub.add_parser("review")
    r.add_argument("--stats",required=True);r.add_argument("--rosters",type=Path,required=True)
    r.add_argument("--crosswalk",type=Path);r.add_argument("--out",type=Path,default=Path("private/identity_review.json"))
    c=sub.add_parser("confirm",help="Record a mapping only after independently checking both provider identities")
    c.add_argument("--stats",required=True);c.add_argument("--crosswalk",type=Path,default=Path("private/identity_crosswalk.json"))
    c.add_argument("--yahoo-key",required=True);c.add_argument("--espn-id",required=True)
    c.add_argument("--name",required=True);c.add_argument("--evidence",required=True)
    a=ap.parse_args()
    if a.command=="review":
        if "private" not in a.out.resolve().parts:
            raise SystemExit("choose a private/ directory for the identity review")
        result=review(load_stats(a.stats),json.loads(a.rosters.read_text())["leagues"],load_crosswalk(a.crosswalk))
        write_private(a.out,result)
        print(json.dumps({k:v for k,v in result.items() if k!="players"},indent=2))
    else:
        confirm(load_stats(a.stats),a.crosswalk,a.yahoo_key,a.espn_id,a.name,a.evidence)
        print("Reviewed mapping saved locally. Evidence is user-attested, not verified by this CLI.")


if __name__=="__main__":
    main()
