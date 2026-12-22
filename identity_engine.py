"""Conservative, trade-aware public ESPN identities and a private Yahoo crosswalk.

No name-only match, inferred ID equivalence, or implicit verification of a
candidate. Reviewed entries are local/user-attested, not independently verified.
"""
import json
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

TEAM_ALIASES = {"NOP":"NO", "NYK":"NY", "SAS":"SA", "WAS":"WSH", "GSW":"GS",
                "UTA":"UTAH", "PHO":"PHX", "BRK":"BKN"}
NAME_ALIASES = {"bobby portis jr":"bobby portis", "jimmy butler iii":"jimmy butler"}


def normalize(s):
    # Preserve suffixes by default; explicit, reviewed aliases only.
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return NAME_ALIASES.get(s, s)


def normalize_team(s):
    s = str(s or "").strip().upper()
    return TEAM_ALIASES.get(s, s)


def parsed_date(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo is not None else None
    except (ValueError, TypeError):
        return None


def yahoo_key(league_id, player):
    """Yahoo IDs are season scoped. Reject a conflicting explicit player key."""
    scope = str(league_id).split(".")[0]
    pid = str(player.get("playerId") or "").strip()
    explicit = str(player.get("playerKey") or "").strip()
    if not scope.isdigit() or not pid.isdigit():
        return None
    key = f"{scope}.p.{pid}"
    if explicit and explicit != key:
        return None
    return key


def load_crosswalk(path=None):
    """Load private registry. Reject conflicting mappings in either direction."""
    if path is None:
        return {}
    return validate_crosswalk(json.loads(Path(path).read_text(encoding="utf-8")))


def validate_crosswalk(data):
    if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("entries"), list):
        raise ValueError("invalid private crosswalk schema")
    entries, reverse = {}, {}
    for entry in data["entries"]:
        if not isinstance(entry, dict):
            raise ValueError("invalid crosswalk entry")
        key, aid = entry.get("yahoo_player_key"), str(entry.get("espn_athlete_id") or "")
        reviewed_at = parsed_date(entry.get("reviewed_at"))
        if (not isinstance(key, str) or not re.fullmatch(r"\d+\.p\.\d+", key) or not aid.isdigit()
                or key in entries or not normalize(entry.get("reviewed_name"))
                or not str(entry.get("evidence") or "").strip() or reviewed_at is None):
            raise ValueError("invalid or duplicate reviewed mapping")
        scoped_id = (key.split(".")[0], aid)
        if scoped_id in reverse:
            raise ValueError("conflicting Yahoo IDs for the same ESPN athlete and season")
        entries[key] = {**entry, "espn_athlete_id": aid}
        reverse[scoped_id] = key
    return entries


class IdentityIndex:
    def __init__(self, stats):
        self.by_id = defaultdict(list)
        self.by_name = defaultdict(set)
        self.invalid = set()
        seen = set()
        for r in stats:
            aid = str(r.get("athlete_id") or "").strip()
            gid = str(r.get("game_id") or "").strip()
            name = normalize(r.get("player"))
            if not aid or not gid or not name:
                raise ValueError("ESPN row lacks stable athlete/game/name identity")
            if (aid, gid) in seen:
                self.invalid.add(aid)
            seen.add((aid, gid))
            self.by_id[aid].append(r)
            self.by_name[name].add(aid)
        for aid, records in self.by_id.items():
            # Source dates are needed to infer a latest observed team. Never sort
            # by game ID; a rescheduled game may have an older ID.
            if any(parsed_date(r.get("game_date_utc")) is None for r in records):
                self.invalid.add(aid)
            else:
                records.sort(key=lambda r: (parsed_date(r["game_date_utc"]), str(r["game_id"])))
                latest = parsed_date(records[-1]["game_date_utc"])
                if len({normalize_team(r.get("team")) for r in records
                        if parsed_date(r["game_date_utc"]) == latest}) > 1:
                    self.invalid.add(aid)

    def profile(self, aid):
        records = self.by_id[aid]
        dated = [r for r in records if parsed_date(r.get("game_date_utc")) is not None]
        last = max(dated, key=lambda r: parsed_date(r["game_date_utc"])) if dated else None
        return {"espn_athlete_id": aid, "names": sorted({str(r["player"]) for r in records}),
                "teams": sorted({normalize_team(r.get("team")) for r in records}),
                "latest_team": normalize_team(last.get("team")) if last else None,
                "last_game_utc": last.get("game_date_utc") if last else None,
                "game_count": len(records), "integrity_valid": aid not in self.invalid}

    def _result(self, status, candidates, match=None, method=None, warning=None):
        return {"status": status, "espn_athlete_id": match, "method": method,
                "warning": warning, "candidates": [self.profile(a) for a in sorted(candidates)],
                "games": self.by_id[match] if match else []}

    def resolve(self, league_id, player, crosswalk=None):
        crosswalk = crosswalk or {}
        name, team = normalize(player.get("name")), normalize_team(player.get("team"))
        candidates = set(self.by_name.get(name, set()))
        key = yahoo_key(league_id, player)
        if key is None:
            # Preserve ambiguity visibility even if the incoming Yahoo ID is also missing.
            if len(candidates) > 1:
                return self._result("ambiguous", candidates)
            return self._result("identity_unverified", candidates, warning="missing or inconsistent Yahoo player key")

        # A private registry explicitly attests to an ID. Never silently fall
        # back to name matching when an attestation conflicts.
        reviewed = crosswalk.get(key)
        if reviewed:
            aid = str(reviewed["espn_athlete_id"])
            if normalize(reviewed["reviewed_name"]) != name:
                return self._result("identity_conflict", candidates | ({aid} if aid in self.by_id else set()),
                                    warning="Yahoo name differs from reviewed registry")
            if aid not in self.by_id:
                return self._result("no_game_logs", candidates, warning="reviewed athlete has no source logs")
            if aid in self.invalid:
                return self._result("identity_conflict", candidates | {aid}, warning="duplicate/invalid ESPN records")
            if name not in {normalize(r["player"]) for r in self.by_id[aid]}:
                return self._result("identity_conflict", candidates | {aid}, warning="ESPN name differs from reviewed registry")
            observed = self.profile(aid)["latest_team"]
            warning = "Roster club differs from latest observed ESPN club; trade/no recent game possible" if team and observed != team else None
            return self._result("matched", candidates | {aid}, aid, "reviewed_crosswalk", warning)

        if not candidates:
            return self._result("no_game_logs", candidates)
        if not team:
            return self._result("identity_unverified", candidates, warning="Yahoo team unavailable; no name-only joins")
        viable = {a for a in candidates if a not in self.invalid and self.profile(a)["latest_team"] == team}
        if len(viable) > 1:
            return self._result("ambiguous", candidates)
        if len(viable) == 1:
            aid = next(iter(viable))
            # Refuse a provisional assignment to an athlete reviewed for a
            # different Yahoo identity in this season.
            scope = key.split(".")[0]
            if any(k != key and k.split(".")[0] == scope and str(e["espn_athlete_id"]) == aid
                   for k, e in crosswalk.items()):
                return self._result("identity_conflict", candidates, warning="athlete is mapped to another Yahoo ID")
            # Invalid competing same-name identities are not silently ignored.
            if candidates & self.invalid:
                return self._result("identity_conflict", candidates, warning="invalid competing ESPN identity records")
            return self._result("matched", candidates, aid, "provisional_name_latest_team")
        if candidates & self.invalid:
            return self._result("identity_conflict", candidates, warning="duplicate or missing dated game records")
        return self._result("team_conflict", candidates, warning="no matching latest observed club; review a crosswalk or wait for first game")
