# NBA Fantasy Data

Free ESPN NBA scoreboard and box-score collector for 2026–27. Runs on GitHub Actions without an API key.

Outputs are uploaded as workflow artifacts: `player_game_logs.csv`, `games.csv`, `coverage.json`. The collector fails if any completed game's box score cannot be parsed, rather than publishing a misleading complete dataset.

Run manually: Actions → NBA ESPN Collector → Run workflow (optional explicit NBA Eastern date). Scheduled checks are every 30 minutes at :17 and :47; full collection is conditional on the latest begun NBA slate and the verified artifact inventory. GitHub schedules may be delayed or dropped; there is no guaranteed report time.

ESPN endpoints are unofficial. Validate coverage before using these records for fantasy decisions. Yahoo league information is collected separately through Flaim.

## Phase 2: Flaim/Yahoo bridge (read-only)

`bridge.py` combines the ESPN CSV with a separately supplied JSON snapshot of Yahoo rosters obtained through Flaim. It does **not** upload ESPN data into Flaim, refresh Flaim automatically, or modify Yahoo rosters.

Example `rosters.json`:
```json
{"leagues":[
  {"league_id":"478.l.31010","team_id":"12","players":[{"playerId":"5352","name":"Nikola Jokić","team":"DEN","selectedPosition":"Util"}]},
  {"league_id":"478.l.33011","team_id":"4","players":[{"playerId":"6707","name":"Tari Eason","team":"HOU","selectedPosition":"G"}]}
]}
```
Run `python bridge.py --stats output/player_game_logs.csv --rosters rosters.json --out analysis`.
Review `analysis/bridge_validation.json`. Player matching is deliberately conservative: exact normalized name plus current team, with a single ESPN athlete ID. Players without a game this season, injured players, team changes, and spelling discrepancies can be unmatched. **Do not assume Yahoo player IDs equal ESPN athlete IDs.**

For now, workflow artifacts expire after 30 days and aren't directly readable by Flaim. To automate the bridge fully, an authorized integration must retrieve a fresh Flaim roster snapshot and the current GitHub artifact on each run. Do not put private league roster snapshots into a public repository without consent.

## Phase 5.0: Smart Collector & Data Quality Gate

The collector now distinguishes historical data integrity from the readiness of a complete **NBA game day in America/New_York**. Scheduled runs normally select the latest slate that has started; an explicit NBA date can be supplied for historical verification.

| Status | Meaning | Published artifact |
| --- | --- | --- |
| `READY` | Every final game found in the scan is validated; all non-postponed/non-canceled games in the selected slate are final and validated | `nba-season-data-<run>` |
| `PARTIAL_SLATE` | Slate has unfinished games | `nba-diagnostic-<run>` |
| `NO_SLATE` | No final or pending game on the requested slate | Diagnostic only |
| `STALE` | Auto-selected slate is more than three NBA calendar days old | Diagnostic only |
| `FAILED` | Schedule, identity, box-score or integrity validation failed | Diagnostic only; collector exits nonzero |

A successful scheduled workflow is not itself proof of a ready post-game artifact. In manifest schema v2, `complete` is a conservative compatibility alias for `post_game_ready`; `history_integrity_complete` separately tracks historical coverage. Confirm `target_nba_date` before use.

```bash
# Latest started NBA slate
python collect.py
# Force a historical refresh and fail if the requested slate is not ready
python collect.py --target-date 2026-12-21 --force-refresh --require-ready
# Verify a downloaded, extracted release for the intended NBA date
python quality_gate.py --dir output --target-date 2026-12-21
# Entire offline regression suite
python -m unittest discover -v
```

The quality gate verifies date, freshness (12 hours by default), file hashes, game coverage and row counts. It rejects legacy artifacts and diagnostics. Use it before post-game analysis; the legacy analysis scripts can still consume explicitly chosen partial data for exploratory/pre-game work, but they do not automatically run this gate.

**Incremental collection:** The season's scoreboards are rescanned, while previously validated box scores are restored from the GitHub Actions cache. Games in the last seven NBA calendar days are refreshed after twelve hours to capture corrections. A changed scoreboard score, corrupted cache entry or incompatible game timestamp triggers an immediate re-download. Cache misses rebuild from the source; corrections older than seven days require a manual force refresh. An unsuccessful required refresh will block a post-game release, even if an older copy exists. Each published data ZIP retains the original CSV filenames, with additional coverage metadata and `unverified_participation.csv`; the public cache contains only NBA box scores.

**Validation:** player identities, both teams, made/attempted counts, rebound arithmetic, player points and team point totals against the ESPN scoreboard are checked. Explicit DNP/DND entries are excluded; unexplained missing player statistics block release. A zero-counting-stat line with an explicit dash minutes placeholder is preserved in `unverified_participation.csv`, not treated as a played game or added to per-game averages. A missing-minutes entry with nonzero production blocks release. A source omission of a scoreless player may not be detectable by point-total reconciliation alone. Canceled or postponed fixtures are identified separately. No claim of completeness is made for games omitted by the upstream schedule before they were ever observed; the ESPN endpoint is unofficial.

**Historical Phase 5.0 schedule (superseded by Phase 6.8):** 05:30, 13:00, 15:30 and 20:30 Philippine time (GitHub Actions scheduling may be delayed). The additional 15:30 run is a recovery opportunity, not a guarantee. Early partial runs can exit successfully but publish diagnostics only. Historical release artifacts remain available for 30 days; diagnostic artifacts for 7 days. A valid artifact may be independently rechecked with a supplied historical date, but a stale artifact must be recollected or explicitly treated as historical.

The new collector/cache/gate are local/public NBA data only. Do not commit any private Flaim/Yahoo snapshots or credentials. Phase 5.0 does not automate Flaim acquisition, future lineup starts or Yahoo transactions.

## Phase 5.1: Persistent Data & Player Identity

A certified Phase 5.0 release is now imported transactionally into a public NBA-only SQLite store. A successful collector workflow publishes the original CSV/manifest files plus `nba_store.sqlite3` and `store_validation.json`. The latter records the import result and exported database SHA-256. No trusted release is published if the SQLite import or export fails.

- Games use ESPN game ID; appearances use the unique (game ID, ESPN athlete ID) pair. Corrections replace the affected game's rows atomically, with change digests and import metadata. Reimporting the latest capture is idempotent; older captures, conflicting timestamps and disappearance/regression of a previously final game are blocked.
- Unknown participation is stored separately, never counted as a played game. Previously observed nonfinal fixtures omitted from a newer schedule are marked `not_in_latest_schedule`.
- Workflow cache v3 preserves the store between runs where available. Actions caches can expire or be evicted; this is **not an indefinite durable archive**. A clean store can rebuild from a certified season snapshot, but the lost import/change history cannot be reconstructed from that snapshot. Keep independently verified database artifacts if historical audit lineage is required. Artifacts expire after 30 days.
- The store is a current, corrected season dataset, not a point-in-time backtesting dataset; change digests do not preserve old box-score rows. Only public NBA data goes into the store or cache.

Example (after extracting a fresh certified release):

```bash
python quality_gate.py --dir output --target-date 2026-12-21
python player_store.py --dir output --target-date 2026-12-21
python bridge.py --stats output/nba_store.sqlite3 --rosters private/rosters.json --out analysis
```

Check the date, manifest, successful store report and database hash before using an export. A local failed import leaves the previous export intact; do not use it as the new release. The analysis CLIs accept either SQLite or the original CSV; they do not independently enforce the post-game readiness gate.

### Player identities and trade history

Identity matching now separates **identity resolution** from **historical statistics**. An unambiguous normalized Yahoo name plus latest observed ESPN team is a provisional match; statistics then follow the resolved ESPN athlete ID across every confirmed appearance, including pre-trade games. Name-only guesses, ambiguous identities, incompatible team evidence and duplicate athlete assignments are blocked. The latest team is inferred from observed appearances, not live trade transactions; a recent trade, injury or stale roster can require review. A season-scoped Yahoo player key is distinct from an ESPN athlete ID.

Keep Flaim/Yahoo rosters and any reviewed identity crosswalk in the ignored `private/` directory. To generate a review report:

```bash
python identity_review.py review --stats output/nba_store.sqlite3 --rosters private/rosters.json
```

After independently checking the Yahoo and ESPN player profiles, record an explicit mapping locally (replace the shell variables with the actual reviewed identifiers/name/evidence):

```bash
python identity_review.py confirm --stats output/nba_store.sqlite3 --yahoo-key "$YAHOO_PLAYER_KEY" --espn-id "$ESPN_ATHLETE_ID" --name "$REVIEWED_NAME" --evidence "$REVIEW_EVIDENCE"
python bridge.py --stats output/nba_store.sqlite3 --rosters private/rosters.json --crosswalk private/identity_crosswalk.json --out analysis
```

The review command generates candidates, not verified mappings; confirmation records user-attested evidence rather than independently checking provider profiles. A reviewed mapping can handle a newly traded player before their first new-team appearance, with an explicit warning. The optional `--crosswalk` also works with the category, matchup and add/drop engines. Neither the private mapping file nor roster/analysis outputs should be committed or uploaded to the public collector. This phase does not automate Flaim acquisition, verify the crosswalk remotely, or execute Yahoo transactions.

Phase 5.1 should pass offline regression tests and live collector UAT before production rollout; it depends on Phase 5.0.

## Phase 5.2: Advanced Player Performance Engine

The certified collector now creates `player_performance.json` and `performance_validation.json` after the Phase 5.1 SQLite store succeeds. The performance report links to the exact manifest and database SHA-256; the companion validation file records its own report hash, NBA date, number of players and confirmed appearances. A failed performance step produces a diagnostic artifact instead of the Phase 5.2 certified release. The report contains public NBA statistics only.

| Component | Method |
| --- | --- |
| Form windows | Season plus last 5, 10, and 20 confirmed appearances, ordered by game-start timestamp |
| Shooting | Aggregate makes / attempts, null rate for no attempts; report totals and per-game attempts |
| Production | Counting totals, per-game rates, and total-count / total-minutes × 36 (null if zero minutes) |
| Consistency | Median, population standard deviation (null for one game), min/max for minutes and counting categories |
| Form/role trend | Last five appearances versus preceding five, nonoverlapping. Both require five games; observed minutes delta of at least +3 or -3 signals increasing/decreasing recent minutes (not a validated role change). |
| Team changes | Latest observed contiguous team stint versus preceding stint, with sample guard; no inferred transaction dates |
| Category impact | Season and last-10 standardized observed effects against the eligible ESPN player population (at least five appearances per window). Counting rates, reversed turnovers, and shooting excess makes per appearance versus pooled attempt-weighted reference. Zero attempts contribute zero raw volume effect when a baseline exists. Null z-score for insufficient sample/zero variance. |
| Inactivity | Elapsed days since last confirmed appearance, not missed games or injury forecast |

The report covers the existing NetMon (9 categories) and PWT (13 categories) scoring sets without inventing a combined rank or assuming a category's value in the current matchup. Counting categories are not assumed independent. Category impact is relative to the public observed NBA cohort, not the Yahoo free-agent pool or a replacement-level ranking. No probability, projected minutes, schedule, injury/availability determination or automatic Yahoo action is produced. Small samples, missing ratios and unverified participation are explicitly distinguished from zero production.

### Usage

Generate the public report from a **fresh** certified release (the scheduled collector does this automatically):

```bash
python player_performance.py --certified-dir output --target-date 2026-12-21
```

Generate a private roster view with identities resolved via the Phase 5.1 bridge. Supply current Flaim roster snapshots yourself:

```bash
python player_performance.py --certified-dir output --target-date 2026-12-21 --rosters private/rosters.json --out private/roster_performance.json
# Optional: add --crosswalk private/identity_crosswalk.json after reviewing mappings.
```

The private report includes per-player profile, identity method/warning, supplied injury status, and unresolved players (null profiles). A nonzero exit alerts you to unresolved identities even though a partial private review file is saved. No private report is generated by the Actions collector. Never place private roster reports inside the public output/cache.

For an explicitly exploratory, older, or partial CSV/SQLite snapshot:

```bash
python player_performance.py --stats output/player_game_logs.csv --as-of 2026-12-22T03:00:00Z --out analysis/performance_exploratory.json
```

Optional private roster arguments also work in exploratory mode. The file is labeled `exploratory_unverified`, not a certified release. A timezone-aware game-start cutoff excludes later game-start rows, but cannot establish when the result became available. Certified mode uses the manifest generation timestamp as its cutoff, even if an older target slate is requested; it is not a historical-as-of-slate snapshot. The corrected season snapshot is not a point-in-time backtesting dataset. A historical query against a current roster does not reconstruct historical league membership. A stable ESPN athlete ID preserves all confirmed appearances across observed teams; it does not prove the player's current NBA team or injury status. Phase 5.3 will handle predictive scenarios separately.

Phase 5.2 depends on Phase 5.0/5.1 and requires live collector UAT before production rollout.

## Phase 6.8: Conditional public collector reliability

This is a production-collector change proposed separately from the private GM shadow forecast candidate. It does not modify PR #14, Yahoo lineups, private data, or either GM automation. Until explicitly reviewed/merged and observed in actual scheduled runs on main, the change is staged only.

- `.github/workflows/collect.yml` polls at `:17` and `:47` UTC (also the same minute in Manila). The lightweight `collector_watch.py inspect` fetches ESPN scoreboards for the current ET date and previous three days (bounded by the season). It selects the newest begun date, never an older date behind a pending newer slate. Scheduled tipoffs select the candidate but never establish completion. A positive final count and explicit final/excluded statuses are required; uncertain, incomplete and duplicate identities are blocked. A postponed/canceled game is excluded, not a final. ESPN is an unofficial source; a missing upstream game cannot always be detected. The independent official-schedule gate in the primary GM monitor still must pass.
- `WAIT_NO_STARTED_SLATE`, `WAIT_SLATE`, `WAIT_NO_FINAL_GAMES`, `WAIT_OUTSIDE_SEASON`, and `WAIT_ALREADY_CERTIFIED` are lightweight checks: no full regression suite, season box-score scan, cache restore/write, database import, performance run or diagnostic/season artifact.
- A complete slate with no verified fresh matching public receipt returns `COLLECT_REQUIRED`. The existing regression, collector, quality, store and performance steps still run unchanged. Automatic collection uses default latest-started selection, not an explicit older date. Immediately before upload, the watch re-fetches recent scoreboards, checks the newest slate is still complete, reconciles the exact date, game identities, scheduled times, final/excluded states and final team points against the output, verifies all eight expected public files and manifest/store/performance link hashes, and blocks upload on changes or conflicts. The original consumer-visible name remains `nba-season-data-<run_number>`.
- After successful scheduled data upload, publish a small public `nba-collector-receipt-<NBA_ET_date>-<slate_SHA256>` artifact containing the schedule fingerprint and eight public file hashes for that run. This is a **collector scheduling receipt**, not a private GM report, release readiness receipt, or successful delivery. A later poll only skips if the matching receipt and actual nonexpired `nba-season-data-<run_number>` artifact coexist on the same completed, successful collector run, same main SHA and repository; it checks authenticated Actions inventory (read-only token). The run must have started no more than ten hours earlier, conserving roughly two hours of headroom under the existing 12-hour consumer limit. Thus a sufficiently old release, corrected final totals, changed slate, new main commit, missing or expired artifact, unsuccessful run or missing receipt allows a new generation. Non-score box-score corrections still depend on the collector's existing refresh policy. An unavailable/malformed or incomplete inventory blocks the watch rather than pretending a duplicate or a certified release. No cache entry substitutes for the artifact inventory.
- Manual `workflow_dispatch` remains available for intentional recovery/historical refresh, bypassing the scheduled lightweight watch but not existing certification gates. A manual artifact has no scheduled duplicate-suppression receipt; the next eligible scheduled poll may independently certify it once. A failed receipt/upload can also cause a retry; an actual private report remains deduplicated by the independent GM monitor.
- Public workflow summaries distinguish wait reasons, actual collection status, receipt agreement and certified upload. No routine diagnostics on quiet polls; when full collection runs but cannot certify, the diagnostic name is explicitly noncertified (even if the existing manifest was READY before the separate watch reconciliation failed). Never consume diagnostics as certified.
- GitHub cron is best effort. No guarantee of final-to-report latency; the intended cadence is a timely public artifact after finality plus the existing hourly GM condition watch. Check Actions run history if scheduling stalls, and manually dispatch the intended slate if necessary. Do not relax the consumer authorization, freshness, delivery or shadow accuracy gates.

Offline validation:

```bash
python -m unittest discover -v
```

The watch regression suite uses synthetic schedule, scoreboard, GitHub inventory and actual synthetic-release quality/store/performance fixtures; never count these as prospective fantasy outcomes or unattended UAT. Live acceptance requires actual scheduled main runs showing both quiet skip and a complete slate publishing a correctly linked eight-file certified artifact, subsequent matching receipt suppression, and an actual completed primary monitor result. Branch/manual execution alone cannot meet this gate.

---

## Integration scope: private GM candidate

The sections below describe the staged private GM engine and its historical phase notes. The public collector behavior remains defined by the Phase 6.8 collector section above. Integrating this code for regression testing does not activate private forecasts, streaming, scheduling, automated reporting or transactions. Promotion requires new evidence bound to the integrated candidate commit and explicit approval; existing approved monitors remain pinned to their previously approved commit.

## Phase 5.3: Predictive Matchup Engine (private, conditional)

`predictive_matchup.py` uses a fresh verified Phase 5.2 release and privately supplied Flaim/Yahoo matchup and roster inputs. It does **not** run in the public collector workflow: matchup projections and roster data stay under a local `private/` directory. The legacy Phase 4.2 point-estimate engine remains available; do not confuse its name-keyed scenario with this ID-keyed simulator.

### What the new report provides

- Current category totals and wins/losses/ties/unknowns for NetMon (9 categories) and PWT (13 categories).
- Conditional final category median, 10th/90th simulation percentiles and signed margin (positive favors our side, including reversed turnovers).
- Conditional category win/loss/tie/unknown simulation frequencies, whole-matchup frequency, scoreline distribution, trailing-category comeback frequencies, and strict counting-stat targets against the median simulated opponent total. A counting target is illustrative, not a feasible lineup prescription.
- Whole historical appearance sampling retains within-player counting/shooting/rebound relationships. A default 50% season / 50% last-10 empirical mixture provides a transparent recency heuristic. Season includes the recent games; the mixture is not a 50% weighting of disjoint periods. Set `--recent-weight 0` for a season-only sensitivity run, or `1` for last-10-only. Default 5,000 trials, integer seed 42. Shooting is accumulated using makes/attempts; no attempts is unknown, not 0%. Exact ratios are compared; provider rounding/tie rules may differ.
- No cross-player/team/schedule dependencies, injury probability, replacement starts or role forecasts. These are **uncalibrated conditional simulation frequencies**, not validated predictions of true win probability. The p10–p90 range is a simulation interval conditional on defined values, not a calibrated confidence interval. No guaranteed comeback or Yahoo write.

### Prepare inputs privately

1. Extract the fresh certified collector ZIP (validate intended NBA Eastern slate). Fetch current matchups and complete rosters separately through Flaim. Convert the matchup export (actual capture timestamp, not conversion time):

```bash
python flaim_matchup_adapter.py --flaim private/flaim_matchups.json --league-id "$LEAGUE_ID" --team-id "$TEAM_ID" --captured-at-utc "$ACTUAL_CAPTURE_UTC" --out private/matchup.json
```

2. Provide a combined `private/rosters.json` with one league entry per league, containing **both** teams' entire current player lists with names, Yahoo player IDs, NBA teams, current injury designations, eligibility/slot evidence reviewed separately. The snapshot's two side lists must be disjoint and exactly cover this combined roster. Mark rosters, remaining starts, scoring, availability and data alignment as verified **only after checking** the current provider roster/lineups, weekly schedule, eligible slots, roster locks, game caps and injury status, and that there are no live/hanging partial-game totals. Counts are expected counted future appearances conditional on the verified scenario, not simply remaining NBA scheduled games. A zero must be explicit; do not silently omit players or substitute missing values.

3. The adapter now requires its output to be under a private directory, outside public output/cache; it sets the new verification fields false and leaves lists/counts empty. The required Phase 5.3 snapshot shape (illustrative IDs and totals; not real Yahoo roster data):

```json
{
  "projection_schema_version": 1,
  "league_id": "478.l.31010",
  "week": 9,
  "captured_at_utc": "2026-12-22T03:00:00Z",
  "validation": {
    "current_totals_complete": false,
    "rosters_verified": false,
    "future_starts_verified": false,
    "availability_reviewed": false,
    "scoring_rules_verified": false,
    "no_live_games": false,
    "baseline_aligned": false
  },
  "ours": {
    "team_id": "101",
    "current_totals": {"fgm":10,"fga":20,"ftm":4,"fta":5,"3pm":2,"pts":26,"reb":10,"ast":5,"stl":2,"blk":1,"to":4},
    "player_ids": ["1001"],
    "remaining_starts_by_id": {"1001": 2}
  },
  "opponent": {
    "team_id": "102",
    "current_totals": {"fgm":10,"fga":20,"ftm":4,"fta":5,"3pm":2,"pts":26,"reb":10,"ast":5,"stl":2,"blk":1,"to":4},
    "player_ids": ["2001"],
    "remaining_starts_by_id": {"2001": 2}
  }
}
```

PWT additionally requires `3pa`, `oreb` and `dreb`. Replace all illustrative values from actual verified data; flags above intentionally block a prediction. The adapter's legacy `remaining_games` is ignored. Multiple matchups can be passed under a root `"leagues"` array. A private reviewed crosswalk is optional. The engine validates required counting/shooting components and arithmetic independently, rejects conflicting duplicate adapter totals, and requires capture alignment (public source capture at or before private snapshot, at most 12 hours apart; public freshness gate and private snapshot freshness at runtime). `baseline_aligned` means the snapshot accounts for all completed games relevant to the matchup and remaining starts exclude games already counted; capture timestamps alone cannot prove that.

Positive starts require a matched player, at least five confirmed historical appearances, no unresolved injury/team designation, and an observed appearance within 14 days of source capture. The last observed public NBA game must be within three days of capture. These are conservative guardrails chosen for Phase 5.3, not calibrated thresholds. Unmatched zero-start players remain in the audit without being assigned zero historical production. A blocked league gets no partial prediction. Certified release validation includes the source manifest, SQLite export and Phase 5.2 report hashes.

### Run

```bash
python predictive_matchup.py --certified-dir output --target-date 2026-12-21 --rosters private/rosters.json --matchups private/matchup.json --out private/prediction.json
# Optional: --crosswalk private/identity_crosswalk.json --trials 10000 --seed 42 --recent-weight 0.5
```

For explicitly exploratory historical inputs (not a certified forecast), use `--stats` instead of `--certified-dir` and provide `--source-as-of` in place of `--target-date`:

```bash
python predictive_matchup.py --stats output/player_game_logs.csv --source-as-of "$ACTUAL_STATS_CAPTURE_UTC" --rosters private/rosters.json --matchups private/matchup.json --out private/prediction_exploratory.json
```

Older snapshots are allowed only in exploratory mode and cannot establish point-in-time backtest validity. A failed validation returns a private blocker report where possible and a nonzero process exit; input/artifact errors replace an old result with a blocked report after the output path has been validated. Check return code, ready status, source status and timestamps every time, never treat an old output as a fresh run.

No fantasy prediction or player roster data is committed or uploaded by Actions. Live Flaim/UAT and later Phase 5.5 calibration require actual verified point-in-time snapshots. Phase 5.3 depends on Phase 5.0–5.2.

## Phase 5.4: Intelligent Streaming & Roster Optimizer (private, read-only)

`streaming_optimizer.py` compares a verified Phase 5.3 HOLD lineup against feasible **immediate one-for-one add/drop plans**, using paired statistical simulations. One move per plan is the default; optionally screen simultaneous two-move plans with `--max-moves 2`. It does not execute moves, assume a free agent is available, optimize future sequential cycling, include waiver claims, or forecast long-term player value.

### Decision process

1. Validate the complete Phase 5.3 private matchup and both rosters, identity/sample/freshness gates, current totals, and certified public artifact hashes.
2. Validate the separately captured private market snapshot (no more than one hour after the matchup capture), remaining acquisition budget, roster limit, verified calendar and game cap. Exclude protected/locked/undroppable players, non-immediate or not-reviewed free agents, unresolved identities and ambiguous/duplicate ESPN identities.
3. Require the user-supplied dated HOLD assignments to reproduce all Phase 5.3 own-team remaining-start counts. Every remaining lineup date and every own-roster/candidate ID needs an explicit eligible-slot list, even when empty. These are verified **counted game opportunities** in the league's lineup timezone, not automatically inferred NBA fixtures. Current slots already used/locked should not be advertised as open; exclude already-counted games.
4. Enumerate simultaneous equal-size add/drop combinations within the move budget. Preserve retained HOLD assignments. Use deterministic maximum-cardinality matching for the additions in free eligible slots on each date, fill chronologically subject to the remaining game cap, and reject plans where any addition receives no feasible start. Other rules (position caps, roster locks, acquisition timing, game caps, eligibility, limits) must already be accounted for when attesting inputs. This is not a global reoptimization of all lineups or selective benching solver.
5. Compare plans against HOLD with paired whole-appearance bootstrap trials: same sampled player appearances for retained players and the same simulated opponent in every alternative. Default 2,000 trials, 50/50 season and last-10 mixture, seed 42. Report matchup/category outcome frequencies, paired win-frequency gain and Monte Carlo sampling error, expected category wins, category improvements/regressions, net remaining starts and proposed dated slot assignments.
6. Rank defined-outcome scenarios by conditional matchup win-frequency gain, expected category-win gain and fewer moves. Return HOLD unless a candidate's gain reaches the larger of 1 percentage point and 2.58 paired Monte Carlo standard errors, without reducing expected category wins. These are chosen screening heuristics, not calibrated decision confidence intervals or multiple-testing controls. An undefined category outcome prevents ranking; do not silently treat it as zero. The report may identify a `REVIEW_MOVE` in certified mode or `REVIEW_SCENARIO_ONLY` in exploratory mode, never execute a transaction.

The default screening cap is 100 combinations; if the eligible combinations exceed it, the optimizer blocks rather than silently truncating candidates. Explicitly shortlist the verified market/drop pool or reduce `--max-moves`. Results apply only to that supplied pool and retained HOLD plan. A gain in current-matchup simulation may sacrifice rest-of-season value; protect valuable players explicitly, and re-check Yahoo/Flaim and current news before any action.

### Private input format

Use the Phase 5.3 combined roster and one matchup JSON plus an optimizer snapshot. The following **illustrative** example intentionally has verification flags false. Replace IDs, dates, positions, market and eligibility data with verified inputs; do not flip flags until independently reviewed. Each date is a provider lineup date in the given IANA timezone; day one is the matchup snapshot's local date; cover every date through the applicable matchup horizon. Each unique slot name stands for a specific available eligible lineup slot, not a new NBA position. One player can occupy at most one slot per day. Include all own roster IDs and supplied free-agent IDs in the calendar; opponent starts are already verified by Phase 5.3. Explicitly supply null for `remaining_game_cap` only when the league has no applicable remaining cap.

```json
{
  "optimizer_schema_version": 1,
  "league_id": "478.l.31010",
  "week": 9,
  "captured_at_utc": "2026-12-22T03:00:00Z",
  "moves_remaining": 1,
  "roster_limit": 13,
  "validation": {
    "market_verified": false,
    "drop_eligibility_verified": false,
    "transaction_rules_verified": false,
    "calendar_verified": false,
    "immediate_effective_verified": false,
    "game_cap_verified": false,
    "other_constraints_accounted_for": false,
    "baseline_aligned": false
  },
  "drop_candidates": [
    {"player_id": "1001", "can_drop_now": false, "protected": true, "locked": false}
  ],
  "free_agents": [
    {"playerId": "3001", "name": "Example only", "team": "BOS", "status": "",
     "acquisitionState": "free_agent", "available_now": false, "availability_reviewed": false,
     "effective_for_all_remaining_dates": false}
  ],
  "calendar": {
    "timezone": "America/New_York",
    "end_date": "2026-12-22",
    "slots_by_date": {"2026-12-21": ["G1"], "2026-12-22": ["G1"]},
    "hold_assignments": {"2026-12-21": {"G1": "1001"}, "2026-12-22": {"G1": "1001"}},
    "eligible_slots_by_player": {
      "1001": {"2026-12-21": ["G1"], "2026-12-22": ["G1"]},
      "3001": {"2026-12-21": [], "2026-12-22": ["G1"]}
    },
    "remaining_game_cap": null
  }
}
```

The Phase 5.3 hold snapshot must include every actual rostered player, and start counts must match dated HOLD assignments exactly. The listed illustrative eligible opportunities do not prove real schedule or player availability. A free agent needs explicit current market availability, availability review, and immediate eligibility for the full remaining horizon. Delayed adds and same-day games that cannot count are excluded. Use the full daily slot calendar, including empty availability dates; use a separate slot ID for each duplicated league position. If other caps or restrictions cannot be represented or independently accounted for, do not attest the calendar/rules.

### Run

```bash
python streaming_optimizer.py --certified-dir output --target-date 2026-12-21 --rosters private/rosters.json --matchup private/matchup.json --optimizer private/optimizer.json --out private/streaming_report.json
# Optional: --crosswalk private/identity_crosswalk.json --max-moves 2 --trials 5000 --seed 42 --recent-weight 0.5
```

For explicitly exploratory historical software/scenario checks, replace `--certified-dir output --target-date ...` with `--stats output/player_game_logs.csv --source-as-of "$ACTUAL_STATS_CAPTURE_UTC"`. Such output is labeled `exploratory_unverified`; it is not a current Yahoo recommendation or a point-in-time backtest. No private market snapshot, player lineup, or prediction is ever uploaded by collector Actions. A blocked input generates a private blocker report where possible, exits nonzero and cannot be interpreted as a new actionable plan. The legacy Phase 4 add/drop evaluator remains unchanged. Phase 5.4 requires Phase 5.0–5.3 and live UAT before production rollout.

## Phase 5.5: Prediction Accuracy & Backtesting

Two independent evidence paths are intentionally separated:

1. **Prospective**: `prediction_accuracy.py` generates and freezes a fresh certified Phase 5.3 prediction before a verified future matchup end, then attaches later final Yahoo/Flaim outcomes. It never imports old/exploratory prediction files as prospective.
2. **Retrospective exploratory**: `walkforward_backtest.py` measures next-appearance historical player-rate errors using prior NBA calendar dates only. Corrected box scores may not reflect what was available at that time; it is not point-in-time historical fantasy lineup or matchup validation.

### Private prospective archive

Create the forecast while both teams still have a verified nonfinal matchup and at least one counted future appearance. Supply the actual provider matchup end time, verified against the league schedule, **not** a guessed time. All private inputs and the ledger must be beneath a `private/` directory, outside public release/cache directories. Only fresh Phase 5.2 certified releases are accepted; use the existing Phase 5.3 roster/matchup input schema and flags.

```bash
python prediction_accuracy.py forecast --ledger private/accuracy.sqlite3 --certified-dir output --target-date 2026-12-21 --rosters private/rosters.json --matchup private/matchup.json --matchup-end-utc "$VERIFIED_MATCHUP_END_UTC" --end-verified
# Optional: --crosswalk private/identity_crosswalk.json --trials 5000 --seed 42 --recent-weight 0.5
```

This runs a new simulation, verifies a frozen copy of the certified release, and saves the full forecast, exact original public release files, private input files and Python model source bytes/hashes, Python version, model config, matchup capture timestamp and runtime archive timestamp in a private SQLite ledger. Blobs are compressed and content-addressed/deduplicated; records and blobs are append-only through the API, SHA-256 verified, and owner-only file permissions are checked on POSIX. Duplicate identical captures for the same model are idempotent while eligible; conflicting captures or forecast attempts after the end/final result are blocked. Multiple captures across the week retain separate records. No GitHub Actions upload or private data in public artifacts. Protect and securely back up the local ledger; only the content hashes and local timestamps are checked, **not a third-party trusted timestamp, tamper-proof journal, or independent proof that provider data was unknown/available then**. File permissions are not encryption. On non-POSIX systems use appropriate local access controls.

The archive can export frozen evidence into a **new** private directory for review/reproduction (including the archived code, original snapshot files and forecast):

```bash
python prediction_accuracy.py export --ledger private/accuracy.sqlite3 --forecast-id "$FORECAST_ID" --out-dir private/forecast_review
```

### Attach a final outcome

After the entire matchup closes, independently verify that official results are final and obtain a fresh final provider snapshot with **actual** capture time, not conversion time. Start with the Phase 5.3 adapter's matchup output (using the same team orientation and league/week). Add `outcome_schema_version: 1`, and `validation.final_results_verified: true` **only after checking the actual provider result for each scoring category**. Supply a root `category_leaders` map with all 9 NetMon or 13 PWT categories, values `"ours"`, `"opponent"`, `"tie"`, or `"unknown"`. Example partial illustration (not sufficient for scoring):

```json
{
  "outcome_schema_version": 1,
  "status": "postevent",
  "captured_at_utc": "2026-12-28T03:00:00Z",
  "category_leaders": {"fg_pct":"ours","ft_pct":"tie","3pm":"opponent"}
}
```

Retain league/week, both team IDs and all final current count/makes/attempt totals from the adapter, `validation.current_totals_complete` and verified final-results flag; complete the category map. Never set a blank provider result to zero or infer it from standings. Category leaders are **provider-attested** by the user; this command does not independently call Flaim. Counting contradictions are blocked; ratio ties or other discrepancies versus exact aggregate ratios are explicitly flagged. Overall actual outcome is derived from scored category wins/losses (unknown if any category unknown), not a league playoff tiebreaker.

```bash
python prediction_accuracy.py outcome --ledger private/accuracy.sqlite3 --final private/final_matchup.json --final-confirmed
```

The capture must be at/after every archived forecast's verified matchup end and at/before runtime. A repeated identical final capture is idempotent. For an independently verified provider correction, supply the exact latest outcome ID with `--supersedes "$LATEST_OUTCOME_ID"` and a newer actual capture; prior results remain archived.

### Evaluate accuracy

```bash
python prediction_accuracy.py evaluate --ledger private/accuracy.sqlite3 --out private/accuracy_report.json
```

The report verifies record and evidence hashes, separates league/model configurations, uses the **earliest** archived forecast per distinct matchup/model in its primary groups, and reports pending outcomes. Lead-time groups (under 6h, 6–24h, 24h+) separately choose the earliest in each bucket; these groups can overlap in matches and must not be pooled. Model identity includes code hashes, settings, seed/trials and Python version. Reported metrics:

- Multiclass Brier score (sum of squared class probability errors, range 0–2), log loss (floor probability at 1e-15, clipped cases counted), and unique-modal outcome accuracy. A tied modal prediction abstains. Unknown actual category results or positive simulated unknown mass are excluded with counts.
- Paired Brier comparison to a naive deterministic current category/matchup leader, using only identical eligible examples. No future-data-based baseline.
- Per-category/side and signed-margin median forecast MAE, RMSE, bias and simulated p10–p90 interval coverage, each in native units. Ratios are decimal fractions; do not average unlike units.
- Five equal-width reliability bins for the simulated probability of our win, with sample counts, mean simulated probability and observed win rate.
- Insufficient-sample flag until at least 30 distinct scored matchups per model/league. This is a chosen review threshold, not proof of calibration or statistical independence. No automatic fitting, weight changes, promotion, or claims of model superiority. Issuance selection and missing final outcomes can bias scores.

The metrics evaluate the archived forecast, conditional on originally assumed future starts. They cannot establish the causal value of unexecuted add/drop scenarios or counterfactual roster outcomes. The live matchup accuracy sample starts empty and accrues only from prospective archive runs plus verified final outcomes.

### Exploratory historical player testing

```bash
python walkforward_backtest.py --stats output/player_game_logs.csv --source-as-of "$ACTUAL_STATS_CAPTURE_UTC" --out private/exploratory_backtest.json
```

Each confirmed appearance is tested only after a player has at least five appearances on earlier NBA Eastern dates. The engine computes all predictions on a date before adding any results on that date. It compares fixed season, last-10 and equal-blend rate heuristics in per-metric MAE, RMSE and bias; paired metrics use only observations defined for all three. Ratio predictions use estimated makes/attempts; actual zero attempts remain undefined. The test is conditional on the player actually appearing; it does not measure DNP risk, roster decisions, calendar eligibility or fantasy league outcomes. The old/corrected source cannot certify knowledge timing. Do not tune the model on this sample then present the same errors as independent holdout evidence.

Phase 5.5 depends on Phase 5.0–5.4 and requires live UAT before production use. Prospective archives and evaluation reports stay private; no collector workflow is changed to publish them.

## Phase 5.6 — Integrated private pre-game and post-game analysis

This is the local end-to-end runner for Phases 5.0–5.5. It ties the existing public collector, SQLite store and player-performance release to the private matchup, streaming and accuracy engines without exposing Flaim/Yahoo data to GitHub. The GitHub collector is unchanged; **this does not automatically fetch private snapshots or execute fantasy moves.**

### Prepare a private run

1. Obtain the eight-file certified public artifact from the successful Phase 5.2+ collector. A partial/stale artifact cannot be used. Identify its exact completed target NBA Eastern date from `coverage.json` (not the future game's date, not necessarily today's Manila date).
2. Refresh the actual provider data using Flaim, verify both teams' current totals and actual capture time, and prepare the existing Phase 5.3 matchup and combined-roster schemas. Follow the Phase 5.3 attestation checklist; do not mark any unverified flag true. Refresh a private identity crosswalk when needed. The adapter alone cannot verify remaining eligible starts, injuries or lineup rules.
3. Copy `daily_analysis.example.json` to `private/run.json`, and edit it locally for either or both leagues. Input paths are relative to the config's directory. Paths must resolve under a directory named `private`, outside the certified release and public cache/output directories. Never commit the actual config, rosters, market snapshots, forecasts, final results, or report. The example contains only identifiers and placeholder filenames; it is not a ready-to-run snapshot.
4. Optional fields on a league entry: `crosswalk` (Phase 5.1 identity file); `optimizer` (Phase 5.4 verified market/calendar file); `optimizer_trials` (default 2000), `max_moves` (default 1, at most 2), `max_scenarios` (default 100); `ledger` (local Phase 5.5 SQLite path). Without a verified optimizer input the runner holds, rather than inventing a transaction recommendation.

### Run

```bash
python daily_analysis.py --mode pre-game --certified-dir output --target-date 2026-12-21 --config private/run.json --out private/pre_game.json --markdown private/pre_game.md
python daily_analysis.py --mode post-game --certified-dir output --target-date 2026-12-21 --config private/run.json --out private/post_game.json --markdown private/post_game.md
```

Both modes freeze and validate the exact public artifact and private snapshot bytes, calculate current category score, attach phase-5.2 profiles (season, last-5/last-10, recent form and category impact), show NBA box scores for the target Eastern slate for both **currently** rostered teams, project remaining eligible starts for nonfinal matchups, and optionally screen a verified free-agent calendar. The readable Markdown digest summarizes category leads, projected medians, conditional win frequencies, comeback categories, observed player lines, stage blockers, review-only streaming plan and accuracy sample status. JSON retains full player profiles, scenario diagnostics, simulation intervals and provenance. No confirmed slate appearance is not a zero-stat line or proof of absence/injury; current roster slate boxes do not establish historical lineup ownership or fantasy-counted production. Ratio values are calculated from aggregate makes/attempts rather than averaged percentages.

Pre-game mode uses the latest certified completed slate as the baseline for future counted starts. Post-game mode reports the newly certified completed slate and updated current category position; nonfinal weekly matchups can still have projections. A final matchup never receives a prospective simulation or streaming plan. Verified final category leaders may differ from exact-ratio arithmetic; the report preserves this distinction.

### Optional prospective record and final result

- To archive a fresh, eligible nonfinal forecast, set `archive_forecast: true`, specify `ledger`, `matchup_end_utc` (actual verified future end) and `end_verified: true`. The Phase 5.5 archive recomputes against the same frozen inputs/model settings and checks actual issuance time. Leave false for a read-only run. The forecast's full private evidence is stored only in the ledger.
- In post-game mode, use the final version of the matchup snapshot described in Phase 5.5, including all official category leaders and `validation.final_results_verified`. Set `final_confirmed: true` only after independent provider verification. To record the outcome against prior prospective predictions, also set `record_final: true`, `archive_forecast: false` and specify the existing ledger. For a verified correction, provide the exact previous outcome ID in `supersedes`.
- Accuracy evaluation is read-only when a ledger exists. It reports groups for the current league only. It does not invent accuracy for matches that were never prospectively recorded.

### Fail-closed behavior and operator runbook

- `READY`: all requested stages validated; optional stages may be NOT_REQUESTED or SKIPPED. A HOLD is a valid decision, not a guarantee of optimality.
- `PARTIAL`: at least one usable league/scoreboard, but a requested stage or another league is blocked or has unresolved identity warnings. Review the JSON/Markdown blockers. A verified current score can remain visible when projection or optimizer validation fails.
- `BLOCKED`: certified NBA data or all league scoreboards could not be validated. No projection from the failed data. Once configuration/output paths validate, a failed source refresh replaces the earlier report with explicit BLOCKED status.
- Exit code 0 indicates READY; exit code 2 indicates non-ready or invalid config. File paths/configuration are validated before output writes, so a malformed configuration may leave an older report untouched; inspect exit status and report timestamp. Outputs are separate private files and are individually atomically replaced, not a multi-file transaction.
- All freshness checks use UTC capture times and the run start time; archive issuance independently rechecks expiry. The runtime does **not** manufacture a provider capture or change verification flags. Identity resolution, schedule/eligibility, current-score integrity and market constraints retain the earlier engines' limits.
- For scheduled local use, first validate a full real run; then invoke the command from Windows Task Scheduler or cron only **after** the public collector release and locally refreshed verified provider snapshots are available. Confirm correct date, file access, exit code, and report timestamp on each run. Do not schedule blind archives, set verification flags programmatically without evidence, or enable a public CI job using private data. No schedule is installed by this PR.

### Live UAT checklist (before production merge)

- [ ] Confirm a successful live collector run and inspect the certified eight-file artifact, source hashes, target date and fresh completed NBA slate.
- [ ] Export current real NetMon and PWT snapshots privately; reconcile all 9 and 13 fantasy categories against provider totals, ratios and exact matchup week/team IDs.
- [ ] Verify both current rosters, review each uncertain identity/availability flag, and compare NBA slate lines to official final box scores. Separately compare counted fantasy starts against the provider lineup.
- [ ] Verify real future eligible counted starts and calendar constraints; run both modes and review conditional forecasts, blockers and any review-only streaming scenarios.
- [ ] Archive one eligible prospective forecast before matchup end; after closure verify final results and append the outcome. Reconcile the accuracy ledger and verify repeated runs are idempotent.
- [ ] Exercise stale data, incomplete flags and absent optional inputs. Confirm HOLD/blocked behavior, independent league statuses and no public private-data output; check local permissions and secure storage.
- [ ] Review and merge stacked phases in dependency order, then validate one live production collector release. Activate local scheduling only after live UAT passes.

Unit tests use synthetic provider/collector fixtures with real certification, SQLite imports, file hashes, both scoring configurations, streaming validation and forecast/outcome archiving. These tests do not replace the above live user acceptance tests. No pipeline or production configuration is merged by the Phase 5.6 implementation itself.

## Phase 6.2: Automatic conditional-start forecasting (staged shadow UAT)

`conditional_forecast.py` eliminates the hand-entered future-start CSV for the
**conditional** forecasting route. It accepts fresh, authorized Flaim
matchup/rules/current-roster responses for both teams and a dated NBA schedule,
reconciles player IDs with the certified performance release, calculates
position-compatible daily lineup estimates, and estimates category and matchup
outcomes. This is read-only: neither the roster nor actual Yahoo lineup is
changed. Verified starts and the existing Phase 5.5 verified accuracy ledger
are deliberately separate and unchanged.

### Private inputs and run

An authorized caller (e.g. a session using the Flaim connector) retrieves
the provider responses and schedule and writes a **private** capture JSON.
No users need to look up and key in individual future starts. The input
schema (see the synthetic fixture in `test_conditional_forecast.py`) contains:

- `conditional_schema_version: 1`.
- `schedule`: `generated_at` (UTC), inclusive `date_from` and `date_to`
  (NBA Eastern dates), and `games` containing event ID, scheduled UTC tipoff,
  status, home and away team codes. Schedule coverage must span the date
  after the certified slate to the assumed Sunday ET matchup end.
- `leagues`: one or both configured leagues; `league_id`, our `team_id`,
  and `matchup`, `rules`, `ours_roster`, `opponent_roster` envelopes
  each containing `captured_at_utc` and original `payload`.
- Optional `injury_report`: official source URL, `reported_at_utc` and
  date/team/player/status entries from the available report. An absent entry
  is **not** proof a player is available.

Keep captures and archive destinations owner-only and outside the certified
public release. Do not commit them. Run a fresh capture before the next
scheduled NBA tipoff (the certified baseline must precede all modeled games).

```bash
python conditional_forecast.py forecast --certified-dir output \
  --target-date YYYY-MM-DD --input private/conditional_capture.json \
  --archive-dir private/shadow --trials 5000
```

Each ready league receives the primary estimated starts and four sensitivity
scenarios. Matching maximizes slot-compatible scheduled player starts, ranks
players by observed recent minutes then stable ID, conservatively omits
injury-slot and status-tagged players, and caps the primary estimate by
provider-reported remaining games. This cap is a heuristic, not a verified
league cap. Uncapped and reduced-volume scenarios quantify sensitivity, not
confidence bounds. Freshness, team identity, category score and sample gates
fail closed; one blocked league does not invalidate a ready league. The
schedule response's completeness is trusted, not independently certified.
The Sunday matchup end is assumed, not confirmed, and current rosters and
eligibility may change. Simulations are not calibrated win probabilities.

The hash-addressed private archive freezes the input, certified public
release, model code and receipt; repeated identical evidence/settings are
idempotent. A receipt is not a trusted external timestamp. Once the original
matchup is officially final, use the same league/week final provider capture
(`captured_at_utc`, `payload`) and evaluate against that prospective archive:

```bash
python conditional_forecast.py evaluate --archive private/shadow/ARCHIVE_ID \
  --final private/final_provider.json --out private/shadow_evaluation.json
```

The evaluation validates final status, identities and category leaders and
records shadow Brier and outcome metrics separately from verified-start
accuracy. This is an assisted capture workflow; the repository has no
standalone Flaim authorization or autonomous private scheduler. Private
capture and evaluation can be orchestrated by an authorized connector
session without manual lineup spreadsheets. Until a prospective actual
final result is evaluated, predictions and streaming decisions remain staged,
not production-certified. No fantasy transactions are automated.

## Phase 6.3: Scheduled private daily shadow analysis

`scheduled_analysis.py` is the single private entry point for the connector
session. It consumes the Phase 6.2 raw capture bundle directly, freezes the
certified eight-file release, validates current official category scores and
current roster identities, emits certified NBA slate player profiles, and
runs and archives the estimated-start shadow model. It deliberately does
not set the verified-start flag or run streaming transactions. Scoreboard and
post-game sections survive a blocked forecast; if the public artifact is
missing or invalid, only the fresh provider scoreboard is reported.

### Daily operation

Use an authorized connected session (e.g. scheduled ChatGPT analysis) to
retrieve fresh Flaim session, league rules, matchup summaries and both
current team rosters; use actual capture UTC timestamps and original tool
payloads. Retrieve the latest *successful certified* NBA collector release
from GitHub Actions, not a diagnostic artifact or arbitrary local CSV. Select
the most recent completed NBA Eastern slate and verify its date and coverage.
Retrieve the upcoming official schedule over the required horizon and the
latest available dated injury report; preserve partial/missing statuses.
Do not send the private capture or private output to GitHub.

```bash
python scheduled_analysis.py daily --certified-dir /path/to/certified \
  --target-date YYYY-MM-DD --capture private/capture.json \
  --shadow-dir private/shadow --out private/run_TIMESTAMP.json
```

`READY_SHADOW` requires all requested leagues' descriptive stages and
shadow forecasts (or official final skip) to pass. `PARTIAL` retains
validated sections, `BLOCKED` means none passed. All incomplete runs exit
nonzero and report the exact blocked stage. A provider scoreboard is
separate from the certified NBA baseline; do not call current roster
players' earlier NBA performances counted fantasy lineup contributions.
On late/early game days, schedule/coverage gates can block forecasting;
do not loosen them to manufacture a result.

### Private retention and evaluation

Every successful new forecast is a hash-addressed private shadow receipt
with exact evidence. Save the ZIP in a private Library or other authorized
private store; private receipts must never appear in repository commits,
CI logs, issues, public GitHub artifacts or PR descriptions.

```bash
python scheduled_analysis.py export --archive private/shadow/ARCHIVE_ID \
  --zip private/Conditional_Shadow_ARCHIVE_ID.zip
python scheduled_analysis.py restore --zip /path/to/private/archive.zip \
  --shadow-dir private/shadow
python scheduled_analysis.py pending --shadow-dir private/shadow \
  --out private/pending_TIMESTAMP.json
```

Verify and restore all available unevaluated receipt ZIPs (including the
Phase 6.2 Week 9 archive). ZIP restoration checks exact expected file names,
size, hashes and archive identity; archived code is never executed. The
pending inventory groups by exact league, week, and both teams, including
the earliest available prospective receipt. Fetch matching historical
week summaries from Flaim even when the current week rolled over. Include
only the original provider envelopes with real capture times in private
`{"finals":[{"captured_at_utc":"...","payload":{...}}]}`.
Use separate run-specific output names and keep the report privately:

```bash
python scheduled_analysis.py evaluate --shadow-dir private/shadow \
  --finals private/final_captures.json --out private/evaluation_TIMESTAMP.json
```

Nonfinal/missing outcomes remain pending; duplicate matching final
captures are blocked. The earliest available receipt is the primary
evaluation of each distinct matchup; other forecasts are separate
correlated observations, not independent accuracy samples. If earlier
archives are unavailable the primary designation is provisional. The
verified-start ledger remains untouched; do not fit the model or claim
calibration from a small number of matchup results.

### Deployment boundary

The GitHub collector runs on its existing schedule with public data only.
This worker needs a connected private caller to handle authorization,
data retrieval and private persistence; GitHub does not possess Flaim
credentials. Configure a daily shadow task after the evening collector,
using the user's time zone. The first scheduled execution must demonstrate
that connectors, certified artifacts, execution environment and private
archive persistence are accessible; scheduling alone is not a successful
unattended run. Until that and prospective official final evaluation are
verified, keep #5–#10 staged; no production merge or automated roster moves.

## Phase 6.4: Shadow streaming comparison and prospective accuracy aggregation

Two private read-only commands extend the scheduled workflow. They do not
promote the experimental forecast or streaming optimizer, modify a fantasy
roster, require the user's remaining-move count, or fit a model.

### Conditional streaming review

Capture one fresh ranked Flaim market response per selected league (up to
100 rows). Preserve the original response envelope and true capture UTC
time. The market file is
`{"market_schema_version":1,"markets":[{"league_id":"...","captured_at_utc":"...","payload":{...}}]}`.
Use the matching freshly created Phase 6.2/6.3 shadow archive; its original
conditional baseline, model code, certified source, roster and schedule
hashes must reconcile. Market capture must be within 10 minutes of the
matchup capture and fresh within 30 minutes.

```bash
python shadow_streaming.py --archive private/shadow/ARCHIVE_ID \
  --market private/market_capture.json --out private/streaming_TIMESTAMP.json \
  --trials 2000 --max-candidates 20
```

The comparison is deliberately limited to one hypothetical immediate
one-for-one swap, at most 20 market candidates by scheduled opportunities
and recent minutes, and at most three low-minute roster candidates.
It excludes waivers/unknown acquisition states, tagged agents, identity
conflicts, insufficient samples, and any player without a literal provider
position matching a roster slot. Market rows may have position labels
rather than future verified eligibility; never infer flex eligibility or
legal transactions from those labels. Provider availability is a snapshot,
not proof of a legal move. Unknown injury status is not healthy.

The default conservative drop protection excludes injury-tagged or IL
players, keepers, undroppable/noneditable or missing flags, history gaps,
recent minutes >=25 or season minutes >=28, and the top 40% of either
season or last-ten certified per-game category-z-score cohorts (ties
protected). This is a heuristic, not a long-term fantasy-value model.
A HOLD is a successful result when no drop clears protection or no slot
fits. Do not bypass protection to generate an action. The retained primary
HOLD assignments are fixed and the provider remaining-games volume cap
remains a heuristic. Model comparisons use the same player/opponent random
draws per alternative; rankings report win-frequency and expected category
gain, paired simulation error and category-level trade-offs. The best
counterfactual is NOT a verified recommendation; no acquisitions are made.
The user's personal remaining-move budget is not requested or inferred.

### Prospective aggregate accuracy

Use the verified private shadow archive collection and original official
final provider captures. For older captures, pass one or more previous
private evaluation reports (Phase 6.3 or Phase 6.4); the engine revalidates
their embedded raw final provider capture instead of trusting stored metrics.
Only identical league/week/team finals can score a forecast. Duplicate
captures and repeat daily forecasts do not multiply the sample. Conflicting
official final totals/leaders remain blocked until reviewed.

```bash
python shadow_accuracy.py --shadow-dir private/shadow \
  --finals private/final_captures.json \
  --prior-evaluation private/previous_evaluation.json \
  --out private/accuracy_TIMESTAMP.json
```

Group by league and exact model code/settings fingerprint. The earliest
available prospective receipt per matchup is primary. Per group: distinct
matchups, finalized/pending count, multiclass Brier score, log loss, modal
accuracy, reliability bins, paired current-leader baseline comparison and
native-unit category errors/interval coverage. With zero finals, accuracy
metrics are null, not zero. Other same-matchup forecasts are correlated,
and multiple leagues should not be pooled as independent observations.
Thirty distinct scored finals per league/model and positive paired baseline
Brier skill are a conservative *review* threshold, not automatic promotion;
a single regular season may not furnish enough observations. No calibration
or fit is authorized by an operational first-final test. Accuracy requires
retaining available private receipts, including earlier ones; if any were
lost, primary selection is provisional.

Both stages are private UAT. A connector caller can fetch the new market
snapshots after each successful daily capture, run the commands and store
the output privately. Actual final outcomes, unattended execution, formal
model performance and verified legal move constraints remain independent
gates. No simulated gain can unlock a transaction or change the verified
optimizer's existing requirements.

## Phase 6.5: Release readiness and recovery drill

The release checker is read-only, runs in a separate private temporary
directory, and always returns `promotion=KEEP_STAGED` and
`production_approved=false`. It does not merge, deploy, fit a model, enable
verified forecasts, or authorize moves. A failed operational audit does
not stop supported scoreboard/post-game reporting.

Build an expected private receipt inventory from an authorized Library
listing and prior saved receipt IDs. Include the original Week 9 ZIP
(the archive ID is inside its receipt), plus every relevant subsequent
ZIP. Obtain the actual bytes from Library and compare retained hashes
where available. The manifest is
`{"receipts":[{"archive_id":"<64 hex>","zip_path":"private/...zip","zip_sha256":"<64 hex>"}]}`.
The audit restores each ZIP in isolation, checks its expected ID and every
evidence hash, and refuses to clear recovery if any expected file is missing,
wrong, duplicated, or corrupt. Unknown missing historical archives cannot be
proven absent: the earliest primary remains provisional if inventory is incomplete.

Collect actual connector observations directly, never manufacture a passing
run record. The private observations JSON is
`{"ci":{"repository":"Borgz824/nba-fantasy-data","queried_commit":"<exact SHA>","event":"pull_request","workflow_runs":[...]}, "automation":{...}}`.
Use the actual GitHub exact-commit workflow runs array and the actual saved
Daily NBA Fantasy Analysis task object including run_details. Local JSON is
caller-attested evidence, not a signed platform attestation. GitHub CI requires
the latest matching Validate Fantasy Data run to have succeeded.

For a genuinely scheduled successful run, save the full private daily report
in Library and recover the new receipt from Library before generating this
marker (do not emit it for inline/manual UAT or a partial run):

```bash
python release_readiness.py marker --report private/run_TIMESTAMP.json \
  --archive private/restored/ARCHIVE_ID --commit EXACT_STAGED_SHA
```

Include the emitted line verbatim in that scheduled result. It binds the
candidate SHA, two-league READY_SHADOW report and archive ID. For the audit,
retrieve that exact daily report and actual task run record: completed,
matching result/run IDs, no failure/truncation/action-required, scheduled
at an approved hourly Asia/Manila condition-watch occurrence on or after
the first-due anchor, report issued during that run, and matching marker. The
saved hourly DTSTART and recurrence must match the approved anchor. The
primary report must bind a revalidated completed-slate trigger. A later quiet
poll does not prove execution; only the actual matching historical completed
run/result, if available, qualifies. Separate pre-game/exception checks and
inline runs cannot clear the primary scheduled-execution gate. The checker
does not independently authenticate connector snapshots or certify that
a run was unattended; the authorized caller must not submit manual runs
as scheduled evidence. An absent receipt is blocked, not assumed success.

```bash
python release_readiness.py audit --manifest private/inventory.json \
  --observations private/observations.json --commit EXACT_STAGED_SHA \
  --task-id SAVED_TASK_ID --first-due 2026-12-23T00:00:00+08:00 \
  --scheduled-report private/run_TIMESTAMP.json \
  --finals private/final_captures.json \
  --prior-evaluation private/prior_accuracy.json \
  --out private/readiness_TIMESTAMP.json
```

The scheduled-report, finals, and prior-evaluation arguments are optional
when these have not yet been observed. Exit 2 is expected while gates
remain blocked; read the private output rather than treating it as a crash.
The operational review requires exact-candidate passing CI, complete
private recovery, at least one matching real scheduled execution, and an
independently captured official prospective final in each league. Statistical
review separately requires 30 distinct evaluated outcomes per latest
available league/model fingerprint with positive paired Brier skill, no
conflicts, and a complete supplied archive inventory. This is a conservative
review threshold, not proof of calibration; weeks within a league may be
correlated. No production decision is automatic. Future counted starts,
legal transactions, separate production approval, and any missing data
remain separate blocked gates. Collector/store/performance remain the
approved production stages; all forecasting and optimizer changes remain
staged pending explicit review.


## Phase 6.6: Fantasy GM operating cadence

The former 14:00/16:30 primary/retry schedule is superseded by Phase 6.7.
Only analyze a completed Eastern NBA slate covered by a freshly certified release.

A separate schedule-aware pre-game and exception monitor may check hourly.
Resolve actual NBA tipoffs in Manila time (including early weekend and holiday
games), target a single pre-game report about 60–90 minutes before the slate's
first tip where possible, and issue only material, new availability changes
affecting our rosters or previously reviewed opportunities. Hourly polling is
best effort; never guarantee exact pre-tip delivery or immediate scratch alerts.
Check relevant tipoffs and current provider eligibility, never infer legal
starts or transaction permissions. If no certified current release is available,
provide only supported lineup/scoreboard/status information and explicit unknowns.
Do not backfill a prospective prediction after tip-off or treat a retry as a new
independent matchup. Keep private state and evidence in the user's Library;
suppress duplicate alerts and reports. No automatic acquisitions, drops, or
lineup moves, no changes to production data publication, and no automatic
promotion. The existing official final and statistical review gates still apply.


## Phase 6.7: Condition-based post-game trigger

The post-game automation checks hourly and publishes only at the first
observed opportunity after both independent slate completion and validated
same-slate public collector output. There is no fixed 14:00 analysis or
16:30 retry. This is polling, not a real-time trigger; a collector delay,
GitHub Actions scheduling delay, or missing source may delay the report.
The production collector continues to publish only fully certified releases.

Capture a fresh schedule summary from an authorized NBA schedule source for
NBA Eastern today minus three calendar days through today (include each
stable game ID, scheduled UTC time, actual status, and home/away team alias).
Cross-check against the official NBA schedule. Preserve actual source
generation timestamp. Never infer final from elapsed time. Normalize the
response to the documented private `{"date_from":"...", "date_to":"...",
"generated_at":"...", "games":[{"id":"...", "scheduled":"...",
"status":"closed", "home":"BOS", "away":"NYK"}]}` shape. Create
`{"delivered_dates":["2026-12-21", ...]}` from actual previously delivered
post-game reports and private Library day-specific receipts; the Dec 21 ET
on-demand report was already delivered but is not unattended evidence.
Look up the exact `GM_Postgame_<NBA_ET_date>.json` before every full run
and immediately before creating a durable successful report. Keep the
inventory private; if unavailable, fail closed rather than duplicate.

```bash
python postgame_trigger.py inspect --schedule private/slate.json   --delivered private/delivered.json --out private/slate_status.json
python postgame_trigger.py authorize --schedule private/slate.json   --delivered private/delivered.json --certified-dir private/certified   --out private/authorization.json
```

Inspect picks the latest started Eastern slate. Scheduled/live/unknown games
block it; explicitly excluded postponed/cancelled games are accounted for,
not presented as final. The selected slate must contain at least one final.
Do not fall back to an older slate when a newer slate is incomplete. A duplicate
date or no started slate stays quiet. Only obtain the exact-main successful
collector artifact for a completed slate. Authorize independently matches the
slate counts and normalized final team pairs to the certified manifest and
verified database, verifies the existing eight-file integrity/freshness gate,
and checks date coverage and supplied delivered inventory. Missing/incomplete
or mismatched sources block the run. The caller must use actual authorized
GitHub run/artifact observations and retain provenance; the gate checks
local certified data, not a cryptographically signed GitHub attestation.

After authorized source and fresh provider captures, run ordinary
`scheduled_analysis.py daily` and streaming/accuracy as before. Bind the
exact authorization to the raw report, without changing its analysis.

```bash
python postgame_trigger.py bind --report private/run_TIMESTAMP.json   --authorization private/authorization.json --out private/bound_TIMESTAMP.json
python release_readiness.py marker --report private/bound_TIMESTAMP.json   --archive private/restored/ARCHIVE_ID --commit EXACT_STAGED_SHA
```

Save a full report for a successfully analyzed slate once under the exact
Library title `GM_Postgame_<NBA_ET_date>.json`; do not register a source-blocked
poll as delivered. If both post-game sections are ready but forecast is
blocked, deliver valid post-game sections with honest forecast limitations,
deduplicate by slate, and do not issue a marker. The marker is valid only for
both-league READY_SHADOW and requires recovered archive, bound trigger,
exact candidate, and actual scheduled result; it revalidates the authorization
against the archived public bytes. Quiet polls and manual executions do not
qualify. Before the full run, if a latest slate is not complete, there is no
matching certified release, or a successful receipt already exists, don't
produce another full analysis. Report a persistent meaningful data blocker
once, then stay quiet and retry on future checks when evidence changes.
Pre-game and exception monitoring remains independent and no longer triggers
post-game recovery. No change to financial or other automations, no roster
mutation and no automatic merge or production promotion.


## Phase 6.8: Bounded condition-watch dispatch timing

An hourly condition watch can be dispatched before its nominal scheduled
occurrence. Release review accepts a recorded start up to **20 minutes early**
relative to the exact scheduled occurrence (inclusive), using the connector's
unaltered timestamps. This is an explicit bounded compatibility allowance,
not a change to the hourly cadence, not a pre-game/report timing target, and
not authority to infer a completed slate. The nominal occurrence must still
lie on or after the approved Asia/Manila hourly anchor, both the actual run
and result must refer to that occurrence and matching run ID, and the actual
start, report issue, result creation, completion and audit times must satisfy
the existing chronology checks. In particular, a result cannot predate its
report, and the run may have actually completed before its nominal slot.
A start more than 20 minutes early, wrong task/slot, failure, missing result,
wrong candidate marker, invalid receipt or report outside the actual run
remains blocked. Delayed starts are still subject to the existing matching
run/slot and chronology checks. Review output records the actual start offset.

This changes only the release audit's timing interpretation. It does not
change schedule or trigger execution, collector authorization, archive hashes,
post-game deduplication, private evidence, model or transaction gates.
The existing marker remains bound to its original exact candidate SHA;
an audit under a different candidate must not reuse that marker as fresh
candidate evidence. Existing approved monitors remain on their pinned SHA
until an explicit replacement is approved. No automatic production promotion.
