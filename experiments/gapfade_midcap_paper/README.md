# GAPFADE-MIDCAP-PAPER — paper-only gap-fade experiment (S&P 400)

PAPER-ONLY experiment runner. Separate from C4 (`sl_short-*`) and RSI(2)
(`rsi2-*`): it never exits or counts another bot's positions, uses its own
state file, and its orders carry the client_order_id prefix `gf_mid-`.

Status: **wired, NOT enabled** — frozen decision logic, guards, dry-run CLI,
state, shadow logging, the real-vs-shadow PnL report (`report_pnl.py`), the
early-stop **flag** (`early_stop.py`; config/file only, trips nothing) and
**disabled** systemd user-unit templates. The live path fetches its own data
(S&P 400 membership from Wikipedia, yfinance earnings, Alpaca PAPER
market data). No unit is
installed, enabled, started or restarted; nothing here is deployed. Paper
only.

## Frozen rule (do not tune)

- **Universe**: current S&P 400 members only, injected (never hardcoded).
  Skip names without a reliable prior close and expected open.
- **Earnings filter**: skip names with earnings on t-1, t or t+1 of the
  entry day; skip names with no earnings-calendar coverage.
- **Entry** (pre-market 09:20–09:28 ET): `gap = expected_open / prior_close
  − 1`; signal only if `gap <= −4.0%`. Rank by most negative gap. Max 3 new
  entries/day, max 10 open positions, skip names already held by this runner.
  Sizing = fixed fraction of paper equity (REBAL-40-50-10: 3%, was 1%);
  skip if the notional buys no whole share or buying power is insufficient.
  **Hard total cap**: total open + planned GAPFADE exposure never exceeds
  **30% of equity** (10 open x 3% = 30%). The check is fail-closed: if the
  current exposure cannot be computed (unreadable position, non-numeric
  value), no entry is placed.
- **Profit exit**: at the first later open strictly above the entry price,
  OPG sell that morning.
- **Stop**: close-based; level = `entry − 2 × ATR14[t−1]` (ATR14 as of the
  day *before* the entry day). After any daily close at or below the level
  (including the entry-day close) sell at the NEXT open (OPG). Documented
  honest divergence from the research, which exited at the triggering close
  (C4 documents its SMA5 next-open exits the same way).
- **Time cap**: 3 trading days, entry day = day 1, so day t+2 close → sell
  at the next open (t+3). Never hold past the cap.
- **Exit priority when several are due**: profit at the open → stop at the
  close → time cap (unit-tested).
- **Shadows**: for every real entry, two NOT-ordered shadow trades — one
  random earnings-clean S&P 400 name not already chosen, one random name
  from the same 60-day close-to-close volatility quintile; same entry day
  (official open) and identical exit rules. RNG is injectable (`--seed`).
- **Costs**: `rules.DEFAULT_COST_BPS_PER_SIDE = 27` bps per side
  (configurable). The research used **10 bps**; 27 is the more conservative
  assumption for mid-caps.

## Module layout

| File | Role |
|---|---|
| `rules.py` | Pure, I/O-free decision functions: gap filter, earnings skip, ranking/caps/sizing, exits + priority, ATR14 stop, shadow selection, costs, ET windows. |
| `guards.py` | Paper-only guard: `TRADING_BOT_PAPER_ONLY=1`, URL hard-locked to `https://paper-api.alpaca.markets`, kill-switch file, exit code 2. |
| `runner.py` | CLI. `--dry-run` is the DEFAULT (prints candidates, intended DAY buys/sells and shadows; zero orders). `--execute` is guarded. |
| `news_filter.py` | GFNEWS-002 no-overnight-news entry filter (SEC EDGAR + Yahoo analyst actions, fail closed). |
| `state.py` | Small JSON state store under `/root/trading-data/gapfade-midcap-paper/` (override `GAPFADE_MIDCAP_STATE_DIR` or `--state-dir`). Never the live DB. |
| `broker.py` | Part-2 boundary: `MarketData` / `Broker` protocols; part-1 stubs raise `NotWired`. |

## Guards (execute path only)

`--execute` exits **2** unless all hold:
1. env `TRADING_BOT_PAPER_ONLY=1`;
2. trading base URL is *exactly* `https://paper-api.alpaca.markets` (constant
   in `guards.py`, no override exists);
3. kill-switch file absent (`KILL_GAPFADE_MIDCAP_PAPER` next to `guards.py`,
   override `GAPFADE_MIDCAP_KILL_FILE`).

A **dry run never needs** `TRADING_BOT_PAPER_ONLY` (it places zero orders).
With no `--inputs` it reads live data from the sources below — S&P 400
membership (Wikipedia/Slickcharts), Yahoo Finance earnings via `yfinance` and
Alpaca PAPER market data — using the PAPER credential pair, and prints the
plan. Only `--execute` (order placement) requires the env, the locked paper
URL and an absent kill switch.

## Order time-in-force — `GAPFADE_ORDER_TIF` (default DAY)

Every order (entry buys, exit sells and BIL parking incl. flatten) is a
**market order** submitted by 09:28 ET with a configurable time-in-force:

| `GAPFADE_ORDER_TIF` | Meaning |
|---|---|
| unset | **`day`** — the default |
| `day` | DAY market order (case-insensitive) |
| `opg` | OPG market order (case-insensitive) |
| anything else / empty | **fails closed** (`alpaca.OrderTifError`) before any order is sent |

Why paper defaults to **DAY**: Alpaca's paper engine does not simulate the
opening auction — an OPG order fills at the current quote and is cancelled
~30 s after the open if it has not filled, which silently lost real paper
fills on 2026-12-03. A DAY order queued before 09:28 ET fills shortly after
09:30 ET; a fill at 09:31 ET is a **normal fill**, recorded as filled (never
chased). An unfilled / expired / cancelled DAY order in the after-close pass
is recorded as missed and never re-submitted.

A live account can set `GAPFADE_ORDER_TIF=opg` when the auction print is
what it wants. The fills are then compared with the official daily open and
logged as `FILL_SLIPPAGE` (`official_open` / `slippage` are `null` when the
daily bar is not available yet). Example drop-in (not installed):
`Environment=GAPFADE_ORDER_TIF=opg`.

Only `alpaca.resolve_order_tif()` reads the env var; `broker._submit` calls
it for every order, so entries, exits and parking share one setting.

## Trading-day (holiday) guard — fail closed

Both passes (`morning`, `after_close`) read **today's session from Alpaca's
`GET /v2/calendar`** through the existing PAPER client, before any market
data is loaded or any plan is built (`runner._market_calendar` /
`runner._holiday_guard`). The timer keeps firing Mon–Fri; the runner itself
decides whether the day is real.

| Situation | Behaviour | Exit |
|---|---|---|
| Today is not a calendar session (holiday, weekend) | ONE stderr line `"<day> is not an Alpaca trading day (holiday/weekend) - skipping, 0 orders submitted"`; no data load, zero orders, state untouched | 0 |
| Calendar unreadable (transport/auth error, empty list, non-list body, malformed row, session without open/close) | `runner: FAIL CLOSED - <reason>; no orders submitted`, zero orders | 1 |
| Resolved session date != today ET (belt and braces in both builders) | skips with zero orders | 0 |
| Pass already recorded for today (`passes[day][pass]`) | `"... already ran ... 0 orders submitted"`; **no order submission**; `--force-pass` overrides | 0 |
| `after_close` invoked before the session's real close | skipped, zero orders, no data load | 0 |

Why it exists: `_resolve_day()` falls back to the last trading day. On a
holiday that made "open" the prior day's last trade, and the old
"already ran" check only printed and continued, so a stale close-to-close
drop could submit real (paper) OPG buys. The calendar — never the fallback —
now decides the order day; there is no path where a guessed date reaches the
broker.

**Early close** (e.g. Fri 2026-11-27, 13:00 ET): the morning pass runs
normally. The after-close pass gates on the calendar's `close` time
(`close_early: true` → 13:00 ET, not 16:00), so it settles the true session
close from 13:00 ET and skips with zero orders before it.

Dry runs take the same gate: a holiday dry run prints the skip line and
places zero orders.

## Run

```bash
# live dry run (default): fetches S&P 400 membership, yfinance earnings and
# Alpaca PAPER data; places zero orders; no env var needed
python experiments/gapfade_midcap_paper/runner.py --pass morning

# offline dry run from a JSON fixture (no network)
python experiments/gapfade_midcap_paper/runner.py \
    --inputs inputs.json --pass morning --seed 1

# guarded execute (places DAY orders on the PAPER account; GAPFADE_ORDER_TIF=opg opts into OPG)
TRADING_BOT_PAPER_ONLY=1 python experiments/gapfade_midcap_paper/runner.py --execute
```

`inputs.json` keys: `day`, `trading_days`, `universe`, `prior_close`,
`expected_open`, `all_expected_opens`, `earnings` (symbol → ISO dates),
`eligible_clean`, `vols`, `equity`, `buying_power`; after-close pass needs
`day`, `trading_days`, `bars`.

## Sources (what a run and the report read)

All of it is this experiment's own paper data; the live `trading_bot.db`
is never opened by this experiment.

| Fact | Source | Notes |
| --- | --- | --- |
| Universe (S&P 400) | live: `membership.py` — PRIMARY Wikipedia "List of S&P 400 companies", FALLBACK Slickcharts `/sp400` (both parsed from the Symbol column, stdlib only); must yield 380-420 unique symbols or the source is skipped; cached `sp400_members.txt`, >10 days stale ⇒ refuse; offline: inputs JSON `universe` + `eligible_clean` | membership is FETCHED each run when live (cached), never hardcoded. The old SSGA MDY CSV is dead (HTTP 404) and iShares IJH is 403 from this box |
| Prior close, expected open (~09:20 ET) | live: Alpaca PAPER snapshot — `GET /v2/stocks/snapshots?feed=iex`, batched 200 symbols/request (`alpaca.snapshot_prices`, mapped in `marketdata.py`; `latestTrade.p`, then `minuteBar.c`); offline: inputs JSON `prior_close`, `expected_open`, `all_expected_opens` | a pre-market print is only a reference, never a fill |
| Official bars, ATR14 | Alpaca PAPER daily bars (`official_bar`, `true_ranges`) | ATR14 as of t−1; exits judged on official bars only |
| Earnings (t−1, t, t+1) | live: Yahoo Finance via `yfinance` (`earnings.py`, cached, refreshed ~daily); offline: inputs JSON `earnings` | no coverage ⇒ skip (fail closed) |
| Overnight news (GFNEWS-002) | `news_filter.py`: SEC EDGAR `company_tickers.json` (cached) + `data.sec.gov/submissions/CIK{cik:010d}.json` (`filings.recent` only) and yfinance `upgrades_downgrades`; offline: not applied (inputs JSON has no news) | window = prior TRADING day 16:00 ET → 09:30 ET on the entry day (both ends in); routine forms 3/4/5/144/13F* are not news; analyst `down`/`lowers` only |
| Volatility quintiles | live: Alpaca PAPER closes; offline: inputs JSON `vols` (60-day close-to-close) | vol-matched shadow: same quintile, nearest rank when empty |
| Trades, shadows, fills | this trial's `state.json` (`/root/trading-data/gapfade-midcap-paper/`, override `GAPFADE_MIDCAP_STATE_DIR` or `--state-dir`) | `closed[]`, `shadows[]`, `intents[]`, `early_stops[]` |

`report_pnl.py` reads **only** that `state.json` — `closed` (real) and
`shadows` (random_clean / vol_matched) — and prints trade count, win rate,
mean net/trade and cumulative net per group plus the edge of real vs each
shadow. Cost is per side: `--cost-bps` (default 27, the research used 10).

```bash
python experiments/gapfade_midcap_paper/report_pnl.py            # 27 bps/side
python experiments/gapfade_midcap_paper/report_pnl.py --cost-bps 10 --json
```

## No-overnight-news entry filter (GFNEWS-002)

The frozen research rule also requires that a gap-down candidate has **no
overnight news**. `news_filter.py` enforces it in `runner.plan_morning` at
step **2b** — after the earnings skip and **before** `rules.rank_candidates`,
so a skipped name never occupies a slot. The check is **gap-gated**: only
candidates whose gap passes `rules.is_gap_signal` (the same 4% gate
`rules.rank_candidates` applies) are sent to the news filter; non-gappers pass
through untouched and are dropped by ranking as `no_signal`.

**Overnight window.** A candidate for entry session day `e` is NEWS (skipped)
when it happened inside

```
[16:00 ET on the prior TRADING day  e-1 ,  09:30 ET on  e]      (both ends inclusive)
```

Monday's window therefore starts 16:00 ET on the preceding Friday.

**What counts as news.**

* **SEC EDGAR** — any issuer filing in `filings.recent` whose
  `acceptanceDateTime` falls in the window, except the routine forms in
  `EXCLUDED_FORMS` (`3`, `4`, `5`, `144`, their `/A` variants, and `13F*`).
* **Yahoo analyst actions** (`upgrades_downgrades`) — a downgrade
  (`Action == "down"`) or a lower price target
  (`priceTargetAction == "lowers"`) dated in the window.

**Fail-closed policy.** This filter can only *tighten* entries — it never
relaxes a BUY threshold. If a source cannot be **read** for a candidate
(HTTP/transport error, timeout, non-200, bad JSON, yfinance exception) the
name is **skipped** with `news_source_unreadable_sec` /
`news_source_unreadable_analyst`; an unreadable CIK map skips every name that
needs it (`news_source_unreadable_cik_map`). Three further fail-closed
reasons apply at the pass level:

* **Overall deadline.** Once the ET clock reaches
  `NEWS_CHECK_DEADLINE_ET` (09:26), the news check stops and every remaining
  unchecked candidate is skipped as `news_source_unreadable_deadline`.
* **Unexpected error.** The `news_filter` call is wrapped in
  `try/except Exception`; any unexpected error skips **all** new gap-fade
  entries for that pass as `news_source_unreadable_error` (logged). Exit
  sells are still planned, and `plan_morning` never crashes because of the
  filter.
* **Missing verdict.** A candidate with no per-symbol verdict is skipped as
  `news_verdict_missing`.

A source that *was* read and has no row for the name (no CIK mapping, or an
empty `upgrades_downgrades`) means NO-NEWS per the research rule — the name is
allowed.

**Config flag.** On by default. `GAPFADE_SKIP_OVERNIGHT_NEWS=0` (or
`--no-skip-overnight-news`) restores earnings-only behaviour; `=1` (or
`--skip-overnight-news`) forces it on. An unrecognised env value stays ON
(the filter can only tighten). Each pass logs `news_filter=on|off` once and the
morning event lists skipped symbols with their reason.

```bash
# default: filter ON
python experiments/gapfade_midcap_paper/runner.py --dry-run
# explicitly off (earnings-only), dry run
GAPFADE_SKIP_OVERNIGHT_NEWS=0 python experiments/gapfade_midcap_paper/runner.py --dry-run
```

**Known limits.** The SEC leg is fast and reliable; the yfinance analyst leg
queries live at ~09:20 ET and may be slow or rate-limited — a failure there is
treated as unreadable and fails closed (the name is skipped). The yfinance leg
is also bounded per call: `YF_CALL_TIMEOUT_S = 20` s (daemon thread + join; a
timeout counts as unreadable).

## Cash parking in BIL (GFCASH-BIL, paper only)

Park the sleeve's **idle cash** in BIL (1-3 month T-bill ETF) between
gap-fade trades. BIL is cash management, never a gap-fade position.

- `GAPFADE_PARK_IDLE_IN_BIL` — **default OFF** (unset / empty / `0` /
  `false` = today's behaviour byte for byte: no BIL orders, no new events).
  `1` / `true` / `yes` / `on` turns parking on.
- `GAPFADE_BIL_CASH_BUFFER_PCT` — percent of idle cash kept in cash, default
  `3` (0-100; anything else falls back to 3).

When ON: park target = idle cash - buffer, whole shares, MOO at the open.
On a morning with gap-fade buys, a BIL MOO **sell** is submitted **first**,
sized to cover the buys beyond the buffer; the buys themselves are never
skipped or shrunk (buffer + cash fund them exactly as before) and a failed
or short BIL sale only logs a warning. After exits settle, the freed cash is
re-parked at the next open. BIL lives inside the sleeve's 30% capital, is
excluded from the 3-name cap, entries, exits, stops and P&L, and every BIL
order is written to `events.log` as `BIL_ORDER` (side, shares, reason).
Without a BIL quote at decision time the park/re-park is skipped (gap-fade
trading is never blocked).

After the close, the `after_close` pass reconciles every BIL order with the
broker (`summary["bil"]`): the real filled qty / average price / status are
recorded on the `kind="bil"` intent, so a partial fill is a smaller holding
and a cancel is no holding; next morning's funding sale is capped at that
broker/ledger qty. BIL is never recorded as a position, and the pass is
idempotent (a recorded fill is left alone).

Regression tests: `tests/test_gapfade_bil.py` (flag off/on behaviour) and
`tests/test_gapfade_bil_fixes.py` (quote, submit isolation, partial-fill
reconcile, real-cash floor, rerun idempotency), run with
`/usr/bin/python3 -m pytest tests/test_gapfade_*.py -q`.

**Over-cap behaviour (no sell).** The runner clamps the sleeve's idle cash
at 0 (`max(0.0, cap - exposure - held * price)` in `_real_bil_fields`), so
the "sell BIL when idle cash is negative" branch in `bil.plan()` is
**unreachable in production**: when the sleeve is over its 30% cap it simply
**stops buying** BIL (no BIL sale is generated by that path); funding sales
for gap-fade buys are unaffected.

**Hand-off file and staleness.** With the flag ON, the `after_close`
reconcile writes `bil_sleeve_state.json` for the main bot with `bil_symbol`,
`bil_qty`, `day` (trading date, America/New_York) and `updated_at` (UTC).
Both readers (the main bot's allocation policy and the runner's own reader)
treat the file as **absent** when `day` is missing or older than **5
calendar days** — so turning the flag OFF lets the last written value expire
instead of shielding main-bot BIL forever (with the flag OFF the runner
does not write the file at all). Tests redirect `GAPFADE_SLEEVE_BIL_STATE`
(and the other state paths) to a tmp dir via `tests/conftest.py` and guard
that nothing under `/root/trading-data` is created or modified.

```bash
# default: OFF (identical to pre-GFCASH-BIL)
python experiments/gapfade_midcap_paper/runner.py --dry-run
# parking ON, 5% buffer, dry run
GAPFADE_PARK_IDLE_IN_BIL=1 GAPFADE_BIL_CASH_BUFFER_PCT=5 \
  python experiments/gapfade_midcap_paper/runner.py --dry-run
```

## SPY cash parking (GAPFADE-PARK-SPY, paper only)

Extends GFCASH-BIL: park the sleeve's idle cash in **SPY** instead of BIL.
Default (**unset env = BIL parking, unchanged**: same symbol, same 3% buffer
target, same 30% sleeve cap, shrink OFF).

- `GAPFADE_PARK_SYMBOL` — parking instrument, default `BIL`. `SPY` switches
  the park/re-park target to SPY (whole shares, MOO at the open).
- `GAPFADE_SIZE_FRACTION` — per-entry size fraction, default `0.03`.
- `GAPFADE_SLEEVE_CAP_FRACTION` — hard sleeve cap fraction, default `0.30`.
- `GAPFADE_SHRINK_TO_FIT` — default OFF. When ON, a candidate whose full
  size would exceed the hard sleeve cap is shrunk to the remaining room
  instead of dropped (labels name only the shrunk names).
- `GAPFADE_PARK_IDLE_IN_BIL` — master parking flag, still **default OFF**.

Semantics with SPY parking:

- The parking instrument is **not a gap-fade position**: it never counts
  against the 3-name cap, never generates exits/stops and never enters P&L,
  exactly like BIL.
- **Sleeve-owned qty only.** The runner sells at most
  `min(sleeve ledger qty, broker qty)` of the parking symbol. Parking
  shares the main bot also holds are never sold.
- **Switch flattening.** After switching to SPY, leftover BIL bought under
  the old default is the *prior* parking instrument: `prior_parking_symbol`
  = `BIL` while the current one is SPY, and `prior_parking_qty` (with
  `prior_symbol` omitted) returns `(BIL, min(ledger, broker))` so the
  sleeve flattens only its own BIL.
- **Usable capital** for morning buys excludes remaining non-sleeve
  positions (C4 MDT, RSI2, CMA, BBB): `buying_power`/usable equity is cash
  based, so those names are not counted as spendable.
- A missing ledger symbol on a `kind="bil"` record is read as `BIL` (the
  pre-SPY default).
- **Hand-off:** unreadable sleeve position details fail closed
  (`equity`/`buying_power` = 0 for that pass), never "all cash free".

Drop-in (NOT installed by this PR — for Josh to approve later), keeping the
existing `bil.conf` with `GAPFADE_PARK_IDLE_IN_BIL=1`:

```ini
# /root/.config/systemd/user/gapfade-midcap-morning.service.d/spy-park.conf
# and the matching after-close unit. Apply only after Josh approves.
# Keep the existing bil.conf (GAPFADE_PARK_IDLE_IN_BIL=1) in place.
[Service]
Environment=GAPFADE_PARK_SYMBOL=SPY
Environment=GAPFADE_SIZE_FRACTION=0.15
Environment=GAPFADE_SLEEVE_CAP_FRACTION=0.97
Environment=GAPFADE_SHRINK_TO_FIT=1
```

Tests: `tests/test_gapfade_spy_park_resume.py` (prior_parking_qty
sleeve-owned cap, flatten no-sell when sleeve owns none, missing
symbol=BIL, usable equity excludes non-sleeve MV, parking excluded from
exits, env-unset defaults) and
`tests/test_gfcash_bil_sleeve_classification.py` (SPY only attributed with
the sleeve state-file proof).

## Dry run and refresh

`--dry-run` is the default and places **zero** orders (state is still read,
nothing is written). It needs no `TRADING_BOT_PAPER_ONLY`:

```bash
# live data: S&P 400 membership + yfinance earnings + Alpaca PAPER, zero orders
python experiments/gapfade_midcap_paper/runner.py --pass morning
python experiments/gapfade_midcap_paper/runner.py --pass after_close
# offline fixture instead of the network
python experiments/gapfade_midcap_paper/runner.py --inputs inputs.json \
    --pass morning --seed 1
```

The live path fetches its own data. `--inputs JSON` (`day`, `trading_days`,
`universe`, `prior_close`, `expected_open`, `all_expected_opens`,
`earnings`, `eligible_clean`, `vols`, `equity`, `buying_power`; after-close:
`day`, `trading_days`, `bars`) stays as the offline seam for tests and
no-network dry runs; it is never hardcoded and `--execute` refuses it.

## Divergences from the research (documented, not tuned away)

1. **Exits leave at the NEXT open**, not at the research's triggering
   close: a stop (close ≤ entry − 2×ATR14[t−1]) or the 3-day cap sells at the
   next session's official open (OPG), like the profit exit. The research
   exited at the close that triggered it. This is more feasible to execute
   from a daily-bar runner and is what C4 documents for its SMA5 exits;
   it also makes real and both shadows identical, so the edge comparison
   stays apples to apples.
2. **Sizing is 3% of paper equity per entry** (REBAL-40-50-10, was 1%),
   not the research's 10% slots: 10 open positions x 3% = the 30% hard
   total-exposure cap of the short-term sleeve (C4 10% + RSI(2) 10% +
   GAPFADE 30% = 50%; main 40% + cash floor 10% = 100%). Returns are
   reported per trade, so the edge stays scale-free.
3. **Costs are 27 bps per side**, not the research's 10 bps. 27 bps is the
   conservative mid-cap assumption (spread + impact + slippage); the report
   script can re-price the same records at 10 bps (`--cost-bps 10`).

## GFNEWS-SHADOW: Alpaca news snapshot (log only)

Alpaca's news history only starts ~2026-04-29, so it cannot be
backtested against the trial. Instead, set the env flag
`GAPFADE_ALPACA_NEWS_SHADOW` to `1` (accepts `1/true/yes/on`,
**default OFF**) and every morning pass records what Alpaca's news feed said about
each gap-down candidate that reached the GFNEWS-002 news filter
(`GET /v1beta` + `1/news`, same window as the filter: prior trading day
16:00 ET .. entry day 09:30 ET).

- It runs **after** the morning OPG orders are submitted and only
  writes `<state-dir>/alpaca_news_shadow.jsonl` (one line per
  candidate: `et_day`, `logged_at`, `symbol`, `gap`, `status`,
  `gfnews_decision {decision, reason}`, `bought`, `alpaca_ok`,
  `error`, `n_articles`, `articles[{id, created_at, updated_at,
  source, headline, symbols}]`). No content bodies are stored.
  Articles are attributed **per symbol**: one batched GET covers the
  whole candidate list, but an article is logged on a symbol's line
  only if that symbol appears (case-insensitive) in the article's own
  `symbols` list, so `n_articles` counts that symbol's articles.
  `bought` is true only for entries actually submitted that morning.
- It never changes a trading decision, an order, state.json,
  events.log, BIL parking or the main bot; every failure is caught
  and logged as `alpaca_ok=false` plus one warning line.
- It uses the same Alpaca PAPER key pair the runner already loads;
  keys are never printed, logged or committed.

After a year, compare the two filters with the read-only analyzer:

```
python3 -m experiments.gapfade_midcap_paper.analyze_alpaca_news_shadow \
    [--state-dir DIR] [--shadow-jsonl FILE] [--cost-bps 27] [--json]
```

It prints, for names actually bought, count / avg net return / win
rate split by `n_articles>0` vs `==0`, using the same net model as
`report_pnl.py`. It reads files only and writes nothing.

Do not enable it via systemd drop-ins; it is a research flag only.

## Early stop (flag only)

`early_stop.py` trips when, after **≥150 real fills** (and ≥100 shadow
fills per kind), the trial's cumulative net is below a shadow's — primarily
the vol-matched edge, `< 0` — and records that in this trial's own
`state.json` under `early_stops[]`.

```bash
python experiments/gapfade_midcap_paper/early_stop.py            # print only
python experiments/gapfade_midcap_paper/early_stop.py --record   # write flag
```

It is deliberately powerless: no order, no kill-switch, no signal, no
process or unit management, and it reads only this trial's records, so it
cannot affect any other bot. **A human reads the flag and decides**; the
units below stay disabled either way.

## Systemd USER units (templates only — enable commands NOT EXECUTED)

`systemd/gapfade-midcap-{morning,after-close}.{service,timer}` are **user-unit
templates** committed to the repo but **not installed, not enabled, not
started**. The `[Install] WantedBy=timers.target` section is on the two
timers only (services have none); `TRADING_BOT_PAPER_ONLY=1` is set on both
services and the paper URL stays hard-locked in `guards.py`. There is no
`enable.sh` and there will not be one.

Schedules: `Mon..Fri 09:20 America/New_York` (before the 09:28 ET deadline)
and `Mon..Fri 16:10 America/New_York`; timezone is explicit in the timer.

`WorkingDirectory=/root/strat-gapfade` is the stable checkout, created
**after this merges** (nothing in this repo creates it). Both services run
from that checkout's own venv: `ExecStart=/root/strat-gapfade/.venv/bin/python
-m experiments.gapfade_midcap_paper.runner ...`.

```bash
# NOT EXECUTED — once, after merge, on the host that runs the timer:
git clone --branch main https://github.com/jsavoy93/trading-bot.git /root/strat-gapfade
```

Everything below is documentation for a human operator. **None of these
commands has been run by any agent**, and running them is a separate,
explicit decision made after a green paper dry run.

### 1. First dry run (no orders)

The checkout has its own venv at `/root/strat-gapfade/.venv` (the units'
`ExecStart` points at `/root/strat-gapfade/.venv/bin/python`):

```bash
cd /root/strat-gapfade
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# NOT EXECUTED — offline dry run from the checkout, places ZERO orders:
.venv/bin/python experiments/gapfade_midcap_paper/runner.py \
    --inputs inputs.json --pass morning --seed 1
# and the live-data dry run (reads Alpaca PAPER data, still zero orders,
# no TRADING_BOT_PAPER_ONLY needed):
.venv/bin/python experiments/gapfade_midcap_paper/runner.py --pass morning
```

### 2. Install the user units

```bash
# NOT EXECUTED — user units live in ~/.config/systemd/user/:
mkdir -p ~/.config/systemd/user
cp /root/strat-gapfade/experiments/gapfade_midcap_paper/systemd/gapfade-midcap-*.service \
   /root/strat-gapfade/experiments/gapfade_midcap_paper/systemd/gapfade-midcap-*.timer \
   ~/.config/systemd/user/
systemctl --user daemon-reload
```

### 3. Enable and start the timers

```bash
# NOT EXECUTED — enable + start both timers:
systemctl --user enable --now gapfade-midcap-morning.timer
systemctl --user enable --now gapfade-midcap-after-close.timer
# check (also NOT EXECUTED):
systemctl --user list-timers 'gapfade-midcap-*'
```

### 4. Kill switch

```bash
# NOT EXECUTED — create the file to stop all future orders:
touch /root/strat-gapfade/experiments/gapfade_midcap_paper/KILL_GAPFADE_MIDCAP_PAPER
```

The kill-switch file (`guards.py`; override `GAPFADE_MIDCAP_KILL_FILE`)
makes every `--execute` run exit **2 before any order** is placed; dry runs
are unaffected. Delete the file to resume. The timers keep firing, but each
run refuses at the guard.

### 5. Disable and stop the timers

```bash
# NOT EXECUTED — stop future triggers and remove the enable symlinks:
systemctl --user disable --now gapfade-midcap-morning.timer
systemctl --user disable --now gapfade-midcap-after-close.timer
systemctl --user daemon-reload
```

## Tests

```bash
pytest tests/test_gapfade_*.py -q     # whole experiment suite
pytest tests/test_gapfade_holiday_guard.py -q   # holiday guard only
```

`tests/test_gapfade_holiday_guard.py` covers holiday, weekend, normal day,
half (early-close) day, calendar unavailable (fail closed), already-ran
idempotency and the `--force-pass` override. It is fixture-based: a fake
calendar client and a fixed ET clock, `tmp_path` state, no network.

Live in `tests/` because `pytest.ini` sets `testpaths = tests` (same as the
other experiment tests, which insert their experiment dir on `sys.path`).
Interpreter used: `/usr/bin/python3` (3.12.3) with pytest 9.2.0; tests use
temp dirs and never touch a live DB.

## Status checklist

- [x] S&P 400 membership fetched from Wikipedia (primary) / Slickcharts
  (fallback) each live run; 380-420 range gate, cached, fail-closed
- [x] Earnings calendar files, "no coverage ⇒ skip" enforced in `rules`
- [x] Expected open (~09:20 ET), prior close, official bars, ATR14
- [x] PAPER broker behind `broker.Broker`, shadow logging
- [x] PnL report (`report_pnl.py`) and early-stop flag (`early_stop.py`)
- [ ] Cost notes validated against real fills (uses 27 bps/side; 10 via flag)
- [ ] Systemd user units — templates committed; enable commands NOT EXECUTED

## Wiring points

- `runner.plan_morning(state, inp, now, rng, size_fraction) -> dict`
- `runner.plan_after_close(state, inp) -> dict`
- `runner.execute_plan(state, plan, broker, data=None) -> int`
- `broker.make_data(args)` / `broker.make_broker(args)` — build the real
  PAPER client here; it must call `guards.check_paper_only()` before the
  first submit.
- `broker.MarketData`: `expected_open(day)`, `prior_close(day)`,
  `official_bar(symbol, day)`, `true_ranges(symbol, through_day, n)`,
  `eligible_clean(day)`, `vols(day, symbols)`.

## S&P 400 membership sources (`membership.py`)

Resolution order in `load_members`: same-day cache → PRIMARY Wikipedia
`List_of_S%26P_400_companies` → FALLBACK `slickcharts.com/sp400` → cached
copy younger than `MAX_AGE_DAYS` (10) with a LOUD `WARNING: STALE ...`
line → `MembershipError` (fail closed, no universe, no entries). A source's
list is accepted only when it has 380-420 unique symbols; an out-of-range
list counts as a failed source and never passes. A success is written to
`<cache dir>/sp400_members.txt` plus a `sp400_members.downloaded` date
stamp. `fetch(source_name, url) -> str` is injectable; the tests stub it and
never touch the network (`tests/test_gapfade_membership.py`, fixtures shaped
like the real Wikipedia and Slickcharts pages). Stdlib only (`urllib`,
`html.parser`), no new dependencies.
