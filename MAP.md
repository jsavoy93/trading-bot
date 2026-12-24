# MAP.md — Trading Bot Repo Map

Quick orientation for agents working in this repository. Keep entries
short; link files, not paragraphs.

## Core runtime
- `src/core/smart_bot.py` — SmartTradingBot: analysis cycle
  (`run_analysis` ~:6503), BUY/SELL execution (`execute_trade`),
  portfolio actions (`execute_portfolio_actions` ~:8699→ now
  `get_allocation_budget_view` reporting), sell scan
  (`analyze_current_positions_for_selling`), rotation
  (`get_position_scores`).
- `src/core/allocation_policy.py` — REBAL-40-50-10 pure-math allocation
  policy (Josh, 2026-11-25; supersedes the 2026-11-09 REBAL-60-30-10
  split): budget/cash-floor math, swing-runner attribution (order-label
  prefixes + runner SQLite DBs, read-only), ledger-proven ownership
  (FILLED rows only), position classification (OWN / SWING /
  UNATTRIBUTED; unattributed = untouchable but budget-counted).
  GFCASH-BIL: a `SLEEVE` verdict for sleeve-owned cash instruments —
  only `SLEEVE_SAFE_SYMBOLS` (BIL) qualify, proven by the runner's
  read-only sleeve state file (`read_sleeve_cash_state` /
  `sleeve_cash_qty`; env `GAPFADE_SLEEVE_BIL_STATE`, default
  `/root/trading-data/gapfade-midcap-paper/bil_sleeve_state.json`,
  payload `{"bil_symbol": "BIL", "bil_qty": N, "day": ...}`; order labels
  are NOT evidence — once the BIL MOO fills the order is closed). Sleeve
  qty is capped at min(file qty, broker qty), any excess is UNATTRIBUTED;
  a sleeve symbol the main bot's ledger also proves is OWN instead (ledger
  wins); sleeve market value is reported as `sleeve_mv` and is never part
  of `long_term_book_mv`. Flag OFF / missing state file => no sleeve
  verdicts, identical to main.
  The state file is STALE (=> ignored) when `day` is missing/malformed or
  older than 5 calendar days (America/New_York); `updated_at` is informational.
  `DEFAULT_SWING_ORDER_LABEL_PREFIXES` = `sl_short-` (C4), `rsi2-`
  (RSI(2)), `gf_mid-` (GAPFADE midcap). `normalize_swing_order_label_prefixes`
  widens a persisted value that exactly equals a superseded shipped default
  (`LEGACY_SWING_ORDER_LABEL_PREFIXES`) to the current defaults; custom
  lists and malformed values are untouched / fail closed.
  REBAL-40-50-10 also ships `normalize_persisted_long_term_budget_pct`:
  a one-time, explicit, idempotent rewrite of a persisted
  `long_term_budget_pct` that exactly equals the old shipped default
  (`LEGACY_LONG_TERM_BUDGET_PCT` = 60.0) to the schema default (40.0)
  through `settings_service.save_typed`; custom/malformed values are
  untouched and a second run is a no-op. Called once from the bot's
  `_load_effective_strategy_settings`.
- `src/core/settings_service.py` — `STRATEGY_SETTINGS_SCHEMA` is the
  authoritative default source for every tunable (incl.
  `long_term_budget_pct` default **40.0**, `cash_floor_pct` default
  **10.0** — the remaining **50%** is the external short-term swing
  sleeve, `swing_order_label_prefixes`, `swing_runner_db_paths`);
  DB overrides applied via `load_effective_strategy_settings`.
  NOTE: `smart_bot.py` imports `core.*` (src on sys.path), i.e. a SECOND
  module instance of these files; patch both when a test needs the bot's
  objects.
- `src/core/market_calendar.py` — DB-GROWTH-FIX: DST-correct
  `America/New_York` market calendar (session 09:30–16:00 ET, 13:00 ET
  early closes, NYSE holiday lists for 2024–2027). Pure helper:
  `is_market_open`, `is_trading_day`, `ny_trading_date`,
  `ny_day_bounds_utc`, `retention_cutoff`.
  DB-GROWTH-FIX-4 pins the 2026/2027 sets to the official NYSE
  calendar: 2026-11-03 is not a holiday, Good Friday 2027 is
  2027-03-26, and there is no July 2 early close (2026-07-03 is a full
  closure, 2027-07-03 is a Saturday).
- `src/core/sleeve_positions.py` — Sleeve S (short-term) vs L ledger
  tagging. Non-authoritative; ownership questions go through
  allocation_policy instead.
- `src/database/sqlite_db.py` — trades ledger (`get_all_trades`), OBS-001
  decision_history/cycle_funnel tables.
- `src/analysis/portfolio_optimizer.py` — logs rebalance
  RECOMMENDATIONS only; never auto-executes.

### REBAL-40-50-10 runner sizing (reference, no live configs changed here)
- Sleeve shares are FIXED fractions of account equity and each runner has a
  FAIL-CLOSED hard total open-exposure cap at its own sleeve:
  - main bot 40% (`budget_room` / `max_buy_cost`);
  - C4 `sl_short-` 10% sleeve (`SLEEVE_EQUITY_FRAC`,
    `experiments/strat_023/live_paper_runner.py`), enforced by
    `position_qty` + the sleeve-total check/entry-loop queries;
  - RSI(2) `rsi2-` 10% sleeve (`RSI2_SLEEVE_PCT`,
    `--sleeve-pct` in `experiments/swing_paper/deploy/run_daily.sh`
    (live copy: /root/deploy/rsi2-swing)), enforced
    by `size_rsi2_position` over `rsi2_open_notional`;
  - GAPFADE `gf_mid-` 30% (`DEFAULT_SIZE_FRACTION` 0.03 per entry x
    `MAX_OPEN_POSITIONS` 10, `TOTAL_EXPOSURE_CAP_FRACTION` 0.30), enforced
    by `rules.total_cap_remaining` over
    `runner.open_notional` (positions + submitted unfilled buys).
- Worst case: 40 main + 10 + 10 + 30 = 90% deployed, 10% cash floor
  reserved. An unreadable exposure makes that runner place NO entry.

## Conventions that bite
- Tests build bots via `SmartTradingBot.__new__` and stub every method
  `execute_trade` calls — new checks must be added to the SimpleNamespace
  helpers in tests/test_exec_003_1_trade_persistence.py,
  tests/test_sleeve_p1_tagging.py, tests/test_smart_bot_decision_paths.py,
  and to `TestExecuteTradeTraceCollection._make_bot` in
  tests/test_obs_001_phase_a_decision_snapshot.py (plus its NOT-RUN
  count literal).
- OBS-001: `OBS_001_EXECUTION_CHECK_ORDER` is asserted against a
  hard-coded tuple in test_obs_001_phase_a_decision_snapshot.py.
- `tests/test_strat026_shadow.py::test_units_not_installed` asserts the
  HOST has no systemd units installed — fails on machines where the
  RSI(2) shadow units are deployed; pre-existing, environmental.

## NOBUY-FIX-001 (no-buy hygiene)
- `src/core/smart_bot.py` — `check_liquidity` uses the real bid/ask spread
  (Fix 1). Fix 2 is TWO ZERO-API stages:
  (a) `get_all_us_symbols()` drops only warrants/rights/units via the pure
  O(1) `is_junk_security` string match — it makes NO `get_market_data()`
  calls, so it stays safe over the ~10k-symbol universe;
  (b) the `universe_min_price` floor (default `UNIVERSE_MIN_PRICE_DEFAULT`
  = $5, tunable via `universe_min_price` in `STRATEGY_SETTINGS_SCHEMA`) is
  enforced in `analyze_multi_timeframe()` / `analyze_symbol()` right after
  `price = latest['close']`, via the pure `_passes_price_floor_value(price)`
  (fail-open on missing/non-finite price). A sub-floor symbol returns
  `_price_floor_ineligible_result()`: HOLD, no scoring, flagged
  `universe_price_floor_ineligible` so `_build_decision_snapshot()` records
  `strategy_eligible=False` with reason "below universe price floor"
  (outcome `HOLD_INELIGIBLE`). Never add a per-symbol price fetch to the
  universe scan.
  `_format_hold_log_line`, `_safe_float`, `_bollinger_position_pct`,
  `_volatility_tier_from_atr_pct` back both HOLD/WEAK log paths, and the
  MTF/single-timeframe `analysis_result` now carries
  `macd`/`bb_upper`/`bb_lower`/`bb_pos`/`vwap_distance`/`volatility_tier`/
  `atr_pct` (Fix 3); `_maybe_cleanup_cooldowns` gates cooldown cleanup on
  100 research writes or an hourly floor (Fix 4).
- `src/database/sqlite_db.py` — `cleanup_old_cooldowns` returns the number
  of deleted rows and logs INFO only when rows were removed (Fix 4).
- Tests: `tests/test_nobuy_fix_001_{liquidity,universe,hold_log,cooldown_cleanup}.py`.
- `src/brokerage/mock.py` — `MockAsset(name=...)` for the junk-filter tests.

## Database growth controls (DB-GROWTH-FIX-3, observability-only)
- `src/core/smart_bot.py` — `_decision_history_writes_allowed` (closed
  market), `_should_suppress_decision_row` (unchanged HOLD),
  `_maybe_run_retention_prune` (once per NY day, closed market only),
  `run_decision_history_retention_prune`.
- `src/database/sqlite_db.py` — `get_latest_decision_history`,
  `_archive_decision_history_rows` (gzip JSONL, all columns),
  `_count_archive_rows` (read-back verification),
  `prune_decision_history` (small batches, children before parents,
  archive verified BEFORE delete).
- `src/core/settings_service.py` — `Database Growth` settings group:
  `decision_history_market_hours_only`,
  `decision_suppress_unchanged_holds`,
  `decision_snapshot_score_tolerance`,
  `decision_history_retention_days` (default 30),
  `decision_history_prune_enabled`,
  `decision_history_prune_batch_size`,
  `decision_history_archive_dir` (default `research_data/db_archive`).
- Suppression applies ONLY to the `HOLD_INELIGIBLE` outcome and only
  against the LAST stored row for that symbol. There is NO same-day
  heartbeat exception. BUY/SELL/other outcomes are always persisted.
  Any lookup/calendar error falls back to writing the full row.
- DB-GROWTH-FIX-4: the closed-market control is OUTCOME SPECIFIC. While
  the market is closed only `HOLD_INELIGIBLE` and `SKIPPED_INVALID_DATA`
  rows are skipped; every BUY/SELL outcome and its
  `decision_gate_evaluations` / `decision_execution_checks` children are
  always persisted.
- DB-GROWTH-FIX-4: the retention prune writes a SEPARATE gzip JSONL
  archive per table (`decision_history`, `decision_gate_evaluations`,
  `decision_execution_checks`; all columns, BLOBs base64-encoded) in a
  dated sub-folder of the archive dir (default
  `research_data/db_archive` beside the resolved database path). Each
  archive is written, closed, fsynced, read back and its line count
  verified before that table's rows are deleted. No usable archive dir
  => `archive_dir_unavailable` and no rows are deleted. The nightly cap
  is `decision_history_prune_max_rows_per_night` (default 200000, batch
  size 5000) and the prune is skipped with a warning below 2 GB free.
  DB-GROWTH-FIX-5: that max-rows setting is the ONLY nightly limit — the
  batch count is derived from it (`ceil(max_rows / batch_size)`); the old
  hidden 10-batch cap stopped the prune at 50 000 rows.
- Tests: `tests/test_db_growth_fix_acceptance.py` (8 acceptance criteria),
  `tests/test_db_growth_fix_5.py` (no hidden batch limit, direct + bot path),
  `tests/test_db_growth_fix_hold_suppression.py`,
  `tests/test_db_growth_fix_market_calendar.py`,
  `tests/test_db_growth_fix_4.py` (calendar pin, outcome-specific
  closed-market writes, per-table archives, prune cap, disk guard).
  All use temporary databases; the production `trading_bot.db` is
  fail-closed.

## Ledger backfill (PAPER-only)
- `scripts/backfill_symbol_fills.py` — LEDGER-BACKFILL-001: backs up
  broker-confirmed FILLED trades that are missing from the ledger, using
  REAL Alpaca PAPER order history. Dry run by default; a write needs BOTH
  `--apply` AND `--db`. PAPER only (no live escape flag), broker access is
  read-only, timestamped backup before every write, post-write
  verification, and fail-closed quantity reconciliation via
  `allocation_policy.own_net_qty_from_ledger_rows`. Swing fills (`sl_short-`,
  `rsi2-` labels, or ids present in a runner DB) are excluded.
- `tests/test_ledger_backfill_001.py` — regression suite for the tool plus
  the case-insensitive `_broker_position_qty` symbol match.

## Experiments (paper-only, separate state)
- `experiments/gapfade_midcap_paper/` — GAPFADE-MIDCAP-PAPER: S&P 400
  gap-fade experiment (gap <= -4% pre-market, profit-at-open / 2xATR14
  close stop / 3-day cap exits, two shadow trades per entry). PAPER only;
  labels `gf_mid-*`; state under /root/trading-data/gapfade-midcap-paper.
  `rules.py` (pure decisions), `guards.py` (paper guard, exit 2),
  `news_filter.py` (GFNEWS-002 no-overnight-news entry filter: SEC
  EDGAR `filings.recent` minus EXCLUDED_FORMS 3/4/5/144/13F*, plus
  yfinance `upgrades_downgrades` down/lowers; window = prior TRADING
  day 16:00 ET to 09:30 ET on the entry day, both ends in; fail
  closed — unreadable source = skip the name; read-but-empty = allow;
  wired in `runner.plan_morning` step 2b, AFTER earnings, BEFORE
  `rules.rank_candidates`; gap-gated (only candidates passing
  `rules.is_gap_signal`, the 4% gate `rank_candidates` uses, are checked;
  non-gappers pass through untouched and drop as `no_signal`);
  overall deadline `NEWS_CHECK_DEADLINE_ET` 09:26 ET — remaining
  unchecked candidates skip as `news_source_unreadable_deadline`;
  the filter call is try/except — any unexpected error skips all new
  gap-fade entries for the pass as `news_source_unreadable_error` (exits
  still planned; `plan_morning` never crashes on the filter); a missing
  per-symbol verdict skips as `news_verdict_missing`; yfinance leg bounded
  per call (`YF_CALL_TIMEOUT_S` 20 s, daemon thread + join, timeout =
  unreadable); flag `GAPFADE_SKIP_OVERNIGHT_NEWS`
  (default ON, `--no-skip-overnight-news` off); tests
  `tests/test_gapfade_news_filter.py`),
  `alpaca_news_shadow.py` (GFNEWS-SHADOW: LOG-ONLY research snapshot of
  Alpaca's news feed for every gap-down candidate GFNEWS-002 saw, allowed
  AND skipped; flag `GAPFADE_ALPACA_NEWS_SHADOW` default OFF; runs from
  `runner._alpaca_news_shadow` AFTER `execute_morning` submitted the OPG
  orders, never raises, never changes an order/decision; one jsonl line
  per candidate in `<state-dir>/alpaca_news_shadow.jsonl`; ~20 s budget,
  failure => `alpaca_ok=false`; offline analyzer
  `analyze_alpaca_news_shadow.py` splits bought trades by n_articles>0
  vs 0 using report_pnl's net model; tests
  `tests/test_gapfade_alpaca_news_shadow.py`),
  `bil.py` (GFCASH-BIL: idle-cash parking in BIL, T-bill ETF; flag
  `GAPFADE_PARK_IDLE_IN_BIL` default OFF, `GAPFADE_BIL_CASH_BUFFER_PCT`
  default 3; park target = held BIL + floor((sleeve idle cash - buffer) /
  price), so re-parking after exits uses cash net of BIL value, negative
  idle cash sells BIL to fund, MOO sell funds buys first;
  `kind="bil"` records never enter positions, the 3-name cap, exits,
  stops or P&L; every order logs `BIL_ORDER`; sleeve BIL qty reported to
  the main bot = min(broker BIL, sleeve ledger) and written by the runner
  after reconcile to the read-only sleeve state file
  (`write_sleeve_state`; env `GAPFADE_SLEEVE_BIL_STATE`, default
  `<GAPFADE_MIDCAP_STATE_DIR|/root/trading-data/gapfade-midcap-paper>/bil_sleeve_state.json`,
  atomic replace, never raises; consumed by the main bot's
  `allocation_policy`, see the SLEEVE verdict above);
  payload always carries `day` (NY trading date) + `updated_at` (UTC);
  readers ignore it after 5 calendar days.
  tests `tests/test_gapfade_bil.py` + `tests/test_gapfade_bil_fixes.py` +
  `tests/test_gfcash_bil_sleeve_classification.py`),
  GAPFADE-PARK-SPY (extends GFCASH-BIL): `GAPFADE_PARK_SYMBOL` default
  `BIL` -> `SPY` parks idle cash in SPY (`parking_symbol`,
  `prior_parking_symbol`: with SPY current, the prior instrument is BIL;
  `prior_parking_qty(..., symbol=SPY, prior_symbol omitted)` returns
  `(BIL, min(ledger, broker))` so a switch flattens only sleeve-owned BIL);
  `GAPFADE_SIZE_FRACTION` default 0.03, `GAPFADE_SLEEVE_CAP_FRACTION`
  default 0.30, `GAPFADE_SHRINK_TO_FIT` default OFF (shrunk names labelled);
  the parking instrument is excluded from the 3-name cap, exits, stops and
  P&L; usable capital/`buying_power` is cash-based and excludes remaining
  non-sleeve positions (C4 MDT, RSI2, CMA, BBB); unreadable sleeve position
  details fail closed (equity/buying_power = 0). Env unset => BIL, 3%, 30%,
  shrink OFF, byte-for-byte legacy behaviour. Drop-in systemd snippet for
  Josh's approval only, committed nowhere active. Tests
  `tests/test_gapfade_spy_park_resume.py` (plus the GFCASH-BIL tests above),
  after-close reconcile of BIL fills/partials into `kind="bil"` intents
  (`execute_after_close` step 4b, `summary["bil"]`),
  `runner.py` (CLI, dry run default), `state.py`, `broker.py` (part-2
  boundary, stubs). Order TIF (GAPFADE-DAY-ORDERS): env `GAPFADE_ORDER_TIF`
  = `day` (DEFAULT, paper: OPG is cancelled ~30 s after the open by the
  paper engine) or `opg`; invalid/empty fails closed
  (`alpaca.OrderTifError`) before any submit; read only by
  `alpaca.resolve_order_tif()`, used by `broker._submit` for entries,
  exits and BIL parking. A DAY fill after 09:30 ET is a normal fill;
  expired/unfilled DAY => missed, never chased; fills log
  `FILL_SLIPPAGE` (`_log_fill_slippage`, fill vs `official_bar` open,
  null when the bar is not yet available). Tests
  `tests/test_gapfade_day_orders.py`, `report_pnl.py` (real vs both shadows PnL from this
  trial's state.json; `--cost-bps` per side, default 27), `early_stop.py`
  (flag only: records a trip in state.json, manages no process;
  `--record`), `systemd/` (USER-unit templates, committed disabled:
  timers `[Install] WantedBy=timers.target`, services none;
  `WorkingDirectory=/root/strat-gapfade`, the post-merge checkout; install
  steps in the README are NOT EXECUTED). Tests:
  `tests/test_gapfade_{rules,guards,passes,runner,report,early_stop,broker,membership}.py`
  plus `tests/test_gapfade_holiday_guard.py`
  plus `tests/test_gapfade_systemd_units.py` (unit templates: ExecStart uses
  `/root/strat-gapfade/.venv/bin/python`, services stay un-enableable).
  S&P 400 membership (`membership.py`): PRIMARY Wikipedia
  `List_of_S%26P_400_companies`, FALLBACK `slickcharts.com/sp400`, both
  parsed from the Symbol column with stdlib `html.parser`; 380-420 unique
  symbols required or the source is skipped; cached `sp400_members.txt`,
  cache only used within 10 days and with a LOUD stale warning, else
  `MembershipError` (fail closed). The old SSGA MDY CSV is dead (404) and
  iShares IJH is 403 from this box — do not reintroduce them.
  Tests: `pytest tests/test_gapfade_*.py -q` with `/usr/bin/python3`'s
  pytest (the runner venv has no pytest).
  Holiday guard (fail closed): BOTH real passes read today's session from
  `GET /v2/calendar` via the existing client before any data load
  (`runner._market_calendar` / `runner._holiday_guard`). A non-session day
  logs one line naming the day and exits 0 with zero orders; an unreadable
  calendar exits 1 with zero orders. `_resolve_day()`'s last-trading-day
  fallback never decides the order day (both builders also refuse when the
  resolved date != today ET). "already ran" now STOPS submission (was
  print-only); `--force-pass` still overrides. `after_close` gates on the
  calendar's real close (13:00 ET on early closes), checked before inputs.
  The timer still fires Mon-Fri; the runner owns the holiday decision.
  GAPFADE-SNAP-FIX: market data uses Alpaca's v2 data API only —
  `GET /v2/stocks/bars` (daily) and `GET /v2/stocks/snapshots?feed=iex`
  (`alpaca.snapshot_prices`, batched `SNAPSHOT_BATCH_SIZE`=200 symbols
  per request; flat `{SYM: {latestTrade, minuteBar, prevDailyBar, ...}}`
  body). The beta `/v1beta1/stocks/snapshots` endpoint 404s and must not
  come back; `tests/test_gapfade_snapshots_v2.py` guards it (fixture
  `tests/fixtures/alpaca_v2_snapshots_iex.json`).
- `experiments/xdata226_paper/` — XDATA-226 (tight_decay): PAPER-only
  S&P 400 -3..-4% gap long paired with an S&P 500/400 same-SIC4 gap-up
  short; `strategy.py` (pure frozen logic: gap window (-0.04, -0.03],
  entry filters, short-peer selection, `spread_atr20`, decay exits,
  15-day cap), `sizing.py` (whole-share equal-dollar legs, `LEG_PCT`
  0.05, `MAX_OPEN_PAIRS` 6), `state.py` (JSON pair store, atomic writes,
  corrupt files quarantined, `DEFAULT_STATE_DIR`
  /root/trading-data/xdata226-paper), `alpaca_client.py` (paper-only REST
  client: `check_paper_base_url` refuses any non-paper URL, DAY market
  orders tagged `x226-`, `execute_pair` flatten guard, `collision_guard`),
  `edgar.py` (8-K look-back, SIC4, cached), `universes.py` (S&P 500/400
  constituent caches);
  `runner.py` = CLI entry point wiring those modules: subcommands
  `after-close` (~16:15 ET: refresh caches, evaluate the close against the
  tight_decay stop/profit target, mark exits, save state), `open-exits`
  (~09:30:15 ET: gap-through stop/target, Day 15 cap, marked pairs — both
  legs closed with DAY market orders), `open-entries` (~09:31:00 ET: S&P 400
  gap scan, $5 prev-close / $5M median dollar-volume filters, 8-K exclusion,
  same-SIC4 short peer, collision guard, equal-dollar sizing, paired
  execution); flags `--leg-pct` (0.05), `--max-pairs` (6), `--state-dir`
  (default /root/trading-data/xdata226-paper), `--dry-run` (log planned
  orders, submit nothing), `--base-url` (paper only, refused otherwise);
  `systemd/` = EXAMPLE service+timer templates for the three weekday ET
  schedules (`ExecStart` at /root/strat-xdata226, `OnCalendar` in
  America/New_York, systemd >= 242) — templates only, never installed or
  enabled; tests (134 -> 156):
  `python -m pytest experiments/xdata226_paper/tests -q`. Built in 3 parts;
  part 1 = strategy core + sizing + state, part 2 = alpaca client + edgar +
  universes, part 3 = runner CLI + tests + systemd templates.

## Alpaca data plan (ALPACA-FREE-DATA)
- `src/data/alpaca_data_plan.py` — single switch `ALPACA_DATA_PLAN`
  (`plus` default / `basic`; invalid fails loudly), `bars_params` /
  `bars_kwargs` (`feed=sip`, 16-min `end` clamp in basic), `quote_kwargs`
  (`delayed_sip`), per-process `RateLimiter` (`ALPACA_DATA_MAX_CALLS_PER_MIN`,
  basic default 180), `call_limited_with_retry` (bounded 429 retries),
  `fetch_multi_bars` (chunked paged multi-symbol bars, fail-closed per chunk).
- `experiments/_alpaca_data_plan_swing.py` — identical copy for the swing
  runner (keep byte-identical: `cmp` both files).
- `src/data/alpaca_sdk_prefetch.py` — per-cycle daily/hourly bar prefetch
  (basic only; chunked, fail-closed per chunk, per-symbol fallback).
- `scripts/compare_data_plans.py` — read-only plus-vs-basic history diff
  (market-data GETs only; tests `tests/test_compare_data_plans.py`).
- Gotcha: `src/data/` is `.gitignore`d — new modules need `git add -f`.

## External (read-only for this bot)
- C4 runner: /root/strat-swing (DB
  experiments/strat_023/live_paper.db, labels `sl_short-*`).
- GAPFADE midcap paper runner: /root/strat-gapfade (labels `gf_mid-*`;
  checkout with its own `.venv`; state under
  /root/trading-data/gapfade-midcap-paper). Attribution is order-label
  only — no runner DB is configured for it. GFCASH-BIL exception: the
  runner also writes `bil_sleeve_state.json` in that state dir (only when
  `GAPFADE_PARK_IDLE_IN_BIL` is ON; absent otherwise), the sole evidence
  the main bot uses for the BIL SLEEVE verdict — read-only, main bot
  unchanged when missing.
- RSI(2) runner: /root/deploy/rsi2-swing (labels `rsi2-*`; its
  logs/state.json contains unfilled dry-run shadow entries — do NOT
  trust for attribution).
- Live log/DB/.env: /root/.openclaw/workspace/trading-bot (never
  modify; DB reads via `mode=ro` URI only).
