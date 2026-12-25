#!/usr/bin/env python3
"""Orchestrate certified NBA data and manually verified private fantasy snapshots.

No provider calls, private CI, or roster transactions.
"""
import argparse
import json
import os
import shutil
import sqlite3
import tempfile
from datetime import date, timedelta
from pathlib import Path

from bridge import METRICS
from collect import NBA_TZ, timestamp, utcnow
from identity_engine import validate_crosswalk
from identity_review import write_private
from matchup_engine import NETMON, PWT, RATIOS
from player_performance import attach_rosters, prepare
from prediction_accuracy import (FINAL, NONFINAL, PUBLIC_FILES, evaluate, match_identity,
                                 private_path, record_forecast, record_outcome, verified_final)
from predictive_matchup import (certified_inputs, compare_category, count_score, numeric_id,
                               overall, simulate, validate_totals)
from streaming_optimizer import optimize

LEAGUES={"478.l.31010":("NetMon",NETMON),"478.l.33011":("PWT",PWT)}
SOURCE="certified_post_game"
ERRORS=(ValueError,TypeError,KeyError,AttributeError,OverflowError,OSError,sqlite3.Error)
LIMITATIONS=[
    "Provider snapshots and flags must be refreshed and independently verified by the operator; no Flaim/Yahoo fetch is performed.",
    "The target date is an NBA Eastern calendar date, not a fantasy matchup boundary or a Philippine calendar date.",
    "Observed NBA slate lines are not counted fantasy lineup contributions, historical roster ownership, or proof of DNP.",
    "Simulations are conditional on verified projected counted starts; frequencies are not calibrated probabilities.",
    "Streaming recommendations are for review only. No add, drop, waiver, lineup change or automatic model fitting occurs.",
    "Store this report and the input snapshots/accuracy ledger locally; never upload them to the public repository."
]


def stage(status,reason=None,**data):
    return {"status":status,**({"reason":reason} if reason else {}),**data}


def checked_path(raw,base,release):
    p=private_path(base/raw)
    if p.is_relative_to(release):
        raise ValueError("private path cannot be inside certified release")
    return p


def config_paths(config_path,release):
    config_path=private_path(config_path)
    if config_path.is_relative_to(release):
        raise ValueError("config cannot be inside certified release")
    cfg=json.loads(config_path.read_text())
    if cfg.get("daily_schema_version")!=1:
        raise ValueError("daily analysis config schema version 1 required")
    entries=cfg.get("leagues")
    if not isinstance(entries,list) or not 1<=len(entries)<=2:
        raise ValueError("configure one or both supported leagues")
    seen=set()
    protected={config_path}
    sources={config_path}
    ledgers=set()
    result=[]
    for entry in entries:
        lid=entry.get("league_id")
        if lid not in LEAGUES or lid in seen:
            raise ValueError("league must be supported and unique")
        seen.add(lid)
        item=dict(entry)
        for key in ("rosters","matchup","crosswalk","optimizer","ledger"):
            if key in entry:
                if not isinstance(entry[key],str) or not entry[key].strip():
                    raise ValueError(f"{key}: nonempty private path required")
                item[key]=checked_path(entry[key],config_path.parent,release)
                protected.add(item[key])
                (ledgers if key=="ledger" else sources).add(item[key])
        if not all(k in item for k in ("rosters","matchup")):
            raise ValueError("rosters and matchup paths required for each league")
        for flag in ("archive_forecast","record_final","end_verified","final_confirmed"):
            if flag in item and type(item[flag]) is not bool:
                raise ValueError(f"{flag} must be a JSON boolean")
        result.append(item)
    if sources&ledgers:
        raise ValueError("accuracy ledger cannot overwrite any private input")
    return result,protected


def score_snapshot(s,lid,source,now):
    identity,_=match_identity(s)
    if identity["league_id"]!=lid or s.get("projection_schema_version")!=1:
        raise ValueError("matchup league or schema mismatch")
    status=str(s.get("status","")).lower()
    if status not in FINAL|NONFINAL:
        raise ValueError("recognized provider matchup status required")
    captured=timestamp(s["captured_at_utc"])
    if not timestamp(source)<=captured<=now or now-captured>timedelta(hours=12):
        raise ValueError("matchup capture must be aligned, not future-dated, and fresh within 12 hours")
    flags=s["validation"]
    if flags.get("current_totals_complete") is not True or any(flags.get(k) for k in
        ("ours_missing","opponent_missing","ours_errors","opponent_errors")):
        raise ValueError("complete, valid current totals are not verified")
    a=validate_totals(s["ours"]["current_totals"],lid)
    b=validate_totals(s["opponent"]["current_totals"],lid)
    cats={}
    for cat in LEAGUES[lid][1]:
        lead,av,bv,margin=compare_category(a,b,cat)
        cats[cat]={"leader":lead,"ours":av,"opponent":bv,"signed_margin":margin}
    score=count_score(x["leader"] for x in cats.values())
    return {"identity":identity,"provider_status":status,"captured_at_utc":captured.isoformat(),
            "score":score,"arithmetic_outcome":overall(score),"categories":cats,
            "basis":"calculated from user-attested provider totals; exact ratios may differ from provider tie rules",
            "no_live_games_verified":flags.get("no_live_games") is True}


def roster_view(s,league,perf,confirmed,cross,target):
    if s["validation"].get("rosters_verified") is not True:
        raise ValueError("complete current rosters not verified")
    sides={}
    for side in ("ours","opponent"):
        values=s[side]["player_ids"]
        if not isinstance(values,list) or not values:
            raise ValueError("explicit nonempty player list required for each side")
        ids=[numeric_id(p) for p in values]
        if len(ids)!=len(set(ids)) or set(ids)&set(sides):
            raise ValueError("duplicate or overlapping roster IDs")
        sides.update({pid:side for pid in ids})
    people=league["players"]
    if not isinstance(people,list):
        raise ValueError("combined roster list required")
    normalized=[{**p,"playerId":numeric_id(p["playerId"])} for p in people]
    if len(normalized)!=len(sides) or {p["playerId"] for p in normalized}!=set(sides):
        raise ValueError("combined current roster does not reconcile with both sides")
    view=attach_rosters(perf,confirmed,[{**league,"players":normalized}],cross)
    slate={}
    for r in confirmed:
        if timestamp(r["game_date_utc"]).astimezone(NBA_TZ).date()==target:
            slate.setdefault(r["athlete_id"],[]).append({
                k:r[k] for k in ("game_id","game_date_utc","team","minutes",*METRICS)})
    players=[]
    matched_ids=[p["espn_athlete_id"] for p in view["leagues"][league["league_id"]] if p["match_status"]=="matched"]
    if len(matched_ids)!=len(set(matched_ids)):
        raise ValueError("multiple roster IDs resolve to the same NBA athlete")
    for p in view["leagues"][league["league_id"]]:
        side=sides[p["yahoo_player_id"]]
        appearances=slate.get(p["espn_athlete_id"],[])
        players.append({**p,"side":side,
                        "nba_slate_appearances":appearances if p["match_status"]=="matched" else None,
                        "slate_status":("IDENTITY_UNRESOLVED" if p["match_status"]!="matched"
                                        else "OBSERVED" if appearances else "NO_CONFIRMED_APPEARANCE")})
    # A currently rostered player's past NBA box score does not establish fantasy ownership/start.
    return {"basis":"current verified roster; NBA slate appearances only, not fantasy lineup totals",
            "players":players,"identity_issues":view["identity_issues"],
            "unresolved_players":sum(p["match_status"]!="matched" for p in players),
            "identity_warnings":sum(bool(p["identity_warning"]) for p in players)}


def run_league(entry,mode,frozen,target,rows,source,perf,confirmed,now,clock,work):
    lid=entry["league_id"]
    report={"league_id":lid,"name":LEAGUES[lid][0],"status":"BLOCKED","decision":"HOLD — no verified move",
            "stages":{k:stage("SKIPPED","not reached") for k in
                      ("scoreboard","roster","prediction","streaming","final","archive","accuracy")}}
    st=report["stages"]
    # Freeze input bytes once before consuming them. Do not silently reread edited snapshots.
    local={}
    try:
        work.mkdir(mode=0o700)
        for k in ("matchup","rosters","crosswalk","optimizer"):
            if k in entry:
                p=work/(k+".json")
                try:
                    p.write_bytes(entry[k].read_bytes());p.chmod(0o600);local[k]=p
                except OSError:
                    if k=="matchup":raise
        s=json.loads(local["matchup"].read_bytes())
        scoreboard=score_snapshot(s,lid,source,now)
        st["scoreboard"]=stage("READY",**scoreboard)
    except ERRORS as exc:
        st["scoreboard"]=stage("BLOCKED",str(exc))
        return report
    final=scoreboard["provider_status"] in FINAL
    report["matchup_final_status"]=final
    if final:
        try:
            if entry.get("final_confirmed") is not True:
                raise ValueError("explicit final provider confirmation required; displayed scoreboard is arithmetic only")
            actual=verified_final(s,scoreboard["identity"])
            st["final"]=stage("READY",**actual)
        except ERRORS as exc:
            st["final"]=stage("BLOCKED",str(exc))
    else:
        st["final"]=stage("SKIPPED","matchup is not final")
    league=None;cross={}
    try:
        matches=[l for l in json.loads(local["rosters"].read_bytes())["leagues"] if l["league_id"]==lid]
        if len(matches)!=1:raise ValueError("exactly one combined roster is required")
        league=matches[0]
        if "crosswalk" in entry:
            cross=validate_crosswalk(json.loads(local["crosswalk"].read_bytes()))
        result=roster_view(s,league,perf,confirmed,cross,target)
        st["roster"]=stage("PARTIAL" if result["unresolved_players"] or result["identity_warnings"] else "READY",**result)
    except ERRORS as exc:
        st["roster"]=stage("BLOCKED",str(exc))
    if final:
        st["prediction"]=stage("SKIPPED","matchup is final; no future forecast")
        st["streaming"]=stage("SKIPPED","matchup is final")
        report["decision"]="NO MOVE — matchup final"
    elif st["roster"]["status"] not in ("READY","PARTIAL"):
        st["prediction"]=stage("BLOCKED","roster stage not validated")
        st["streaming"]=stage("BLOCKED","projection unavailable")
    else:
        try:
            q=simulate(rows,league,s,source,SOURCE,cross,entry.get("trials",5000),
                       entry.get("seed",42),entry.get("recent_weight",.5),now=now)
            st["prediction"]=stage("READY" if q["ready"] else "BLOCKED",report=q)
        except ERRORS as exc:
            st["prediction"]=stage("BLOCKED",str(exc))
        if st["prediction"]["status"]!="READY":
            st["streaming"]=stage("BLOCKED" if "optimizer" in entry else "SKIPPED","verified projection unavailable")
        elif "optimizer" not in entry:
            st["streaming"]=stage("NOT_REQUESTED","no verified market/calendar input provided")
        else:
            try:
                opt=json.loads(local["optimizer"].read_bytes())
                q=optimize(rows,league,s,opt,source,SOURCE,cross,entry.get("optimizer_trials",2000),
                           entry.get("seed",42),entry.get("recent_weight",.5),
                           entry.get("max_moves",1),entry.get("max_scenarios",100),now=now)
                st["streaming"]=stage("READY" if q["ready"] else "BLOCKED",report=q)
                if q["ready"]:report["decision"]=q["recommendation"]
            except ERRORS as exc:
                st["streaming"]=stage("BLOCKED",str(exc))
    try:
        if entry.get("archive_forecast") is True and entry.get("record_final") is True:
            raise ValueError("request either forecast or final archival, not both")
        if entry.get("archive_forecast") is True:
            if final or st["prediction"]["status"]!="READY":
                raise ValueError("fresh ready nonfinal forecast required for archival")
            result=record_forecast(entry["ledger"],frozen,target,local["rosters"],local["matchup"],
                                   entry["matchup_end_utc"],entry.get("end_verified",False),local.get("crosswalk"),
                                   entry.get("trials",5000),entry.get("seed",42),entry.get("recent_weight",.5),clock=clock)
            st["archive"]=stage("READY",record=result)
        elif entry.get("record_final") is True:
            if mode!="post-game" or not final or st["final"]["status"]!="READY":
                raise ValueError("verified final result in post-game mode required")
            if not entry["ledger"].is_file():raise ValueError("no existing prospective ledger")
            result=record_outcome(entry["ledger"],local["matchup"],True,entry.get("supersedes"),clock=clock)
            st["archive"]=stage("READY",record=result)
        else:
            st["archive"]=stage("NOT_REQUESTED","no ledger write requested")
    except ERRORS as exc:
        st["archive"]=stage("BLOCKED",str(exc))
    try:
        if "ledger" not in entry:
            st["accuracy"]=stage("NOT_REQUESTED","no ledger configured")
        elif not entry["ledger"].is_file():
            st["accuracy"]=stage("NOT_REQUESTED","no prospective ledger created yet")
        else:
            q=evaluate(entry["ledger"])
            st["accuracy"]=stage("READY",primary_groups=[g for g in q["primary_groups"] if g["league_id"]==lid],
                                 lead_time_groups=[g for g in q["lead_time_groups"] if g["league_id"]==lid],
                                 limitations=q["limitations"])
    except ERRORS as exc:
        st["accuracy"]=stage("BLOCKED",str(exc))
    report["status"]="PARTIAL" if any(v["status"] in ("PARTIAL","BLOCKED") for v in st.values()) else "READY"
    return report


def safe(value):
    """Escape user/provider-supplied text in Markdown cells."""
    return str(value).replace("&","&amp;").replace("<","&lt;").replace(">","&gt;").replace("|","&#124;").replace("\n"," ").replace("\r"," ")


def fmt(value,ratio=False):
    if value is None:return "—"
    if ratio:return f"{100*value:.2f}%"
    return f"{value:.1f}" if isinstance(value,float) else str(value)


def render(report):
    lines=[f"# {report['mode'].title()} fantasy analysis","",
           f"NBA Eastern target date: {report['target_nba_date']} | Status: **{report['status']}**",""]
    src=report["source"]
    lines.append(f"Certified NBA source: {src['status']}"+(f" ({safe(src['as_of_utc'])})" if src["status"]=="READY" else " — "+safe(src.get("reason",""))))
    for l in report["leagues"]:
        st=l["stages"];score=st["scoreboard"]
        lines.extend(["",f"## {l['name']} — {l['status']}","",f"**Decision:** {safe(l['decision'])}"])
        if score["status"]=="READY":
            a=score["score"]
            lines.extend([f"Calculated current score: {a['ours']}-{a['opponent']}-{a['tie']} ({a['unknown']} unknown); provider status: {safe(score['provider_status'])}.",
                          "", "| Category | Ours | Opponent | Leader | Projected ours | Projected opponent | Simulated win frequency |",
                          "|---|---:|---:|---|---:|---:|---:|"])
            projected={c["category"]:c for c in st["prediction"].get("report",{}).get("categories",[])}
            official=st["final"].get("categories",{})
            for cat,c in score["categories"].items():
                q=projected.get(cat,{})
                lead=official.get(cat,c)["leader"]
                # Show provider-attested final leaders when verified; numeric cells remain exact aggregate totals.
                vals=[cat,fmt(c["ours"],cat in RATIOS),fmt(c["opponent"],cat in RATIOS),lead,
                      fmt(q.get("simulated_ours",{}).get("median"),cat in RATIOS),
                      fmt(q.get("simulated_opponent",{}).get("median"),cat in RATIOS),
                      fmt(q.get("simulation_frequency",{}).get("ours"),True)]
                lines.append("| "+" | ".join(map(safe,vals))+" |")
            if st["final"]["status"]=="READY":
                a=st["final"]["score"]
                lines.append(f"Verified provider category score: {a['ours']}-{a['opponent']}-{a['tie']} ({a['unknown']} unknown).")
            if st["prediction"]["status"]=="READY":
                q=st["prediction"]["report"]
                f=q["matchup_simulation_frequency"]
                lines.append(f"Conditional matchup simulation: win {fmt(f['ours'],True)}, loss {fmt(f['opponent'],True)}, tie {fmt(f['tie'],True)}, unknown {fmt(f['unknown'],True)}.")
                lines.append("Comeback categories (highest simulated frequency first): "+safe(", ".join(q["comeback_categories"]) or "none"))
        players=st["roster"].get("players",[])
        if players:
            lines.extend(["","### Current roster and observed NBA slate (not fantasy lineup contributions)","",
                          "| Side | Player | Slate status | PTS | REB | AST | STL | BLK | 3PM | TO | Last-5 PTS/game |",
                          "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"])
            for p in players:
                games=p["nba_slate_appearances"]
                last5=(p.get("profile") or {}).get("windows",{}).get("last5") or {}
                values=[p["side"],p["player"],p["slate_status"],*[sum(r[k] for r in games) if games else "—" for k in ("pts","reb","ast","stl","blk","3pm","to")],
                        fmt(last5.get("per_game",{}).get("pts"))]
                lines.append("| "+" | ".join(map(safe,values))+" |")
        plan=st["streaming"].get("report",{}).get("review_plan")
        if plan:
            lines.extend(["",f"Review only: add {safe(', '.join(plan['add_players']))}; drop {safe(', '.join(plan['drop_players']))}. Recheck provider eligibility and long-term player value."])
        lines.extend(["","### Validation and accuracy",""])
        for key,data in st.items():
            reason=data.get("reason") or "; ".join(str(b.get("reason","")) for b in data.get("report",{}).get("blockers",[]))
            lines.append(f"- {key}: {data['status']}"+(" — "+safe(reason) if reason else ""))
        for g in st["accuracy"].get("primary_groups",[]):
            lines.append(f"- Model {safe(g['model_id'][:12])}: {g['finalized_matchups']} finalized, {g['pending_matchups']} pending; {safe(g['sample_status'])}.")
    lines.extend(["","## Limitations","",*("- "+x for x in report["limitations"])])
    return "\n".join(lines)+"\n"


def save_report(out,markdown,report):
    write_private(out,report)
    if markdown:
        markdown.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        fd,tmp=tempfile.mkstemp(prefix=".daily-",dir=markdown.parent)
        try:
            with os.fdopen(fd,"w",encoding="utf-8") as f:f.write(render(report))
            os.replace(tmp,markdown)
        finally:
            Path(tmp).unlink(missing_ok=True)


def analyze(mode,release,target,config,out,clock=None,markdown=None):
    if mode not in ("pre-game","post-game"):raise ValueError("unsupported mode")
    clock=clock or utcnow
    now=timestamp(clock())
    release=Path(release).resolve()
    config=private_path(config)
    out=checked_path(str(Path(out).resolve()),config.parent,release)
    entries,protected=config_paths(config,release)
    if out in protected or out.suffix.lower()!=".json":
        raise ValueError("output must be a separate private JSON report, not an input or ledger")
    if markdown is not None:
        markdown=checked_path(str(Path(markdown).resolve()),config.parent,release)
        if markdown in protected or markdown==out or markdown.suffix.lower()!=".md":
            raise ValueError("Markdown output must be a separate private .md file")
    report={"daily_schema_version":1,"private":True,"mode":mode,"target_nba_date":target.isoformat(),
            "run_started_utc":now.isoformat(),"status":"BLOCKED","source":stage("BLOCKED"),
            "leagues":[],"limitations":LIMITATIONS}
    # A release can be updated concurrently; use one frozen copy for each league and archive.
    with tempfile.TemporaryDirectory() as tmp:
        frozen=Path(tmp)
        try:
            for name in PUBLIC_FILES:shutil.copyfile(release/name,frozen/name)
            rows,source,provenance=certified_inputs(frozen,target,now=now)
            perf=json.loads((frozen/"player_performance.json").read_text())
            confirmed,_,counts=prepare(rows,source)
            if (perf["source_status"]!=SOURCE or perf["target_nba_date"]!=target.isoformat()
                    or timestamp(perf["as_of_utc"])!=timestamp(source)
                    or perf["source_counts"]!=counts or counts["unknown_participation_excluded"]
                    or counts["rows_after_cutoff_excluded"]):
                raise ValueError("certified performance metadata/appearance counts do not reconcile")
            report["source"]=stage("READY",as_of_utc=source,provenance=provenance,counts=counts)
        except ERRORS as exc:
            report["source"]=stage("BLOCKED",str(exc))
            save_report(out,markdown,report)
            return report
        config.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".daily-",dir=config.parent) as work:
            for i,entry in enumerate(entries):
                report["leagues"].append(run_league(entry,mode,frozen,target,rows,source,perf,confirmed,now,clock,Path(work)/str(i)))
    states=[l["status"] for l in report["leagues"]]
    report["status"]="READY" if all(s=="READY" for s in states) else "BLOCKED" if all(s=="BLOCKED" for s in states) else "PARTIAL"
    save_report(out,markdown,report)
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--mode",choices=("pre-game","post-game"),required=True)
    p.add_argument("--certified-dir",required=True)
    p.add_argument("--target-date",type=date.fromisoformat,required=True)
    p.add_argument("--config",required=True)
    p.add_argument("--out",required=True)
    p.add_argument("--markdown",help="optional separate private Markdown digest")
    a=p.parse_args()
    try:
        r=analyze(a.mode,a.certified_dir,a.target_date,a.config,a.out,markdown=a.markdown)
    except ERRORS:
        # Avoid leaking private snapshot contents or paths to terminal/automation logs.
        print("BLOCKED — invalid private configuration or output; verify schema and paths.")
        return 2
    print("Daily analysis: "+r["status"]+" — private report written.")
    return 0 if r["status"]=="READY" else 2


if __name__=="__main__":
    raise SystemExit(main())
