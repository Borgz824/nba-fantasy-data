# NBA Fantasy Data

Free ESPN NBA scoreboard and box-score collector for 2026–27. Runs on GitHub Actions without an API key.

Outputs are uploaded as workflow artifacts: `player_game_logs.csv`, `games.csv`, `coverage.json`. The collector fails if any completed game's box score cannot be parsed, rather than publishing a misleading complete dataset.

Run manually: Actions → NBA ESPN Collector → Run workflow. Scheduled times are 05:30, 13:00, 15:30 and 20:30 Philippine time (21:30, 05:00, 07:30 and 12:30 UTC respectively). Schedules may be delayed.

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

**Schedule:** 05:30, 13:00, 15:30 and 20:30 Philippine time (GitHub Actions scheduling may be delayed). The additional 15:30 run is a recovery opportunity, not a guarantee. Early partial runs can exit successfully but publish diagnostics only. Historical release artifacts remain available for 30 days; diagnostic artifacts for 7 days. A valid artifact may be independently rechecked with a supplied historical date, but a stale artifact must be recollected or explicitly treated as historical.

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
