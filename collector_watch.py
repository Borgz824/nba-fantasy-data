#!/usr/bin/env python3
"""Public NBA collector admission/receipt guard. No fantasy league data."""
import argparse
import csv
import hashlib
import json
import os
import re
import time
from collections import defaultdict
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from collect import (START, END, NBA_TZ, atomic_json, discover, fetch, game_status,
                     integer, nba_date, scoreboard_scores, sha256, timestamp, utcnow)
from quality_gate import verify_ready

WORKFLOW = ".github/workflows/collect.yml"
# The consumer's certification age limit is 12h. Refresh with a 2h buffer.
REFRESH_AFTER = timedelta(hours=10)
CERTIFIED_PREFIX = "nba-season-data-"
RECEIPT_PREFIX = "nba-collector-receipt-"
RELEASE_FILES = {"coverage.json", "games.csv", "player_game_logs.csv", "unverified_participation.csv",
                 "nba_store.sqlite3", "store_validation.json", "player_performance.json",
                 "performance_validation.json"}
FINAL_NAMES = {"STATUS_FINAL", "STATUS_FINAL_OVERTIME", "STATUS_FINAL_OT"}


def signature(rows):
    blob = json.dumps(sorted(rows, key=lambda g: g["id"]), sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(blob).hexdigest()


def result(status, target=None, rows=None, **extra):
    return {"status": status, "target_nba_date": target.isoformat() if target else None,
            "games": rows or [], **extra}


def status_for_watch(game, now):
    state = game_status(game)
    if state == "final":
        # Do not let contradictory completed/state flags or a future tip count.
        kind = game["status"]["type"]
        if (kind.get("name") not in FINAL_NAMES or kind.get("state") != "post"
                or timestamp(game["date"]) > now):
            raise ValueError("contradictory final scoreboard status")
    if state == "unknown":
        raise ValueError("unknown scoreboard status")
    return state


def inspect_slate(games, now):
    """Inspect a recent, explicitly fetched ESPN schedule; never certify data."""
    now = timestamp(now)
    today = now.astimezone(NBA_TZ).date()
    lo = today - timedelta(days=3)
    by_day = defaultdict(list)
    started = set()
    ids = set()
    for game in games.values():
        gid = str(game["id"])
        day = nba_date(game)
        when = timestamp(game["date"])
        if not gid.isdigit() or gid in ids or not lo <= day <= today:
            raise ValueError("invalid or duplicate recent schedule identity")
        ids.add(gid)
        state = status_for_watch(game, now)
        by_day[day].append((game, state))
        if when <= now:
            started.add(day)
    if not started:
        return result("WAIT_NO_STARTED_SLATE")
    target = max(started)
    entries = by_day[target]
    seen_teams = set()
    rows = []
    for game, state in entries:
        competition = game.get("competitions", [])
        if len(competition) != 1 or len(competition[0].get("competitors", [])) != 2:
            raise ValueError("invalid scoreboard team coverage")
        teams = [entry.get("team", {}).get("abbreviation")
                 for entry in competition[0]["competitors"]]
        if (any(not isinstance(t, str) or not t for t in teams)
                or len(set(teams)) != 2 or seen_teams.intersection(teams)):
            raise ValueError("invalid or duplicate scoreboard team")
        seen_teams.update(teams)
        rows.append({"id": str(game["id"]), "scheduled": timestamp(game["date"]).isoformat(),
                     "status": state, "name": game.get("name", ""),
                     "scores": scoreboard_scores(game) if state == "final" else {}})
    counts = {state: sum(r["status"] == state for r in rows)
              for state in ("final", "pending", "excluded")}
    if counts["pending"] or not counts["final"]:
        return result("WAIT_SLATE" if counts["pending"] else "WAIT_NO_FINAL_GAMES",
                      target, rows, counts=counts)
    return result("SLATE_COMPLETE", target, rows, counts=counts, fingerprint=signature(rows))


def recent_slate(now=None, fetcher=fetch, pause=time.sleep, clock=utcnow):
    start = timestamp(now if now is not None else clock())
    today = start.astimezone(NBA_TZ).date()
    lo, hi = max(START, today - timedelta(days=3)), min(END, today)
    if lo > hi or today > END:
        return result("WAIT_OUTSIDE_SEASON")
    games = discover(lo, hi, fetcher, pause)
    observed = timestamp(now if now is not None else clock())
    if observed < start or observed.astimezone(NBA_TZ).date() != today:
        raise ValueError("clock/date changed during scoreboard scan; recheck")
    checked = inspect_slate(games, observed)
    checked.update({"window_from": lo.isoformat(), "window_to": hi.isoformat(),
                    "observed_utc": observed.isoformat(), "source": "ESPN scoreboard (unofficial)"})
    return checked


def receipt_name(q):
    return RECEIPT_PREFIX + q["target_nba_date"] + "-" + q["fingerprint"]


def github_reader(repository, token):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or not token:
        raise ValueError("GitHub Actions read inventory is unavailable")
    root = "https://api.github.com/repos/" + repository + "/"

    def read(path, params=None):
        if not re.fullmatch(r"actions/(?:artifacts|runs/[0-9]+(?:/artifacts)?)", path):
            raise ValueError("unexpected GitHub inventory path")
        url = root + path + ("?" + urlencode(params) if params else "")
        req = Request(url, headers={"Authorization": "Bearer " + token,
                                    "Accept": "application/vnd.github+json",
                                    "X-GitHub-Api-Version": "2022-11-28",
                                    "User-Agent": "nba-collector-watch/1"})
        with urlopen(req, timeout=20) as response:
            return json.load(response)
    return read


def artifact_list(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("artifacts"), list):
        raise ValueError("invalid GitHub artifact inventory")
    rows = payload["artifacts"]
    if payload.get("total_count") != len(rows):
        raise ValueError("incomplete GitHub artifact inventory")
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError("invalid artifact record")
    return rows


def identity(artifact, run_id, sha, repo_id):
    w = artifact.get("workflow_run") or {}
    return (w.get("id") == run_id and w.get("head_sha") == sha
            and w.get("head_branch") == "main" and w.get("repository_id") == repo_id
            and w.get("head_repository_id") == repo_id)


def live_artifact(a, began, now):
    # Missing/invalid evidence never suppresses collection.
    try:
        return (a.get("expired") is False and type(a.get("id")) is int
                and a["id"] > 0 and type(a.get("size_in_bytes")) is int
                and a["size_in_bytes"] > 0 and began <= timestamp(a["created_at"]) <= now
                and timestamp(a["expires_at"]) > now)
    except (KeyError, TypeError, ValueError):
        return False


def prior_certified(q, sha, repo_id, read, now):
    """Find a real recent successful same-main run with both artifacts.
    The immutable receipt name binds the exact slate fingerprint. It is only a
    scheduling optimization, not a consumer-side authorization or data cache.
    """
    now = timestamp(now)
    name = receipt_name(q)
    markers = artifact_list(read("actions/artifacts", {"name": name, "per_page": 100}))
    for marker in markers:
        if marker.get("name") != name or not live_artifact(marker, now - REFRESH_AFTER, now):
            continue
        run_id = (marker.get("workflow_run") or {}).get("id")
        if type(run_id) is not int or not identity(marker, run_id, sha, repo_id):
            continue
        run = read(f"actions/runs/{run_id}")
        if not isinstance(run, dict):
            raise ValueError("invalid workflow run inventory")
        if (run.get("id") != run_id or run.get("name") != "NBA ESPN Collector"
                or run.get("path") != WORKFLOW or run.get("head_branch") != "main"
                or run.get("head_sha") != sha or run.get("event") not in ("schedule", "workflow_dispatch")
                or run.get("status") != "completed" or run.get("conclusion") != "success"
                or (run.get("repository") or {}).get("id") != repo_id
                or (run.get("head_repository") or {}).get("id") != repo_id):
            continue
        try:
            began = timestamp(run["run_started_at"])
            run_number = run["run_number"]
            if type(run_number) is not int or not now - REFRESH_AFTER <= began <= now:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        if not live_artifact(marker, began, now):
            continue
        artifacts = artifact_list(read(f"actions/runs/{run_id}/artifacts", {"per_page": 100}))
        data = [a for a in artifacts
                if a.get("name") == CERTIFIED_PREFIX + str(run_number)
                and identity(a, run_id, sha, repo_id) and live_artifact(a, began, now)
                and timestamp(a["created_at"]) <= timestamp(marker["created_at"])]
        matching = [a for a in artifacts if a.get("id") == marker["id"] and a.get("name") == name
                    and identity(a, run_id, sha, repo_id) and live_artifact(a, began, now)]
        if len(data) == len(matching) == 1:
            return {"run_id": run_id, "artifact_id": data[0]["id"],
                    "receipt_id": marker["id"], "run_started_utc": began.isoformat()}
    return None


def schedule_decision(q, sha, repo_id, read, now):
    if q["status"] != "SLATE_COMPLETE":
        return q
    prior = prior_certified(q, sha, repo_id, read, now)
    return {**q, "status": "WAIT_ALREADY_CERTIFIED" if prior else "COLLECT_REQUIRED",
            **({"prior": prior} if prior else {})}


def archive_slate(directory, target):
    """Reconstruct exact published slate, including validated final team points."""
    points = defaultdict(lambda: defaultdict(int))
    with (directory / "player_game_logs.csv").open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            points[row["game_id"]][row["team"]] += integer(row["pts"])
    # Unverified-participation rows are explicitly zero-stat and do not
    # contribute to points; their validation remains in quality_gate.
    with (directory / "games.csv").open(newline="", encoding="utf-8") as f:
        return [{"id": g["game_id"], "scheduled": timestamp(g["date_utc"]).isoformat(),
                 "status": g["status"], "name": g["name"],
                 "scores": dict(points[g["game_id"]]) if g["status"] == "final" else {}}
                for g in csv.DictReader(f) if g["nba_date"] == target.isoformat()]


def prepare_receipt(q, directory, now, sha, run_id, current):
    """Called after full quality/store/performance gates, before data upload.
    Any change of target, status, game ID, time, or final totals blocks upload.
    """
    from datetime import date
    now = timestamp(now)
    if q["status"] != "COLLECT_REQUIRED":
        raise ValueError("no scheduled collector admission")
    target = date.fromisoformat(q["target_nba_date"])
    if (current["status"] != "SLATE_COMPLETE" or current["target_nba_date"] != q["target_nba_date"]
            or current["fingerprint"] != q["fingerprint"]):
        raise ValueError("latest slate changed since preflight; recheck on next poll")
    manifest = verify_ready(directory, target, now=now)
    if signature(q["games"]) != q["fingerprint"]:
        raise ValueError("invalid preflight fingerprint")
    if signature(archive_slate(directory, target)) != q["fingerprint"]:
        raise ValueError("full collector slate differs from preflight")
    if (timestamp(manifest["collection_started_utc"]) < timestamp(q["observed_utc"])
            or timestamp(manifest["generated_utc"]) > now):
        raise ValueError("collector chronology differs from preflight")
    # The existing consumer expects exactly eight public files; do not upload extras.
    files = sorted(directory.iterdir())
    if {p.name for p in files} != RELEASE_FILES or any(not p.is_file() or p.is_symlink() for p in files):
        raise ValueError("certified output does not contain exactly the required eight public files")
    hashes = {p.name: sha256(p) for p in files}
    store = json.loads((directory / "store_validation.json").read_text(encoding="utf-8"))
    performance = json.loads((directory / "performance_validation.json").read_text(encoding="utf-8"))
    report = json.loads((directory / "player_performance.json").read_text(encoding="utf-8"))
    if (store.get("status") not in ("IMPORTED", "ALREADY_IMPORTED")
            or store.get("target_nba_date") != target.isoformat()
            or store.get("public_nba_data_only") is not True
            or store.get("import_id") != hashes["coverage.json"]
            or store.get("database_sha256") != hashes["nba_store.sqlite3"]
            or performance.get("status") != "READY"
            or performance.get("target_nba_date") != target.isoformat()
            or performance.get("source_manifest_sha256") != hashes["coverage.json"]
            or performance.get("source_database_sha256") != hashes["nba_store.sqlite3"]
            or performance.get("performance_sha256") != hashes["player_performance.json"]
            or performance.get("confirmed_rows") != manifest["player_game_rows"]
            or report.get("source_status") != "certified_post_game"
            or report.get("target_nba_date") != target.isoformat()
            or report.get("source_manifest_sha256") != hashes["coverage.json"]
            or report.get("source_database_sha256") != hashes["nba_store.sqlite3"]):
        raise ValueError("derived store/performance evidence does not match certified inputs")
    return {"schema_version": 1, "target_nba_date": target.isoformat(),
            "fingerprint": q["fingerprint"], "source": manifest["source"],
            "generated_utc": manifest["generated_utc"], "head_sha": sha, "run_id": run_id,
            "files_sha256": hashes}


def write_output(fields):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for key, value in fields.items():
                print(f"{key}={value}", file=f)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("inspect")
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("receipt")
    p.add_argument("--watch", type=Path, required=True)
    p.add_argument("--certified-dir", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    sha = os.environ.get("GITHUB_SHA", "")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise SystemExit("Collector watch requires exact GitHub commit SHA")
    if os.environ.get("GITHUB_EVENT_NAME") != "schedule" or os.environ.get("GITHUB_REF_NAME") != "main":
        raise SystemExit("Collector watch is restricted to the scheduled main workflow")
    try:
        if a.command == "inspect":
            q = recent_slate()
            if q["status"] == "SLATE_COMPLETE":
                read = github_reader(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])
                q = schedule_decision(q, sha, int(os.environ["GITHUB_REPOSITORY_ID"]), read, utcnow())
            atomic_json(a.out, q)
            write_output({"status": q["status"], "collect": str(q["status"] == "COLLECT_REQUIRED").lower(),
                          "target_date": q["target_nba_date"] or ""})
            print(q["status"], q["target_nba_date"] or "")
        else:
            q = json.loads(a.watch.read_text(encoding="utf-8"))
            current = recent_slate()
            r = prepare_receipt(q, a.certified_dir, utcnow(), sha, int(os.environ["GITHUB_RUN_ID"]), current)
            atomic_json(a.out, r)
            write_output({"name": receipt_name(q)})
    except (KeyError, ValueError, OSError, TypeError, RuntimeError, AttributeError) as exc:
        # A transient source/inventory error retries on a later poll; no claim of readiness.
        raise SystemExit("COLLECTOR WATCH BLOCKED: " + str(exc)) from None


if __name__ == "__main__":
    main()
