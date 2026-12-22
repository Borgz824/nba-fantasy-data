#!/usr/bin/env python3
"""Descriptive player performance profiles, using confirmed ESPN appearances.

No future playing-time, injury, schedule, roster transaction or win forecast claims.
"""
import argparse
import json
import math
from datetime import date
from pathlib import Path
from statistics import mean, median, pstdev

from bridge import build, load_stats, METRICS
from collect import atomic_json, integer, sha256, timestamp, utcnow, UNKNOWN_MINUTE_MARKERS
from identity_engine import IdentityIndex, load_crosswalk, normalize_team
from matchup_engine import NETMON, PWT, RATIOS, LOWER
from quality_gate import verify_ready

SCHEMA_VERSION = 1
COUNT_CATS = tuple(dict.fromkeys(c for c in (*NETMON, *PWT) if c not in RATIOS))
WINDOWS = {"last5": 5, "last10": 10, "last20": 20}
CONSISTENCY = ("minutes", *COUNT_CATS)
MIN_GAMES = 5
ROLE_DELTA_MINUTES = 3.0


def minutes_played(value):
    if isinstance(value, bool) or value is None:
        raise ValueError("invalid minutes")
    parts = str(value).split(":")
    if len(parts) == 2:
        mins, secs = map(integer, parts)
        if secs >= 60:
            raise ValueError("invalid seconds")
        return mins + secs / 60
    if len(parts) != 1:
        raise ValueError("invalid minutes")
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError("invalid minutes")
    return value


def prepare(rows, as_of):
    """Validate rows and separate unknown participation; never impute zero."""
    cutoff = timestamp(as_of)
    confirmed = []
    unknown = future = 0
    seen = set()
    for raw in rows:
        start = timestamp(raw["game_date_utc"])
        if start > cutoff:
            future += 1
            continue
        aid = str(raw.get("athlete_id") or "").strip()
        gid = str(raw.get("game_id") or "").strip()
        team = normalize_team(raw.get("team"))
        if not aid or not gid or not team or (aid, gid) in seen:
            raise ValueError("missing or duplicate player/game/team identity")
        seen.add((aid, gid))
        n = {k: integer(raw[k]) for k in METRICS}
        if (n["fgm"] > n["fga"] or n["ftm"] > n["fta"] or n["3pm"] > n["3pa"]
                or n["3pm"] > n["fgm"] or n["3pa"] > n["fga"]
                or n["oreb"] + n["dreb"] != n["reb"]
                or 2*n["fgm"] + n["3pm"] + n["ftm"] != n["pts"]):
            raise ValueError(f"inconsistent counting totals for athlete {aid}, game {gid}")
        if str(raw.get("minutes")) in UNKNOWN_MINUTE_MARKERS:
            if any(n.values()):
                raise ValueError("unknown minutes with nonzero counting statistics")
            unknown += 1
            continue
        mins = minutes_played(raw.get("minutes"))
        confirmed.append({**raw, **n, "athlete_id": aid, "game_id": gid,
                          "team": team, "minutes": mins})
    index = IdentityIndex(confirmed)
    if index.invalid:
        raise ValueError("invalid or conflicting ESPN player history")
    return confirmed, index, {"input_rows": len(rows), "confirmed_rows": len(confirmed),
                              "unknown_participation_excluded": unknown,
                              "rows_after_cutoff_excluded": future}


def summarize(rows, min_games=MIN_GAMES):
    n = len(rows)
    if not n:
        return None
    totals = {k: sum(r[k] for r in rows) for k in METRICS}
    minutes = sum(r["minutes"] for r in rows)
    pg = {k: v/n for k,v in totals.items()}
    pg["minutes"] = minutes/n
    ratios = {k: totals[m]/totals[a] if totals[a] else None for k,(m,a) in RATIOS.items()}
    variation = {}
    for k in CONSISTENCY:
        values = [r[k] for r in rows]
        # One observation tells us nothing about variability.
        variation[k] = {"median": median(values), "stddev": pstdev(values) if n >= 2 else None,
                        "min": min(values), "max": max(values)}
    return {"games": n, "sample_quality": "sufficient" if n >= min_games else "limited",
            "first_game_utc": timestamp(rows[0]["game_date_utc"]).isoformat(),
            "last_game_utc": timestamp(rows[-1]["game_date_utc"]).isoformat(),
            "totals": {**totals, "minutes": minutes}, "per_game": pg, "ratios": ratios,
            "per36": {k: totals[k]*36/minutes if minutes else None for k in COUNT_CATS},
            "variation": variation}


def compare(recent, prior, min_games=MIN_GAMES):
    if not recent or not prior or min(recent["games"], prior["games"]) < min_games:
        return {"status": "insufficient_sample", "recent_games": recent["games"] if recent else 0,
                "prior_games": prior["games"] if prior else 0, "per_game_delta": None,
                "ratio_delta": None, "minutes_signal": "insufficient_sample"}
    delta = {k: recent["per_game"][k]-prior["per_game"][k] for k in recent["per_game"]}
    ratios = {k: recent["ratios"][k]-prior["ratios"][k]
              if recent["ratios"][k] is not None and prior["ratios"][k] is not None else None
              for k in RATIOS}
    change = delta["minutes"]
    signal = "increasing" if change >= ROLE_DELTA_MINUTES else (
        "decreasing" if change <= -ROLE_DELTA_MINUTES else "stable")
    return {"status": "observed_comparison", "recent_games": recent["games"],
            "prior_games": prior["games"], "per_game_delta": delta,
            "ratio_delta": ratios, "minutes_signal": signal}


def team_stints(rows):
    """Contiguous observed team stints, not transactions or inferred trade dates."""
    stints = []
    for row in rows:
        if not stints or stints[-1][-1]["team"] != row["team"]:
            stints.append([])
        stints[-1].append(row)
    return stints


def category_impact(profiles, window, min_games):
    """Population-relative observed category impacts, not league roster rankings."""
    eligible = {aid: p["windows"][window] for aid,p in profiles.items()
                if p["windows"][window]["games"] >= min_games}
    reference = {}
    for cat,(m,a) in RATIOS.items():
        attempts = sum(s["totals"][a] for s in eligible.values())
        reference[cat] = sum(s["totals"][m] for s in eligible.values())/attempts if attempts else None
    raw = {}
    for aid,s in eligible.items():
        effects = {k: s["per_game"][k]*(-1 if k in LOWER else 1) for k in COUNT_CATS}
        # Excess makes per appearance versus the pooled shooting baseline.
        # A zero-attempt player has zero shooting impact, not a 0% shooting rate.
        effects.update({k: s["per_game"][m]-ref*s["per_game"][a] if ref is not None else None
                        for k,(m,a) in RATIOS.items() for ref in [reference[k]]})
        raw[aid] = effects
    distribution = {}
    for k in (*COUNT_CATS, *RATIOS):
        values = [r[k] for r in raw.values() if r[k] is not None]
        distribution[k] = {"mean": mean(values) if values else None,
                           "stddev": pstdev(values) if len(values) >= 2 else None}
    for aid,p in profiles.items():
        effects = raw.get(aid)
        z = {}
        for cat,d in distribution.items():
            z[cat] = (effects[cat]-d["mean"])/d["stddev"] if (
                effects is not None and effects[cat] is not None and d["stddev"] and d["stddev"] > 1e-12
            ) else None
        p["category_impact"][window] = {"cohort_eligible": aid in eligible, "raw_effect": effects,
                                        "z_score": z}
    return {"eligible_players": len(eligible), "pooled_shooting_ratios": reference,
            "distribution": distribution}


def analyze(rows, as_of, min_games=MIN_GAMES):
    if not isinstance(min_games,int) or isinstance(min_games,bool) or not 2 <= min_games <= 5:
        raise ValueError("min_games must be an integer from 2 to 5")
    cutoff = timestamp(as_of)
    confirmed,index,counts = prepare(rows, cutoff)
    profiles = {}
    for aid,records in sorted(index.by_id.items()):
        windows = {"season": summarize(records,min_games)}
        windows.update({k:summarize(records[-n:],min_games) for k,n in WINDOWS.items()})
        stints = team_stints(records)
        latest = summarize(stints[-1],min_games)
        prior = summarize(stints[-2],min_games) if len(stints)>1 else None
        recent = windows["last5"]
        previous = summarize(records[-10:-5],min_games)
        # Require full nonoverlapping five-game samples for the recent-form label.
        trend = compare(recent,previous,5)
        trend["crosses_team_change"] = len({r["team"] for r in records[-10:]})>1
        last = timestamp(records[-1]["game_date_utc"])
        profiles[aid] = {"espn_athlete_id": aid, "player": records[-1]["player"],
                         "latest_observed_team": records[-1]["team"],
                         "historical_teams": sorted({r["team"] for r in records}),
                         "days_since_last_observed_game": (cutoff-last).total_seconds()/86400,
                         "windows": windows, "recent_form": trend,
                         "team_context": {"observed_stints": len(stints), "latest_stint": latest,
                                          "prior_team": stints[-2][-1]["team"] if prior else None,
                                          "prior_stint": prior,
                                          "comparison": compare(latest,prior,min_games)},
                         "category_impact": {}}
    benchmarks = {window:category_impact(profiles,window,min_games) for window in ("season","last10")}
    report = {"schema_version": SCHEMA_VERSION, "as_of_utc": cutoff.isoformat(),
              "source_status": "exploratory_unverified", "source_counts": counts,
              "player_count": len(profiles), "min_games_for_cohort": min_games,
              "latest_game_utc": max((p["windows"]["season"]["last_game_utc"] for p in profiles.values()),default=None),
              "category_sets": {"NETMON": list(NETMON), "PWT": list(PWT)},
              "benchmarks": benchmarks, "players": profiles,
              "limitations": [
                  "Observed appearances only; inactivity and minutes changes do not establish injury, depth chart, or availability.",
                  "Windows count appearances, not team schedule days; last5 versus preceding5 does not overlap.",
                  "Per36 is descriptive, not expected production; small samples flagged.",
                  "Ratios use total makes/attempts; zero attempts produce null rates and zero raw volume impact when a baseline exists.",
                  "Z scores describe the eligible ESPN player population, not a league/replacement pool; turnovers are reversed.",
                  "Game-start cutoff is not point-in-time data availability. Corrected season snapshots cannot certify historical backtests.",
                  "No forecast, Yahoo move, or Flaim synchronization."]}
    return report, confirmed


def attach_rosters(report, confirmed, leagues, crosswalk=None):
    """Private views link by ESPN ID only after conservative Yahoo resolution."""
    joined,issues = build(confirmed,leagues,crosswalk)
    views = {}
    for lid,rows in joined.items():
        source = {str(p.get("playerId")):p for l in leagues if l["league_id"]==lid for p in l["players"]}
        views[lid] = []
        for p in rows:
            athlete = p["espn_athlete_id"]
            profile = report["players"].get(athlete)
            views[lid].append({k:p[k] for k in ("player","team","slot","yahoo_player_id",
                                                "espn_athlete_id","match_status","identity_method","identity_warning")})
            views[lid][-1].update({"injury_status_snapshot": source.get(str(p["yahoo_player_id"]),{}).get("status"),
                                   "profile": profile})
    return {"schema_version": SCHEMA_VERSION, "private": True, "as_of_utc": report["as_of_utc"],
            "source_status": report["source_status"], "source_counts": report["source_counts"],
            "target_nba_date": report.get("target_nba_date"), "benchmarks": report["benchmarks"],
            "category_sets": report["category_sets"], "leagues": views, "identity_issues": issues,
            "limitations": report["limitations"] + ["Roster status must be independently refreshed; historical roster membership is not inferred."]}


def certified_report(directory, target_date, now=None):
    directory=Path(directory)
    manifest=verify_ready(directory,target_date,now=now)
    store=json.loads((directory/"store_validation.json").read_text())
    db=directory/"nba_store.sqlite3"
    expected_import=sha256(directory/"coverage.json")
    if (store.get("status") not in ("IMPORTED","ALREADY_IMPORTED") or
            store.get("target_nba_date")!=target_date.isoformat() or
            store.get("import_id")!=expected_import or store.get("public_nba_data_only") is not True or
            sha256(db)!=store.get("database_sha256")):
        raise ValueError("SQLite export does not match certified manifest")
    rows=load_stats(db)
    if sha256(db)!=store["database_sha256"]:
        raise ValueError("database changed during performance ingestion")
    report,_=analyze(rows,manifest["generated_utc"])
    counts=report["source_counts"]
    if (counts["confirmed_rows"]!=manifest["player_game_rows"] or
            counts["unknown_participation_excluded"] or counts["rows_after_cutoff_excluded"]):
        raise ValueError("performance inputs do not reconcile to certified appearances")
    report.update({"source_status":"certified_post_game", "target_nba_date":target_date.isoformat(),
                   "source_manifest_sha256":expected_import, "source_database_sha256":store["database_sha256"],
                   "unverified_participation_in_source":manifest["unverified_participation_rows"]})
    return report


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    mode=ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--certified-dir",type=Path)
    mode.add_argument("--stats",type=Path)
    ap.add_argument("--target-date",type=date.fromisoformat)
    ap.add_argument("--as-of",help="Timezone-aware game-start cutoff; exploratory mode only")
    ap.add_argument("--rosters",type=Path)
    ap.add_argument("--crosswalk",type=Path)
    ap.add_argument("--out",type=Path)
    a=ap.parse_args()
    if a.rosters and a.out:
        resolved=a.out.resolve()
        if any(part in ("output","collector-cache") for part in resolved.parts):
            ap.error("private roster report must not be placed in public release/cache directories")
        if any(resolved==p.resolve() for p in (a.rosters,a.crosswalk,a.stats) if p is not None):
            ap.error("output must not overwrite any input")
    if a.certified_dir:
        if not a.target_date or a.as_of or (a.crosswalk and not a.rosters):
            ap.error("certified mode requires target-date; no as-of override; crosswalk needs rosters")
        if a.rosters:
            if not a.out or "private" not in a.out.resolve().parts:
                ap.error("certified roster report requires --out under private/")
            # Never write a private view into the public release, including nested private dirs.
            if a.out.resolve().is_relative_to(a.certified_dir.resolve()):
                ap.error("private roster output must be outside the certified artifact directory")
            dest=a.out
            report=certified_report(a.certified_dir,a.target_date)
            db=a.certified_dir/"nba_store.sqlite3"
            rows=load_stats(db)
            if sha256(db)!=report["source_database_sha256"]:
                raise ValueError("database changed during roster view generation")
            confirmed,_,_=prepare(rows,report["as_of_utc"])
            report=attach_rosters(report,confirmed,json.loads(a.rosters.read_text())["leagues"],load_crosswalk(a.crosswalk))
        else:
            if a.out:
                ap.error("public certified report has a fixed output filename")
            dest=a.certified_dir/"player_performance.json"
            report_path=a.certified_dir/"performance_validation.json"
            report_path.unlink(missing_ok=True)
            report=certified_report(a.certified_dir,a.target_date)
    else:
        if a.target_date or not a.out or (a.crosswalk and not a.rosters):
            ap.error("exploratory mode needs --out; target-date is certified-mode only; crosswalk needs rosters")
        if a.rosters and "private" not in a.out.resolve().parts:
            ap.error("roster reports must be saved under a private/ directory")
        dest=a.out
        if dest.resolve()==a.stats.resolve():
            ap.error("output must not overwrite source statistics")
        report,rows=analyze(load_stats(a.stats),a.as_of or utcnow())
        if a.rosters:
            report=attach_rosters(report,rows,json.loads(a.rosters.read_text())["leagues"],load_crosswalk(a.crosswalk))
    if a.rosters:
        from identity_review import write_private
        write_private(dest,report)
    else:
        atomic_json(dest,report)
        if a.certified_dir:
            atomic_json(report_path,{"status":"READY","schema_version":SCHEMA_VERSION,
                        "target_nba_date":report["target_nba_date"],"player_count":report["player_count"],
                        "confirmed_rows":report["source_counts"]["confirmed_rows"],
                        "source_manifest_sha256":report["source_manifest_sha256"],
                        "source_database_sha256":report["source_database_sha256"],
                        "performance_sha256":sha256(dest)})
    print(json.dumps({"status":report["source_status"], "as_of_utc":report["as_of_utc"],
                      "players":report.get("player_count"), "identity_issues":len(report.get("identity_issues",[]))}))
    if report.get("identity_issues"):
        raise SystemExit("Some identities unresolved; inspect private report.")


if __name__=="__main__":
    main()
