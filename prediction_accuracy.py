#!/usr/bin/env python3
"""Private prospective forecast archive and accuracy evaluation.

Only fresh certified predictions may enter the prospective ledger. The local
ledger is append-only through this API, not a trusted external timestamp service.
"""
import argparse
import hashlib
import json
import math
import os
import sqlite3
import sys
import tempfile
import zlib
from collections import defaultdict
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from statistics import mean

from collect import timestamp, utcnow
from identity_engine import validate_crosswalk
from identity_review import write_private
from matchup_engine import NETMON, PWT, RATIOS
from predictive_matchup import (certified_inputs, simulate, validate_totals, compare_category,
                                count_score, overall, numeric_id, OUTCOMES)

VERSION=1
MODEL_VERSION="phase5.3-whole-appearance-bootstrap-v1"
SCORED=("ours","opponent","tie")
FINAL={"postevent","final","completed","complete"}
NONFINAL={"preevent","midevent","pre","in_progress","scheduled","inprogress"}
PUBLIC_FILES=("coverage.json","games.csv","player_game_logs.csv","unverified_participation.csv",
              "nba_store.sqlite3","store_validation.json","player_performance.json","performance_validation.json")
MODEL_FILES=("predictive_matchup.py","player_performance.py","bridge.py","identity_engine.py",
             "collect.py","quality_gate.py","player_store.py","matchup_engine.py","flaim_matchup_adapter.py")
MIN_REVIEW_MATCHUPS=30
LIMITATIONS=[
    "Only fresh forecasts created by this archive command are scored as prospective; imported old predictions and exploratory backtests cannot enter it.",
    "Local timestamps, source captures, end times and provider results remain user-attested; hashes and append-only API protect against accidental edits, not a malicious owner or manipulated system clock.",
    "Prediction inputs include private snapshots; archive only locally under private/, with owner-only access and secure backup.",
    "Category values are evaluated separately in their native units; ratio errors are decimal fractions. Provider-attested category leaders are used for outcomes; exact-ratio disagreements are flagged.",
    "Unknown actual outcomes and simulation unknown mass are not treated as losses or zeros. Classification skips them; numeric errors use defined observed and projected values.",
    "Primary metrics count the earliest archived forecast per distinct matchup/model. Lead-time groups select earliest within each bucket; buckets can include the same matchup and must not be pooled.",
    "30 distinct scored matchups is a review threshold, not evidence of calibration or statistical independence. No model is fitted, automatically promoted, or calibrated.",
    "Only successfully archived forecasts enter evaluation; selection and missing final results can bias measured accuracy.",
    "Observed final totals evaluate the forecast, not causal effects of unexecuted streaming alternatives or hypothetical lineups."
]


def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(value).hexdigest()


def private_path(path):
    p=Path(path).resolve()
    if "private" not in p.parts or any(x in ("output","collector-cache") for x in p.parts):
        raise ValueError("choose a path under private/ outside public artifact/cache")
    return p


def connect(path,write=False):
    p=private_path(path)
    if write:
        p.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        try:
            fd=os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
        except FileExistsError:
            pass
    elif not p.is_file():
        raise ValueError("private prediction ledger not found")
    if os.name=="posix" and p.stat().st_mode&0o077:
        raise ValueError("ledger must have owner-only file permissions")
    db=sqlite3.connect(p if write else p.as_uri()+"?mode=ro",uri=not write,timeout=30)
    db.row_factory=sqlite3.Row
    try:
        db.execute("PRAGMA recursive_triggers=ON")
        if write:
            db.execute("PRAGMA foreign_keys=ON")
        version=db.execute("PRAGMA user_version").fetchone()[0]
        if version==0 and write:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                raise ValueError("unrecognized existing database")
            # A second writer racing initialization rechecks the schema under lock.
            db.execute("BEGIN IMMEDIATE")
            try:
                if db.execute("PRAGMA user_version").fetchone()[0]==0:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                        raise ValueError("unrecognized schema")
                    db.execute("CREATE TABLE blobs (sha256 TEXT PRIMARY KEY, bytes INTEGER NOT NULL, compressed BLOB NOT NULL)")
                    db.execute("""CREATE TABLE forecasts (
                      forecast_id TEXT PRIMARY KEY, match_key TEXT NOT NULL, model_id TEXT NOT NULL,
                      captured_utc TEXT NOT NULL, issued_utc TEXT NOT NULL, end_utc TEXT NOT NULL,
                      payload BLOB NOT NULL, UNIQUE(match_key,model_id,captured_utc))""")
                    db.execute("""CREATE TABLE outcomes (
                      outcome_id TEXT PRIMARY KEY, match_key TEXT NOT NULL, observed_utc TEXT NOT NULL,
                      recorded_utc TEXT NOT NULL, supersedes TEXT REFERENCES outcomes(outcome_id),
                      payload BLOB NOT NULL, UNIQUE(match_key,observed_utc))""")
                    for table in ("blobs","forecasts","outcomes"):
                        for op in ("UPDATE","DELETE"):
                            db.execute(f"CREATE TRIGGER no_{op.lower()}_{table} BEFORE {op} ON {table} "
                                       "BEGIN SELECT RAISE(ABORT,'append-only ledger'); END")
                    db.execute(f"PRAGMA user_version={VERSION}")
                db.commit()
            except Exception:
                db.rollback();raise
        if db.execute("PRAGMA user_version").fetchone()[0]!=VERSION:
            raise ValueError("unsupported accuracy ledger schema")
        if db.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise ValueError("ledger integrity check failed")
        return db
    except Exception:
        db.close();raise


def blob_bytes(db,h):
    r=db.execute("SELECT bytes,compressed FROM blobs WHERE sha256=?",(h,)).fetchone()
    if not r:raise ValueError("missing archived evidence")
    try:raw=zlib.decompress(r["compressed"])
    except zlib.error as exc:raise ValueError("invalid archived evidence compression") from exc
    if len(raw)!=r["bytes"] or digest(raw)!=h:raise ValueError("archived evidence hash mismatch")
    return raw


def save_evidence(db,files):
    refs={}
    for name,raw in files.items():
        h=digest(raw)
        if db.execute("SELECT 1 FROM blobs WHERE sha256=?",(h,)).fetchone():
            if blob_bytes(db,h)!=raw:raise ValueError("evidence conflict")
        else:
            db.execute("INSERT INTO blobs VALUES (?,?,?)",(h,len(raw),zlib.compress(raw,6)))
        refs[name]=h
    return refs


def read_payload(row,id_col):
    raw=row["payload"]
    if digest(raw)!=row[id_col]:raise ValueError("ledger record hash mismatch")
    p=json.loads(raw)
    # The index columns are checked against the immutable payload too.
    fields=("match_key","model_id","captured_utc","issued_utc","end_utc") if id_col=="forecast_id" else (
        "match_key","observed_utc","recorded_utc","supersedes")
    if any(row[k]!=p.get(k) for k in fields):raise ValueError("ledger index does not reconcile")
    return p


def match_identity(snapshot):
    lid=snapshot["league_id"]
    if lid not in ("478.l.31010","478.l.33011"):raise ValueError("unsupported league")
    week=snapshot["week"]
    if isinstance(week,bool) or not str(week).isdigit() or int(week)<1:raise ValueError("invalid matchup week")
    a=numeric_id(snapshot["ours"]["team_id"]);b=numeric_id(snapshot["opponent"]["team_id"])
    if a==b:raise ValueError("same team on both sides")
    identity={"league_id":lid,"week":int(week),"ours_team_id":a,"opponent_team_id":b}
    return identity,digest(canonical([lid,int(week),*sorted([a,b])]))


def record_forecast(ledger,release,target,rosters,matchup,end_utc,end_verified=False,crosswalk=None,
                    trials=5000,seed=42,recent_weight=.5,clock=None):
    """Generate from frozen certified bytes, not from an imported prediction report."""
    clock=clock or utcnow
    start=timestamp(clock());end=timestamp(end_utc)
    if end_verified is not True or not start<end<=start+timedelta(days=30):
        raise ValueError("verify matchup end time; it must be future and within 30 days")
    release=Path(release).resolve();path=private_path(ledger)
    if path.is_relative_to(release):raise ValueError("ledger cannot be placed inside release artifact")
    input_paths={"private/rosters.json":private_path(rosters),"private/matchup.json":private_path(matchup)}
    if crosswalk is not None:input_paths["private/crosswalk.json"]=private_path(crosswalk)
    if path in input_paths.values():raise ValueError("ledger must not overwrite private inputs")
    files={name:p.read_bytes() for name,p in input_paths.items()}
    s=json.loads(files["private/matchup.json"]);identity,key=match_identity(s)
    if str(s.get("status","")).lower() not in NONFINAL:
        raise ValueError("explicit recognized nonfinal matchup status required")
    league=[l for l in json.loads(files["private/rosters.json"])["leagues"] if l["league_id"]==identity["league_id"]]
    if len(league)!=1:raise ValueError("exactly one matching combined roster required")
    cross=validate_crosswalk(json.loads(files["private/crosswalk.json"])) if crosswalk is not None else {}
    for name in PUBLIC_FILES:files["public/"+name]=(release/name).read_bytes()
    for name in MODEL_FILES:files["code/"+name]=(Path(__file__).resolve().parent/name).read_bytes()
    files["code/prediction_accuracy.py"]=Path(__file__).read_bytes()
    # Validate the exact archived copy rather than a changing working directory.
    with tempfile.TemporaryDirectory() as td:
        frozen=Path(td)
        for name in PUBLIC_FILES:(frozen/name).write_bytes(files["public/"+name])
        rows,source,provenance=certified_inputs(frozen,target,now=start)
        q=simulate(rows,league[0],s,source,"certified_post_game",cross,trials,seed,recent_weight,now=start)
    if not q["ready"]:raise ValueError("forecast blocked by Phase 5.3: "+str(q.get("blockers",[])))
    if not sum(q["remaining_starts"].values()):raise ValueError("at least one verified future counted start required")
    issued=timestamp(clock())
    if issued<start or issued>=end or not timestamp(q["captured_at_utc"])<=issued<=timestamp(q["captured_at_utc"])+timedelta(hours=12):
        raise ValueError("forecast was not issued before verified end or is stale")
    # The certified source must also remain fresh through issuance.
    if issued-timestamp(source)>timedelta(hours=12):raise ValueError("certified source expired during forecast")
    model={"version":MODEL_VERSION,"settings":q["model"],"python":sys.version.split()[0],
           "module_hashes":{name:digest(files["code/"+name]) for name in MODEL_FILES}}
    model_id=digest(canonical(model))
    with closing(connect(path,True)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        for r in db.execute("SELECT * FROM forecasts WHERE match_key=?",(key,)):
            prior=read_payload(r,"forecast_id")
            if prior["identity"]!=identity or prior["end_utc"]!=end.isoformat():
                raise ValueError("matchup orientation or verified end conflicts with existing forecast")
        if db.execute("SELECT 1 FROM outcomes WHERE match_key=?",(key,)).fetchone():
            raise ValueError("outcome already recorded; no prospective forecast allowed")
        refs=save_evidence(db,files)
        issued=timestamp(clock())
        if (issued<start or issued>=end or issued-timestamp(source)>timedelta(hours=12)
                or not timestamp(q["captured_at_utc"])<=issued<=timestamp(q["captured_at_utc"])+timedelta(hours=12)):
            raise ValueError("forecast expired or verified matchup ended before archival")
        payload={"schema_version":VERSION,"kind":"forecast","match_key":key,"identity":identity,
                 "model_id":model_id,"model":model,"captured_utc":q["captured_at_utc"],
                 "issued_utc":issued.isoformat(),"end_utc":end.isoformat(),"target_nba_date":target.isoformat(),
                 "evidence":refs,"source_provenance":provenance,"forecast":q,
                 "prospective_user_attested":True}
        raw=canonical(payload);fid=digest(raw)
        prior=db.execute("SELECT * FROM forecasts WHERE match_key=? AND model_id=? AND captured_utc=?",
                         (key,model_id,q["captured_at_utc"])).fetchone()
        if prior:
            prior_p=read_payload(prior,"forecast_id")
            if prior_p["evidence"]==refs and prior_p["forecast"]==q:return {"status":"ALREADY_ARCHIVED","forecast_id":prior["forecast_id"]}
            raise ValueError("conflicting forecast for same matchup/model/capture")
        db.execute("INSERT INTO forecasts VALUES (?,?,?,?,?,?,?)",(fid,key,model_id,q["captured_at_utc"],issued.isoformat(),end.isoformat(),raw))
        return {"status":"ARCHIVED","forecast_id":fid,"issued_utc":issued.isoformat(),"model_id":model_id}


def verified_final(snapshot,identity):
    if snapshot.get("outcome_schema_version")!=VERSION:
        raise ValueError("final outcome schema version 1 required")
    if match_identity(snapshot)[0]!=identity:raise ValueError("final matchup orientation mismatch")
    if str(snapshot.get("status","")).lower() not in FINAL:
        raise ValueError("provider matchup must be final")
    flags=snapshot.get("validation",{})
    if flags.get("current_totals_complete") is not True or flags.get("final_results_verified") is not True:
        raise ValueError("complete final totals and official category leaders must be verified")
    if any(flags.get(k) for k in ("ours_missing","opponent_missing","ours_errors","opponent_errors")):
        raise ValueError("final provider adapter reports incomplete or invalid totals")
    cats=NETMON if identity["league_id"]=="478.l.31010" else PWT
    a=validate_totals(snapshot["ours"]["current_totals"],identity["league_id"])
    b=validate_totals(snapshot["opponent"]["current_totals"],identity["league_id"])
    leaders=snapshot.get("category_leaders")
    if not isinstance(leaders,dict) or set(leaders)!=set(cats) or any(v not in OUTCOMES for v in leaders.values()):
        raise ValueError("explicit provider outcome for every scoring category required")
    data={};discrepancies=[]
    for cat in cats:
        computed,av,bv,m=compare_category(a,b,cat)
        lead=leaders[cat]
        if computed!=lead:
            if cat not in RATIOS and lead!="unknown":
                raise ValueError("official counting category conflicts with final totals")
            discrepancies.append({"category":cat,"computed":computed,"provider_attested":lead})
        data[cat]={"leader":lead,"ours":av,"opponent":bv,"signed_margin":m}
    score=count_score(leaders.values())
    return {"categories":data,"score":score,"matchup_outcome":overall(score),"provider_ratio_or_unknown_discrepancies":discrepancies}


def record_outcome(ledger,final_file,final_confirmed=False,supersedes=None,clock=None):
    clock=clock or utcnow;now=timestamp(clock())
    if final_confirmed is not True:raise ValueError("explicit final provider result verification required")
    final_file=private_path(final_file)
    if final_file==private_path(ledger):raise ValueError("ledger must not overwrite final input")
    raw=final_file.read_bytes();s=json.loads(raw);identity,key=match_identity(s)
    observed=timestamp(s["captured_at_utc"])
    with closing(connect(ledger,True)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        records=list(db.execute("SELECT * FROM forecasts WHERE match_key=?",(key,)))
        if not records:raise ValueError("no prospective forecast exists for final matchup")
        for r in records:
            p=read_payload(r,"forecast_id")
            if p["identity"]!=identity or not timestamp(p["issued_utc"])<timestamp(p["end_utc"])<=observed<=now:
                raise ValueError("outcome orientation or chronology mismatch")
        data=verified_final(s,identity)
        prior=db.execute("SELECT * FROM outcomes WHERE match_key=? ORDER BY observed_utc DESC LIMIT 1",(key,)).fetchone()
        if prior:
            prev=read_payload(prior,"outcome_id")
            if prev["evidence"]["private/final.json"]==digest(raw):
                return {"status":"ALREADY_ARCHIVED","outcome_id":prior["outcome_id"]}
            if (supersedes!=prior["outcome_id"] or observed<=timestamp(prev["observed_utc"])
                    or now<timestamp(prev["recorded_utc"])):
                raise ValueError("conflicting outcome; explicit latest supersedes ID and newer capture required")
        elif supersedes is not None:raise ValueError("no previous outcome to supersede")
        refs=save_evidence(db,{"private/final.json":raw})
        payload={"schema_version":VERSION,"kind":"outcome","match_key":key,"identity":identity,
                 "observed_utc":observed.isoformat(),"recorded_utc":now.isoformat(),"supersedes":supersedes,
                 "evidence":refs,"actual":data,"provider_user_attested":True}
        data_raw=canonical(payload);oid=digest(data_raw)
        db.execute("INSERT INTO outcomes VALUES (?,?,?,?,?,?)",(oid,key,observed.isoformat(),now.isoformat(),supersedes,data_raw))
        return {"status":"ARCHIVED","outcome_id":oid}


def numeric_summary(examples):
    # Each tuple is (actual, distribution); no cross-category unit mixing.
    values=[(a,d) for a,d in examples if a is not None and d.get("median") is not None]
    if not values:return {"n":0,"mae":None,"rmse":None,"bias":None,"p10_p90_coverage":None,"interval_n":0}
    e=[d["median"]-a for a,d in values]
    inside=[d["p10"]<=a<=d["p90"] for a,d in values if d.get("p10") is not None and d.get("p90") is not None]
    return {"n":len(e),"mae":mean(abs(x) for x in e),"rmse":math.sqrt(mean(x*x for x in e)),
            "bias":mean(e),"p10_p90_coverage":mean(inside) if inside else None,"interval_n":len(inside)}


def calibration_bins(examples):
    bins=[[] for _ in range(5)]
    for f,actual,_ in examples:
        p=f["ours"];bins[min(4,int(p*5))].append((p,actual=="ours"))
    return [{"lower":i/5,"upper":(i+1)/5,"n":len(b),"mean_forecast":mean(x[0] for x in b) if b else None,
             "observed_win_rate":mean(x[1] for x in b) if b else None} for i,b in enumerate(bins)]


def classification(examples):
    usable=[];unknown_actual=unknown_prediction=0
    for f,a,b in examples:
        if set(f)!=set(OUTCOMES) or any(not isinstance(v,(int,float)) or isinstance(v,bool) or not math.isfinite(v) or not 0<=v<=1 for v in f.values()) or abs(sum(f.values())-1)>1e-9:
            raise ValueError("invalid archived outcome frequencies")
        if a not in SCORED:unknown_actual+=1;continue
        if f["unknown"]>1e-12:unknown_prediction+=1;continue
        usable.append((f,a,b))
    def brier(f,a):return sum((f[k]-(k==a))**2 for k in SCORED)
    bs=[brier(f,a) for f,a,_ in usable]
    p=[f[a] for f,a,_ in usable]
    modes=[]
    for f,a,_ in usable:
        best=max(f[k] for k in SCORED);w=[k for k in SCORED if abs(f[k]-best)<1e-12]
        if len(w)==1:modes.append(w[0]==a)
    paired=[(brier(f,a),brier({k:float(k==b) for k in SCORED},a)) for f,a,b in usable if b in SCORED]
    return {"n":len(usable),"unknown_actual":unknown_actual,"unknown_prediction":unknown_prediction,
            "modal_decisions":len(modes),"modal_accuracy":mean(modes) if modes else None,
            "brier_multiclass":mean(bs) if bs else None,
            "log_loss":mean(-math.log(max(x,1e-15)) for x in p) if p else None,
            "log_loss_clipped_n":sum(x<1e-15 for x in p),
            "paired_baseline_n":len(paired),"paired_model_brier":mean(x[0] for x in paired) if paired else None,
            "paired_current_leader_brier":mean(x[1] for x in paired) if paired else None,
            "ours_win_reliability":calibration_bins(usable)}


def evaluate_group(records):
    all_match=[];cats=defaultdict(list);pending=0;ratio_discrepancies=0;defined_finals=0
    for p,o in records:
        if o is None:pending+=1;continue
        f=p["forecast"];a=o["actual"]
        defined_finals+=1
        ratio_discrepancies+=len(a["provider_ratio_or_unknown_discrepancies"])
        all_match.append((f["matchup_simulation_frequency"],a["matchup_outcome"],overall(f["current_score"])))
        for c in f["categories"]:
            actual=a["categories"][c["category"]]
            cats[c["category"]].append((c,actual))
    cm=classification(all_match)
    result={"distinct_matchups":len(records),"finalized_matchups":defined_finals,"pending_matchups":pending,
            "matchup_outcomes":cm,"sample_status":"review_sample_available" if cm["n"]>=MIN_REVIEW_MATCHUPS else "insufficient_for_calibration_review",
            "provider_ratio_or_unknown_discrepancies":ratio_discrepancies,"categories":{}}
    for k,ex in cats.items():
        result["categories"][k]={"outcomes":classification([(c["simulation_frequency"],a["leader"],c["current"]["leader"]) for c,a in ex]),
                                 "ours":numeric_summary([(a["ours"],c["simulated_ours"]) for c,a in ex]),
                                 "opponent":numeric_summary([(a["opponent"],c["simulated_opponent"]) for c,a in ex]),
                                 "signed_margin":numeric_summary([(a["signed_margin"],c["simulated_signed_margin"]) for c,a in ex])}
    return result


def lead_bucket(p):
    lead=(timestamp(p["end_utc"])-timestamp(p["issued_utc"])).total_seconds()/3600
    return "24h_or_more" if lead>=24 else "6_to_24h" if lead>=6 else "under_6h"


def evaluate(ledger):
    groups=defaultdict(dict);buckets=defaultdict(dict);verified=set()
    with closing(connect(ledger)) as db:
        forecasts=[];latest={}
        for row in db.execute("SELECT * FROM forecasts ORDER BY issued_utc,forecast_id"):
            p=read_payload(row,"forecast_id");forecasts.append(p)
            for h in p["evidence"].values():
                if h not in verified:blob_bytes(db,h);verified.add(h)
        for row in db.execute("SELECT * FROM outcomes ORDER BY observed_utc,outcome_id"):
            o=read_payload(row,"outcome_id")
            for h in o["evidence"].values():
                if h not in verified:blob_bytes(db,h);verified.add(h)
            prev=latest.get(o["match_key"])
            if o["supersedes"]!=(prev[0] if prev else None):raise ValueError("broken outcome revision chain")
            latest[o["match_key"]]=(row["outcome_id"],o)
        for p in forecasts:
            key=(p["identity"]["league_id"],p["model_id"])
            match=p["match_key"];o=latest.get(match,(None,None))[1]
            if o and (o["identity"]!=p["identity"] or timestamp(o["observed_utc"])<timestamp(p["end_utc"])):
                raise ValueError("stored outcome orientation or chronology mismatch")
            pair=(p,o)
            # Earliest record per match/model, never choose based on outcome.
            groups[key].setdefault(match,pair)
            buckets[(*key,lead_bucket(p))].setdefault(match,pair)
    return {"schema_version":VERSION,"private":True,"source_status":"local_prospective_user_attested",
            "forecast_records":len(forecasts),"finalized_distinct_matchups":len(latest),
            "primary_groups":[{"league_id":k[0],"model_id":k[1],**evaluate_group(list(v.values()))} for k,v in sorted(groups.items())],
            "lead_time_groups":[{"league_id":k[0],"model_id":k[1],"lead_time_bucket":k[2],
                                 **evaluate_group(list(v.values()))} for k,v in sorted(buckets.items())],
            "limitations":LIMITATIONS}


def export_forecast(ledger,forecast_id,out_dir):
    import shutil
    dest=private_path(out_dir)
    if dest.exists() or dest==private_path(ledger):
        raise ValueError("forecast export needs a new private directory")
    dest.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    tmp=Path(tempfile.mkdtemp(prefix=".forecast-",dir=dest.parent))
    try:
        with closing(connect(ledger)) as db:
            row=db.execute("SELECT * FROM forecasts WHERE forecast_id=?",(forecast_id,)).fetchone()
            if not row:raise ValueError("forecast not found")
            p=read_payload(row,"forecast_id")
            for name,h in p["evidence"].items():
                target=(tmp/name).resolve()
                if not target.is_relative_to(tmp.resolve()) or target==tmp:
                    raise ValueError("invalid evidence path")
                target.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
                target.write_bytes(blob_bytes(db,h));target.chmod(0o600)
            write_private(tmp/"forecast.json",p)
        if dest.exists():raise ValueError("export destination appeared during operation")
        tmp.rename(dest)
    finally:
        if tmp.exists():shutil.rmtree(tmp)
    return {"status":"EXPORTED","forecast_id":forecast_id}


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    sub=ap.add_subparsers(dest="command",required=True)
    f=sub.add_parser("forecast");f.add_argument("--ledger",type=Path,required=True)
    f.add_argument("--certified-dir",type=Path,required=True);f.add_argument("--target-date",type=date.fromisoformat,required=True)
    f.add_argument("--rosters",type=Path,required=True);f.add_argument("--matchup",type=Path,required=True)
    f.add_argument("--matchup-end-utc",required=True);f.add_argument("--end-verified",action="store_true")
    f.add_argument("--crosswalk",type=Path);f.add_argument("--trials",type=int,default=5000)
    f.add_argument("--seed",type=int,default=42);f.add_argument("--recent-weight",type=float,default=.5)
    o=sub.add_parser("outcome");o.add_argument("--ledger",type=Path,required=True)
    o.add_argument("--final",type=Path,required=True);o.add_argument("--final-confirmed",action="store_true")
    o.add_argument("--supersedes")
    e=sub.add_parser("evaluate");e.add_argument("--ledger",type=Path,required=True);e.add_argument("--out",type=Path,required=True)
    x=sub.add_parser("export");x.add_argument("--ledger",type=Path,required=True);x.add_argument("--forecast-id",required=True)
    x.add_argument("--out-dir",type=Path,required=True)
    a=ap.parse_args()
    try:
        if a.command=="forecast":
            if private_path(a.ledger) in {p.resolve() for p in (a.rosters,a.matchup,a.crosswalk) if p is not None}:
                raise ValueError("ledger must not overwrite private input")
            result=record_forecast(a.ledger,a.certified_dir,a.target_date,a.rosters,a.matchup,a.matchup_end_utc,a.end_verified,
                                   a.crosswalk,a.trials,a.seed,a.recent_weight)
        elif a.command=="outcome":
            if private_path(a.ledger)==a.final.resolve():raise ValueError("ledger must not overwrite input")
            result=record_outcome(a.ledger,a.final,a.final_confirmed,a.supersedes)
        elif a.command=="export":
            result=export_forecast(a.ledger,a.forecast_id,a.out_dir)
        else:
            out=private_path(a.out)
            if out==private_path(a.ledger):raise ValueError("report must not overwrite ledger")
            report=evaluate(a.ledger);write_private(out,report)
            result={"status":"EVALUATED","forecast_records":report["forecast_records"],
                    "finalized_matchups":report["finalized_distinct_matchups"]}
        print(json.dumps(result))
    except (OSError,ValueError,KeyError,TypeError,AttributeError,sqlite3.Error) as exc:
        raise SystemExit("Accuracy operation blocked; inspect private inputs/ledger: "+str(exc)) from None


if __name__=="__main__":main()
