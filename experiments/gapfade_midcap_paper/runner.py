"""GAPFADE-MIDCAP-PAPER — CLI orchestration (PAPER ONLY).

Usage (from the repo root):
  python experiments/gapfade_midcap_paper/runner.py                 # dry run
  python experiments/gapfade_midcap_paper/runner.py --dry-run       # same
  python experiments/gapfade_midcap_paper/runner.py --execute       # guarded

--dry-run is the DEFAULT and places ZERO orders: it prints the candidates,
the intended OPG buys/sells and the shadow picks. --execute refuses to run
(exit code 2) unless TRADING_BOT_PAPER_ONLY=1, the URL is exactly
https://paper-api.alpaca.markets and the kill-switch file is absent.
A dry run needs no env var: with no --inputs it reads live data (MDY
membership, yfinance earnings, Alpaca PAPER market data) and places zero
orders. Only --execute (OPG orders on the PAPER account) is guarded.

Pass selection: --pass {auto,morning,after_close}. 'auto' (default) uses
the America/New_York clock: morning 09:20-09:28, after-close from 16:00.
Morning output outside that window is refused unless --ignore-window.
"""

from __future__ import annotations

import argparse
import inspect
import json
import math
import os
import random
import sys
from dataclasses import dataclass, field
from datetime import timedelta, timezone
from pathlib import Path

if __package__ in (None, ""):        # allow `python .../runner.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from experiments.gapfade_midcap_paper import broker as broker_mod  # noqa: E402
from experiments.gapfade_midcap_paper import guards, rules  # noqa: E402
from experiments.gapfade_midcap_paper.state import StateStore  # noqa: E402

EXIT_NOT_WIRED = 3

# GFNEWS-002: no-overnight-news entry filter. DEFAULT ON (missing env var
# means ON). OFF restores the pre-GFNEWS behaviour (earnings filter only).
SKIP_OVERNIGHT_NEWS_ENV = "GAPFADE_SKIP_OVERNIGHT_NEWS"
# GFNEWS-002 review fixes: per-symbol reason when the filter returned NO
# verdict for a candidate (still skipped), and the pass-wide reason when the
# filter itself raised (all new gap-fade entries skipped, exits planned).
NEWS_VERDICT_MISSING_REASON = "news_verdict_missing"
NEWS_SOURCE_UNREADABLE_ERROR_REASON = "news_source_unreadable_error"


def skip_overnight_news_enabled(override=None) -> bool:
    """True when the GFNEWS-002 filter is on (default ON)."""
    if override is not None:
        return bool(override)
    raw = str(os.environ.get(SKIP_OVERNIGHT_NEWS_ENV, "")).strip().lower()
    if raw in ("", "1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    # unrecognised value: stay on (the filter can only tighten entries)
    return True


# GFCASH-BIL: park idle sleeve cash in BIL (T-bill ETF). DEFAULT OFF.
# Unset / "" / "0" / "false" = today's behaviour exactly (no BIL orders,
# no new event type, the pre-GFCASH-BIL code path).
PARK_IDLE_IN_BIL_ENV = "GAPFADE_PARK_IDLE_IN_BIL"


def park_idle_in_bil_enabled(override=None) -> bool:
    """True only when GFCASH-BIL is explicitly switched ON (default OFF)."""
    from experiments.gapfade_midcap_paper import bil as bil_mod
    return bil_mod.park_idle_enabled(override)


# --- injected inputs (part 2 supplies these from Alpaca PAPER) -----------
@dataclass
class MorningInputs:
    day: str                                  # ISO trading day
    trading_days: list[str]                   # days incl. `day`, ordered
    universe: list[str]                       # current S&P 400 members
    prior_close: dict[str, float]
    expected_open: dict[str, float]
    all_expected_opens: dict[str, float]      # all universe names (shadows)
    earnings: rules.EarningsCalendar
    eligible_clean: set[str] = field(default_factory=set)
    vols: dict[str, float] = field(default_factory=dict)
    equity: float = 0.0
    buying_power: float = 0.0
    # GFCASH-BIL (optional; None = the pre-GFCASH-BIL input, no parking).
    # ``sleeve_cash`` is the sleeve's idle cash; when None the sleeve
    # capital less the open exposure is used instead.
    sleeve_cash: float | None = None
    bil_shares_held: int = 0
    bil_price: float | None = None
    bil_reason: str | None = None      # 'repark' after settled exits
    # GAPFADE-SPARK instrument switch: sleeve-owned shares of a PREVIOUS
    # parking ETF (BIL -> SPY) that must be sold before re-parking.
    prior_parking_symbol: str | None = None
    prior_parking_held: int = 0
    prior_parking_unfilled_sells: int = 0
    prior_parking_price: float | None = None


@dataclass
class AfterCloseInputs:
    day: str
    trading_days: list[str]
    bars: dict[str, dict]                     # symbol -> {'open','close'}
    all_expected_opens: dict[str, float] = field(default_factory=dict)


# --- part 2: containers built from Alpaca PAPER data --------------------
@dataclass
class RealMorningInputs:
    """Everything plan_morning needs, plus what the executor must log."""
    day: str
    trading_days: list[str]
    universe: list[str]
    prior_close: dict[str, float]
    expected_open: dict[str, float]
    expected_open_all: dict[str, float]
    earnings: rules.EarningsCalendar
    eligible_clean: set[str]
    vols: dict[str, float]
    atr14: dict[str, float]
    equity: float = 0.0
    buying_power: float = 0.0
    sent_at: str | None = None
    # GFCASH-BIL (None / 0 = no parking requested)
    sleeve_cash: float | None = None
    bil_shares_held: int = 0
    bil_price: float | None = None
    bil_reason: str | None = None
    prior_parking_symbol: str | None = None
    prior_parking_held: int = 0
    prior_parking_unfilled_sells: int = 0
    prior_parking_price: float | None = None
    # official-open lookups for the fill-vs-open slippage log default to
    # `day`; the real build overrides it with the session the orders
    # actually settle in (a pre-open run may resolve the previous session)
    submit_day: str | None = None
    _data: object = field(default=None, repr=False)

    def as_signal_inputs(self) -> MorningInputs:
        """The frozen plan_morning view: candidates are the universe names
        that HAVE a prior close and an expected open; everything else is
        reported as skipped by plan_morning itself."""
        return MorningInputs(
            day=self.day, trading_days=self.trading_days,
            universe=list(self.universe),
            prior_close=dict(self.prior_close),
            expected_open=dict(self.expected_open),
            all_expected_opens=dict(self.expected_open_all),
            earnings=self.earnings, eligible_clean=set(self.eligible_clean),
            vols=dict(self.vols), equity=self.equity,
            buying_power=self.buying_power,
            sleeve_cash=self.sleeve_cash,
            bil_shares_held=self.bil_shares_held,
            bil_price=self.bil_price, bil_reason=self.bil_reason,
            prior_parking_symbol=self.prior_parking_symbol,
            prior_parking_held=self.prior_parking_held,
            prior_parking_unfilled_sells=self.prior_parking_unfilled_sells,
            prior_parking_price=self.prior_parking_price
        )


@dataclass
class RealAfterCloseInputs:
    day: str
    trading_days: list[str]
    bars: dict[str, dict]
    prior_close: dict[str, float] = field(default_factory=dict)
    vols: dict[str, float] = field(default_factory=dict)
    eligible_clean: set[str] = field(default_factory=set)
    rng: random.Random | None = None
    _data: object = field(default=None, repr=False)


# --- plan containers (printed in dry run, submitted in part 2) -----------
@dataclass(frozen=True)
class PlannedOrder:
    side: str            # 'buy' | 'sell'
    symbol: str
    qty: int
    reason: str
    client_order_id: str
    price_ref: float | None = None


# --- morning pass --------------------------------------------------------
def open_notional(state: StateStore,
                  pos_map: dict | None = None) -> float | None:
    """Current GAPFADE exposure in dollars for the REBAL-40-50-10 hard
    total cap: sum(qty x entry_price) over open positions plus the
    notional of entry orders already submitted and not yet filled.

    FAIL-CLOSED: returns None when any value is missing, non-numeric or
    unusable (NaN/infinite/negative) — the caller then places NO entry
    (it cannot prove exposure stays inside the 30% cap).
    """
    if pos_map is None:
        pos_map = {}
        for sym, rec in (state.positions() or {}).items():
            try:
                pos_map[sym] = rules.Position(
                    symbol=rec["symbol"],
                    entry_day=rules.parse_date(rec["entry_day"]),
                    entry_price=float(rec["entry_price"]),
                    qty=int(rec["qty"]),
                    stop_price=float(rec["stop_price"]),
                    client_order_id=rec["client_order_id"])
            except (KeyError, TypeError, ValueError, rules.RuleError):
                return None
    total = 0.0
    try:
        for pos in pos_map.values():
            total += float(pos.qty) * float(pos.entry_price)
        for intent in state.data.get("intents", []) or []:
            if not isinstance(intent, dict):
                continue
            # real BUY intents whose order was submitted but has not filled
            # yet still consume the cap (kind is 'real'|'shadow', so filter
            # on the SIDE, not on kind)
            if str(intent.get("kind", "")).lower() != "real":
                continue
            if str(intent.get("side", "")).lower() != "buy":
                continue
            if intent.get("fill_price") or intent.get("fill_qty"):
                continue
            if not intent.get("submitted"):
                continue
            price = intent.get("expected_open")
            total += float(intent.get("qty") or 0) * float(price or 0)
    except (TypeError, ValueError):
        return None
    if total != total or total in (float("inf"), float("-inf")) or total < 0:
        return None
    return total


def plan_morning(state: StateStore, inp: MorningInputs,
                 now=None, rng: random.Random | None = None,
                 size_fraction: float | None = None,
                 news_filter=None, news_now=None,
                 ) -> dict:
    """Return {'sells': [...], 'buys': [...], 'shadows': [...],
    'candidates': [...], 'skipped': {...}} — pure w.r.t. orders.

    `news_filter` (GFNEWS-002, optional): a callable
    ``f(symbols, day, trading_days) -> (allowed, {sym: NewsVerdict})`` run
    AFTER the earnings filter and BEFORE ranking / the daily cap. When it
    is None the filter is off (behaviour identical to pre-GFNEWS main).
    It can only REMOVE candidates: thresholds, sizing and caps are
    untouched.

    Only candidates whose gap passes the SAME 4% gate ranking uses
    (``rules.is_gap_signal``) are sent to the filter; non-gappers pass
    through untouched (ranking drops them as ``no_signal``). A filter that
    raises is fail-closed for this pass: every new gap-fade entry is
    skipped as ``news_source_unreadable_error`` and exits are still
    planned. ``news_now`` (aware ET datetime) is forwarded as the filter's
    deadline clock."""
    day = rules.parse_date(inp.day)
    pos_map = {}
    for s, rec in state.positions().items():
        try:
            pos_map[s] = rules.Position(
                symbol=rec["symbol"],
                entry_day=rules.parse_date(rec["entry_day"]),
                entry_price=float(rec["entry_price"]), qty=int(rec["qty"]),
                stop_price=float(rec["stop_price"]),
                client_order_id=rec["client_order_id"])
        except (KeyError, TypeError, ValueError, rules.RuleError):
            # REBAL-40-50-10: an unreadable position means the GAPFADE
            # exposure is UNKNOWN -> open_notional() fails closed and no
            # entry is placed (the position is left alone for inspection).
            print(f"morning: unreadable position {s}; no GAPFADE entries "
                  "this pass (fail-closed total cap)", file=sys.stderr)
            pos_map = None
            break

    if pos_map is not None:
        # GAPFADE SPY parking: the parking ETF is the sleeve's idle cash,
        # never a gap-fade position -> it is excluded from exits, stops and
        # P&L (it is never added to the universe either).
        from experiments.gapfade_midcap_paper import bil as _bil_park
        _park = _bil_park.parking_symbol().upper()
        pos_map = {s: p for s, p in pos_map.items()
                   if str(p.symbol).upper() != _park}

    sells: list[PlannedOrder] = []
    skip_reason_by_sym: dict[str, str] = {}

    # 1. OPG sells for due exits (profit at the open; deferred stop/time-cap
    #    from the previous after-close pass carried in state)
    deferred = {str(item.get("symbol", "")).upper()
                for item in state.data.get("pending_exits", [])
                if isinstance(item, dict)}
    open_by_sym = inp.expected_open
    for sym, pos in (pos_map or {}).items():
        dec = rules.decide_exit(pos, day, inp.trading_days,
                                day_open=open_by_sym.get(sym))
        reason = dec.reason
        if reason == rules.PROFIT:
            sells.append(_sell_order(pos, rules.PROFIT, dec.trigger_price))
        elif sym in deferred:
            sells.append(_sell_order(pos, _deferred_reason(state, sym),
                                     open_by_sym.get(sym)))
        else:
            continue
        skip_reason_by_sym[sym] = "exit_due"
    sells.sort(key=lambda o: ({rules.PROFIT: 0, rules.STOP: 1,
                               rules.TIME_CAP: 2}.get(o.reason, 9),
                              o.symbol))

    # 2. new entries
    candidates = []
    for sym in inp.universe:
        pc = inp.prior_close.get(sym)
        eo = inp.expected_open.get(sym)
        if pc is None or eo is None:
            skip_reason_by_sym[sym] = "no_prior_close_or_open"
            continue
        if rules.earnings_skip(sym, day, inp.earnings, inp.trading_days):
            skip_reason_by_sym[sym] = "earnings"
            continue
        candidates.append(rules.Candidate(sym, pc, eo))

    # 2b. GFNEWS-002 no-overnight-news filter: skip, THEN rank (so the
    #     daily slots go to the remaining no-news names with the most
    #     negative gaps). Fail-closed reasons come back per symbol.
    #     A review fix: ONLY names whose gap already passes the 4% gate
    #     (rules.is_gap_signal, the same gate rank_candidates applies) are
    #     sent to the filter -- the rest are dropped by ranking anyway.
    news_skip: dict[str, str] = {}
    news_evidence: dict[str, dict] = {}
    # GFNEWS-SHADOW: descriptive facts only (gap + filter verdict) for every
    # gap-down candidate that reached the news-filter stage. No decision
    # logic reads this dict; the plan exposes it for the log-only shadow.
    news_candidates: list[dict] = []
    if news_filter is not None and candidates:
        gappers: list[rules.Candidate] = []
        for c in candidates:
            try:
                gap = c.gap
            except (rules.RuleError, TypeError, ValueError):
                skip_reason_by_sym[c.symbol] = "bad_price"
                continue
            if rules.is_gap_signal(gap):
                gappers.append(c)
            # non-gappers stay in `candidates` untouched; ranking drops them.
        if gappers:
            _gap_by_sym = {c.symbol: c.gap for c in gappers}
            failed = False
            try:
                allowed, skipped_news = _call_news_filter(
                    news_filter, [c.symbol for c in gappers], day,
                    inp.trading_days, news_now)
                skipped_news = skipped_news or {}
            except Exception as exc:      # never crash the morning pass
                print(f"morning: GFNEWS-002 news filter raised "
                      f"({type(exc).__name__}: {exc}); skipping ALL new "
                      "gap-fade entries this pass (fail closed); exits "
                      "still planned", file=sys.stderr)
                failed = True
                allowed, skipped_news = [], {}
            allowed_up = {s.upper() for s in allowed}
            for c in gappers:
                if c.symbol.upper() in allowed_up:
                    continue
                if failed:
                    news_skip[c.symbol] = \
                        NEWS_SOURCE_UNREADABLE_ERROR_REASON
                    continue
                v = skipped_news.get(c.symbol)
                news_skip[c.symbol] = getattr(v, "reason", None) or \
                    NEWS_VERDICT_MISSING_REASON
                if getattr(v, "evidence", None):
                    news_evidence[c.symbol] = v.evidence
            candidates = [c for c in candidates
                          if c not in gappers
                          or c.symbol.upper() in allowed_up]
            skip_reason_by_sym.update(news_skip)
            for c in gappers:              # GFNEWS-SHADOW facts (log only)
                news_candidates.append({
                    "symbol": c.symbol, "gap": _gap_by_sym.get(c.symbol),
                    "gfnews": skipped_news.get(c.symbol) if not failed
                    else None,
                    "gfnews_reason": news_skip.get(c.symbol)})

    # GAPFADE-SPARK: the parking ETF is cash management, never a gap-fade
    # candidate -- even if it gaps. It is not added to the universe to park.
    if park_idle_in_bil_enabled():
        from experiments.gapfade_midcap_paper import bil as _bil_px
        _park_sym = _bil_px.parking_symbol()
        candidates = [c for c in candidates
                      if c.symbol.upper() != _park_sym]
    exiting = {o.symbol for o in sells}
    # a symbol sold today may be re-entered only on a LATER day
    held = (set(pos_map) | {p.symbol for p in pos_map.values()}
            if pos_map is not None else set(state.positions())) | exiting
    deciding = [c for c in candidates if c.symbol.upper() not in exiting]
    skipped = {k: v for k, v in skip_reason_by_sym.items()
               if k not in {o.symbol for o in sells}}
    size_frac = rules.size_fraction(size_fraction)
    cap_frac = rules.sleeve_cap_fraction()
    decision = rules.rank_candidates(
        deciding, held=held, skipped=skipped,
        entry_day=day, entries_today=state.entries_on(day.isoformat()),
        open_positions=len(state.positions()), equity=inp.equity,
        buying_power=inp.buying_power, size_fraction=size_frac,
        total_cap_fraction=cap_frac,
        shrink_to_fit=rules.shrink_to_fit_enabled(),
        total_open_notional=open_notional(state, pos_map))

    buys = [PlannedOrder("buy", p.symbol, p.qty, "signal", p.client_order_id,
                         p.expected_open) for p in decision.plans]

    # 3. shadows (NOT ordered): one random clean name + one vol-matched
    rng = rng or random.Random()
    # shadows never duplicate today's real entries or other shadow names
    chosen = state.chosen_symbols() | {p.symbol for p in decision.plans}
    shadows = []
    dropped: list[dict] = []
    for p in decision.plans:
        picks = rules.select_shadows(
            p.symbol, inp.universe, inp.eligible_clean, chosen,
            inp.vols, rng)
        for pick in picks:
            if pick.symbol is None:
                print(f"gapfade_midcap_paper: no {pick.kind} shadow for "
                      f"{p.symbol}: {pick.reason}", file=sys.stderr)
        for pick in picks:
            if pick.symbol is None:
                continue
            entry = inp.all_expected_opens.get(pick.symbol)
            if entry is None:
                # one shadow per REAL entry per kind is the spec, but a
                # shadow we cannot value from the official open is worthless
                # (and a pre-market print is NOT the official open), so it
                # is dropped and logged rather than guessed.
                dropped.append({"real_symbol": p.symbol, "kind": pick.kind,
                                "symbol": pick.symbol,
                                "reason": "no_expected_open"})
                print(f"gapfade_midcap_paper: shadow {pick.kind} "
                      f"{pick.symbol} dropped for {p.symbol}: no expected "
                      "open", file=sys.stderr)
                continue
            shadows.append({
                "real_symbol": p.symbol,
                "real_client_order_id": p.client_order_id,
                "kind": pick.kind,
                "symbol": pick.symbol, "quintile": pick.quintile,
                "entry_day": day.isoformat(),
                "entry_price": entry,
            })
            chosen.add(pick.symbol)

    # 4. GFCASH-BIL (flag OFF by default): cash parking orders. Only when
    #    the flag is ON or the caller supplied BIL fields; otherwise the
    #    plan is byte-for-byte the pre-GFCASH-BIL one (no new keys used).
    bil_orders: list[PlannedOrder] = []
    bil_events: list[dict] = []
    if (park_idle_in_bil_enabled()
            or inp.bil_price is not None
            or inp.sleeve_cash is not None
            or int(inp.bil_shares_held or 0) > 0):
        from experiments.gapfade_midcap_paper import bil as bil_mod
        try:
            sleeve = inp.sleeve_cash
            if sleeve is None:
                # sleeve idle cash = 30% cap - open gap-fade exposure -
                # BIL market value already parked (BIL lives inside the cap)
                exposure = open_notional(state, pos_map)
                cap = bil_mod.sleeve_capital(inp.equity)
                held_mv = 0.0
                if inp.bil_price is not None:
                    try:
                        held_mv = (int(inp.bil_shares_held or 0)
                                   * float(inp.bil_price))
                    except (TypeError, ValueError):
                        held_mv = 0.0
                sleeve = (max(0.0, cap - exposure - max(0.0, held_mv))
                          if exposure is not None else 0.0)
            bp = bil_mod.plan(
                day=day.isoformat(), sleeve_equity=bil_mod.sleeve_capital(
                    inp.equity),
                buying_power=inp.buying_power, sleeve_cash=sleeve,
                buys=buys, sells=sells,
                bil_shares_held=int(inp.bil_shares_held or 0),
                bil_price=inp.bil_price,
                symbol=bil_mod.parking_symbol(),
                prior_symbol=getattr(inp, "prior_parking_symbol", None),
                prior_price=getattr(inp, "prior_parking_price", None),
                prior_held=int(getattr(inp, "prior_parking_held", 0) or 0),
                unfilled_sells=int(getattr(
                    inp, "prior_parking_unfilled_sells", 0) or 0),
                sleeve_open_notional=open_notional(state, pos_map))
            bil_orders = list(bp.get("orders") or [])
            bil_events = list(bp.get("events") or [])
        except Exception as exc:      # BIL never blocks gap-fade trading
            print(f"morning: GFCASH-BIL plan failed "
                  f"({type(exc).__name__}: {exc}); no BIL orders today",
                  file=sys.stderr)
            bil_orders, bil_events = [], [{
                "event": "BIL_ORDER", "side": "buy", "shares": 0,
                "reason": "plan_error", "day": day.isoformat()}]

    return {"day": day.isoformat(), "sells": sells, "buys": buys,
            "shadows": shadows, "candidates": candidates,
            "skipped": decision.skipped, "dropped_shadows": dropped,
            "news_filter_on": news_filter is not None,
            "news_evidence": news_evidence,
            "news_candidates": news_candidates,
            "bil_orders": bil_orders, "bil_events": bil_events}


def _call_news_filter(news_filter, symbols, day, trading_days, news_now):
    """Call the filter, forwarding the deadline clock when it accepts one.

    The live filter takes a `clock` kwarg; simple test doubles take only
    ``(symbols, day, trading_days)``. The kwarg is detected up front from
    the signature (never by catching a TypeError raised INSIDE the filter).
    A callable ``news_now`` is called so the filter reads the LIVE clock
    on every check; a fixed datetime is forwarded as a frozen pin.
    """
    try:
        accepts_clock = "clock" in inspect.signature(news_filter).parameters
    except (TypeError, ValueError):
        accepts_clock = False
    if not accepts_clock:
        return news_filter(symbols, day, trading_days)
    if news_now is None:
        clock = lambda: _now(None)               # noqa: E731 live clock
    elif callable(news_now):
        clock = news_now
    else:
        clock = lambda: news_now                 # noqa: E731 fixed pin
    return news_filter(symbols, day, trading_days, clock=clock)


def _sell_order(pos: rules.Position, reason: str,
                price_ref: float | None) -> PlannedOrder:
    cid = rules.build_client_order_id(pos.symbol, "sell",
                                      pos.entry_day, seq=_seq_for(pos))
    return PlannedOrder("sell", pos.symbol, pos.qty, reason, cid, price_ref)


def _seq_for(pos: rules.Position) -> int:
    """Sell ids use the entry-day sequence stored on the position."""
    try:
        return int(str(pos.client_order_id).rsplit("-", 1)[-1])
    except (TypeError, ValueError):
        return 1


def _deferred_reason(state: StateStore, symbol: str) -> str:
    for item in state.data.get("pending_exits", []):
        if isinstance(item, dict) and item.get("symbol", "").upper() == \
                symbol.upper():
            return item.get("reason", rules.TIME_CAP)
    return rules.TIME_CAP


# --- after-close pass ----------------------------------------------------
def plan_after_close(state: StateStore, inp: AfterCloseInputs) -> dict:
    """Record official bars: flag stop/time-cap exits for the next open."""
    day = rules.parse_date(inp.day)
    from experiments.gapfade_midcap_paper import bil as _bil_park
    _park = _bil_park.parking_symbol().upper()
    pos_list = [rules.Position(
        symbol=rec["symbol"], entry_day=rules.parse_date(rec["entry_day"]),
        entry_price=float(rec["entry_price"]), qty=int(rec["qty"]),
        stop_price=float(rec["stop_price"]),
        client_order_id=rec["client_order_id"])
        for rec in state.positions().values()
        if str(rec.get("symbol") or "").upper() != _park]   # parking ETF not a position
    # calendar guard: pre-compute only the deferred (stop / time-cap)
    # symbols, and never let a decide_exit call below re-evaluate the
    # profit branch on a day whose open is already above entry.
    bars_today = {sym: {"close": (bar or {}).get("close")}
                  for sym, bar in inp.bars.items()}
    _due, deferred = rules.due_exits(pos_list, day, inp.trading_days,
                                     bars_today)
    pending = []
    for sym in deferred:
        pos = next(p for p in pos_list if p.symbol == sym)
        bar = inp.bars.get(sym) or {}
        dec = rules.decide_exit(pos, day, inp.trading_days,
                                day_close=bar.get("close"))
        pending.append({"symbol": sym, "reason": dec.reason,
                        "for_day": inp.day})
    return {"day": inp.day, "pending_exits": pending}


# --- execution (part 2 wires the broker) ---------------------------------
def execute_plan(state: StateStore, plan: dict, broker,
                 data=None) -> int:
    """Submit the plan's orders. Part 1: the broker is unwired -> exit 3."""
    n_orders = len(plan.get("sells", [])) + len(plan.get("buys", []))
    if n_orders == 0:
        return 0
    for order in list(plan.get("sells", [])) + list(plan.get("buys", [])):
        if state.has_order_id(order.client_order_id):
            print(f"skip duplicate {order.client_order_id}", file=sys.stderr)
            continue
        if order.side == "buy":
            broker.submit_opg_buy(order.symbol, order.qty,
                                  order.client_order_id)
        else:
            broker.submit_opg_sell(order.symbol, order.qty,
                                   order.client_order_id)
        state.record_order_id(order.client_order_id)
    return 0


# --- part 2: real passes (Alpaca PAPER data + broker) --------------------
DEADLINE_ET = (rules.MORNING_DEADLINE)     # (9, 28); OPG orders in by then
_MISS = {"canceled", "cancelled", "rejected", "expired", "stopped",
         "replaced", "done_for_day", "suspended"}


def _now(now=None):
    return (now or rules.etc_now()).astimezone(rules.ET)


def within_deadline(now=None) -> bool:
    """True while OPG orders may still be submitted (before 09:28 ET)."""
    n = _now(now)
    return (n.hour, n.minute) < DEADLINE_ET


def _fill(order: dict | None) -> dict:
    """Normalise an Alpaca order into the fill facts we log."""
    order = order or {}
    status = str(order.get("status") or "").lower()
    filled = float(order.get("filled_qty") or 0)
    price = order.get("filled_avg_price")
    return {
        "order_id": order.get("id"),
        "order_status": status or None,
        "filled_qty": filled,
        "fill_price": float(price) if price not in (None, "") else None,
        "fill_time": order.get("filled_at") or order.get("updated_at"),
        "accepted_at": order.get("submitted_at") or order.get("created_at"),
        "filled": filled > 0,
        "missed": bool(status) and not (filled > 0) and status in _MISS,
    }


def _log_intent(state: StateStore, order, fill: dict, *, day: str,
                prior_close=None, expected_open=None, gap=None,
                intended_size: float | None = None, note=None,
                kind: str = "real") -> dict:
    rec = {
        "kind": kind,                       # real | shadow
        "side": order.side, "symbol": order.symbol, "qty": order.qty,
        "reason": order.reason, "client_order_id": order.client_order_id,
        "day": day, "prior_close": prior_close,
        "expected_open": expected_open, "gap": gap,
        "intended_notional": intended_size,
        "submitted": bool(fill.get("order_id") or fill.get("order_status")),
        "fill_price": fill.get("fill_price"), "fill_qty": fill.get("filled_qty"),
        "fill_time": fill.get("fill_time"), "order_status": fill.get("order_status"),
        "order_id": fill.get("order_id"), "missed": bool(fill.get("missed")),
        "note": note,
    }
    state.add_intent(rec)
    return rec


def _bil_order_exists(state: StateStore, broker, order) -> bool:
    """True when this day's BIL order is already known (state or broker).

    BIL client_order_ids are qty-independent, so a rerun with a changed
    size reuses the same key and is recognised instead of placing a
    second BIL order. Broker lookup failures are ignored (submit path
    still dedupes through the key).
    """
    try:
        if state.has_order_id(order.client_order_id):
            return True
        for rec in state.intents():
            if (isinstance(rec, dict) and rec.get("kind") == "bil"
                    and rec.get("client_order_id")
                    == order.client_order_id
                    and rec.get("submitted")):
                return True
        existing = None
        for name in ("order_by_client_id", "get_order_by_client_id"):
            if hasattr(broker, name):
                existing = getattr(broker, name)(order.client_order_id)
                break
        return existing is not None
    except Exception:
        return False


def execute_morning(state: StateStore, plan: dict, broker, data,
                    inp: RealMorningInputs, now=None,
                    started: float | None = None) -> int:
    """Submit the morning market plan (GAPFADE_ORDER_TIF, default day):
    BIL cash orders FIRST, then gap-fade
    SELLS, then BUYS, all by 09:28 ET.

    BIL orders are cash management only: they are recorded with
    ``kind='bil'``, never counted as entries (``record_entry`` is never
    called for them), and each one is logged to events.log as
    ``BIL_ORDER``. A BIL order that cannot be submitted (after cutoff,
    deadline guard, duplicate, missing data) is logged and skipped; the
    gap-fade orders run exactly as before.

    Idempotent: a client_order_id already known to state (or already known
    to the broker) is never submitted again. Returns the number of orders
    actually submitted. Raises guards.GuardError (exit 2) on a guard fail.
    """
    delays = getattr(data, "delays", None) or {}
    day = plan["day"]
    submitted = 0
    # fill-vs-official-open log only makes sense once the session is open;
    # a pre-open rerun (the morning timer) leaves it to the after-close pass
    log_slippage = (_now(now).hour, _now(now).minute) >= (9, 30)

    def _submit_one(order, *, kind="real", counts_as_entry=False):
        """Shared bookkeeping for one morning order; returns submitted/n."""
        nonlocal submitted
        clock_now = _now(now)
        if not within_deadline(now):
            print(f"morning: 09:28 ET cutoff passed; {order.client_order_id} "
                  "NOT submitted", file=sys.stderr)
            state.add_intent({"kind": kind, "side": order.side,
                              "symbol": order.symbol, "qty": order.qty,
                              "reason": order.reason,
                              "client_order_id": order.client_order_id,
                              "day": day, "submitted": False,
                              "missed": True, "note": "after_cutoff"})
            if kind == "bil":
                _log_bil_event(plan, order, "after_cutoff")
            return 0
        if started is not None and (clock_now.timestamp() - started
                                    >= 8 * 60):
            print(f"morning: deadline guard; {order.client_order_id} NOT "
                  "submitted", file=sys.stderr)
            if kind == "bil":
                _log_bil_event(plan, order, "deadline_guard")
            return 0
        if state.has_order_id(order.client_order_id):
            print(f"skip duplicate {order.client_order_id}", file=sys.stderr)
            return 0
        delay = delays.get(order.symbol)
        if delay:
            print(f"morning: {order.symbol} expected open unavailable "
                  f"({delay}); order not submitted", file=sys.stderr)
            state.record_order_id(order.client_order_id)
            state.add_intent({"kind": kind, "side": order.side,
                              "symbol": order.symbol, "qty": order.qty,
                              "reason": order.reason,
                              "client_order_id": order.client_order_id,
                              "day": day, "submitted": False,
                              "missed": True, "note": f"data:{delay}"})
            if kind == "bil":
                _log_bil_event(plan, order, f"data:{delay}")
            return 0

        # idempotency for a rerun after a crash: ask the broker whether this
        # key was already accepted (plan builders may not carry the map)
        existing = None
        if hasattr(broker, "order_by_client_id"):
            existing = broker.order_by_client_id(order.client_order_id)
        if existing is None:
            if order.side == "buy":
                resp = broker.submit_opg_buy(order.symbol, order.qty,
                                             order.client_order_id)
            else:
                resp = broker.submit_opg_sell(order.symbol, order.qty,
                                              order.client_order_id)
            submitted += 1
        else:
            resp = existing
        state.record_order_id(order.client_order_id)

        if kind == "bil":
            _log_intent(
                state, order, _fill(resp), day=day, kind="bil",
                expected_open=order.price_ref,
                intended_size=(order.qty * order.price_ref)
                if order.price_ref else None)
            _log_bil_event(plan, order, order.reason)
        elif order.side == "buy":
            pc = inp.prior_close.get(order.symbol)
            _log_intent(
                state, order, _fill(resp), day=day, prior_close=pc,
                expected_open=inp.expected_open.get(order.symbol),
                gap=(order.price_ref / pc - 1.0) if pc else None,
                intended_size=(order.qty * order.price_ref)
                if order.price_ref else None)
            if counts_as_entry:
                state.record_entry(day, 1)
            _log_shadows(state, plan, order, inp, day)
        else:
            rec = _log_intent(state, order, _fill(resp), day=day,
                              expected_open=order.price_ref)
        if log_slippage:
            _log_fill_slippage(state, state.intent(order.client_order_id)
                               or rec, day, data)
        return 1

    # BIL cash orders first (they fund the gap-fade buys), then the
    # gap-fade sells, then the buys -- identical to the pre-GFCASH-BIL
    # order otherwise.
    for order in list(plan.get("bil_orders") or []):
        if _bil_order_exists(state, broker, order):
            print(f"skip duplicate {order.client_order_id} (broker BIL "
                  "order already placed today)", file=sys.stderr)
            state.record_order_id(order.client_order_id)
            continue
        try:
            _submit_one(order, kind="bil")
        except Exception as exc:      # BIL must NEVER block gap-fade orders
            print(f"morning: GFCASH-BIL submit {order.client_order_id} "
                  f"failed ({type(exc).__name__}: {exc}); continuing",
                  file=sys.stderr)
            state.add_intent({"kind": "bil", "side": order.side,
                              "symbol": order.symbol, "qty": order.qty,
                              "reason": order.reason,
                              "client_order_id": order.client_order_id,
                              "day": day, "submitted": False,
                              "missed": True, "note": "submit_error"})
            _log_bil_event(plan, order, "submit_error")
    for order in list(plan.get("sells", [])):
        _submit_one(order, kind="real")
    for order in list(plan.get("buys", [])):
        _submit_one(order, kind="real", counts_as_entry=True)

    # BIL events that describe a skip decided in planning (no order to
    # submit) are logged exactly once per day here; each BIL order that
    # was submitted (or skipped at submit time) already logged its own.
    if plan.get("bil_events"):
        _seen = set()
        submitted_bil = {
            r.get("client_order_id") for r in state.intents()
            if isinstance(r, dict) and r.get("kind") == "bil"
            and r.get("submitted")}
        for ev in plan["bil_events"]:
            if ev.get("client_order_id") and \
                    ev.get("client_order_id") in submitted_bil:
                continue
            key = (ev.get("event"), ev.get("side"), ev.get("shares"),
                   ev.get("reason"), ev.get("day"))
            if key in _seen:
                continue
            _seen.add(key)
            e = dict(ev)
            _register_bil_event(plan, e)
    # Persist now: a later crash (or a BIL logging problem) can never lose
    # the gap-fade orders/records already made in this pass.
    state.save()
    return submitted


# --- GFCASH-BIL event log -------------------------------------------------
def _event_key(ev: dict) -> tuple:
    return (ev.get("event"), ev.get("side"), ev.get("shares"),
            ev.get("reason"), ev.get("day"), ev.get("client_order_id"),
            ev.get("detail"))


def _register_bil_event(plan: dict, ev: dict) -> None:
    """Remember a BIL event so _flush_bil_events writes it exactly once."""
    seen = plan.setdefault("_bil_event_keys", set())
    key = _event_key(ev)
    if key in seen:
        return
    seen.add(key)
    plan.setdefault("_bil_events_to_log", []).append(ev)


def _flush_bil_events(state: StateStore, plan: dict, pass_name: str,
                      ts: str, data=None) -> int:
    """Write every pending BIL_ORDER event to events.log; returns the count.

    Called by the real morning pass AFTER execute_morning so one line per
    BIL order/skip reaches events.log (event type ``BIL_ORDER`` only).
    When `data` is given and the session is already open, a filled BIL
    (parking) order that already has its broker fill also gets its
    FILL_SLIPPAGE line here; otherwise the after-close pass logs it.
    """
    evs = plan.pop("_bil_events_to_log", []) or []
    for ev in evs:
        body = {k: v for k, v in ev.items()
                if k not in ("event", "day")}
        body["event"] = "BIL_ORDER"
        log_event(state, pass_name, plan.get("day", ""), ts, **body)
    plan.pop("_bil_event_keys", None)
    if data is not None:
        day = str(plan.get("day") or "")
        for rec in list(state.intents()):
            if isinstance(rec, dict) and rec.get("kind") == "bil":
                _log_fill_slippage(state, rec, day, data)
    return len(evs)


def _log_bil_event(plan: dict, order, detail: str) -> None:
    """Queue ONE BIL_ORDER log line for a submitted/skipped BIL order."""
    _register_bil_event(plan, {
        "event": "BIL_ORDER", "side": order.side, "shares": int(order.qty),
        "reason": order.reason, "day": plan.get("day"),
        "client_order_id": order.client_order_id, "detail": detail})


def _log_shadows(state: StateStore, plan: dict, order, inp: RealMorningInputs,
                 day: str) -> None:
    for shadow in plan.get("shadows", []):
        if shadow.get("real_client_order_id") != order.client_order_id:
            continue
        if state.shadow_for(order.client_order_id) and any(
                s.get("kind") == shadow["kind"] and s.get("symbol")
                == shadow["symbol"] for s in
                state.shadow_for(order.client_order_id)):
            continue
        # the plan's price is only a REFERENCE (pre-market print); the fill
        # recorded below is the name's official opening-auction price
        price = shadow.get("entry_price")
        rec = {
            "real_symbol": shadow["real_symbol"],
            "real_client_order_id": order.client_order_id,
            "kind": shadow["kind"], "symbol": shadow["symbol"],
            "quintile": shadow.get("quintile"),
            "entry_day": shadow.get("entry_day", day),
            # entry_open = the OFFICIAL opening-auction price of the
            # shadow's name; the pre-market print in the plan is only a
            # reference and must never be treated as the fill.
            "entry_open": None,
            "entry_price": None,
            "entry_price_ref": price,
            "qty": order.qty,
            "stop_price": None, "status": "open",
            "note": None if price else "no_official_open_yet",
        }
        state.add_shadow(rec)


def _reconcile_bil_fills(state: StateStore, broker,
                         data=None) -> dict:
    """Settle today's BIL orders with the BROKER's fills (incl. partials).

    BIL is cash management, never a gap-fade position: every ``kind='bil'``
    intent is looked up once and its real filled qty / avg price recorded,
    so tomorrow's ``bil_qty`` (and every funding sale, capped at the held
    qty) reads what the broker actually did -- a partial fill is a smaller
    holding, a cancel is no holding. BIL is never recorded as a position.

    Hand-off file (flag ON only): writes the sleeve BIL qty for the main bot
    with the trading ``day`` (America/New_York) and ``updated_at``; a flag
    OFF pass never writes it. Readers ignore a missing/older-than-5-days
    ``day`` (bil.sleeve_state_is_fresh), so turning the flag off lets the
    file expire instead of shielding BIL forever.
    Idempotent: intents with a known fill are left alone, and a lookup
    failure only leaves the record for the next pass.
    """
    out = {"settled": 0, "filled": 0, "partial": 0, "missed": 0}
    for rec in list(state.intents()):
        if not isinstance(rec, dict) or rec.get("kind") != "bil":
            continue
        if rec.get("fill_price") and not rec.get("missed"):
            continue                       # a fill is already recorded
        coid = rec.get("client_order_id")
        if not rec.get("submitted") or not coid:
            out["missed"] += 1             # rejected / never sent
            continue
        if not hasattr(broker, "order_by_client_id"):
            continue
        try:
            order = broker.order_by_client_id(coid)
        except Exception as exc:           # lookup failure: retry next pass
            print(f"after_close: BIL fill lookup {coid} failed ({exc})",
                  file=sys.stderr)
            continue
        fill = _fill(order)
        if not fill.get("order_status") and rec.get("fill_price"):
            continue                       # nothing new, keep the record
        was_filled = int(rec.get("fill_qty") or 0) > 0
        rec["order_status"] = fill["order_status"]
        rec["fill_qty"] = fill["filled_qty"]
        rec["fill_price"] = fill["fill_price"]
        rec["fill_time"] = fill["fill_time"]
        rec["order_id"] = fill["order_id"] or rec.get("order_id")
        rec["missed"] = bool(fill["missed"])
        if fill["filled"] and not was_filled:
            _log_fill_slippage(state, rec, str(rec.get("day") or ""), data)
        intended = int(rec.get("qty") or 0)
        filled = int(fill.get("filled_qty") or 0)
        if filled >= intended > 0:
            out["filled"] += 1
        elif filled > 0:
            out["partial"] += 1
        elif fill.get("missed"):
            out["missed"] += 1
        out["settled"] += 1
    if out["settled"]:
        try:
            from experiments.gapfade_midcap_paper import bil as bil_mod
            out["bil_held"] = bil_mod.bil_qty(state.intents())
        except Exception:
            pass
    if _bil_parking_enabled_for_state():
        # read-only hand-off for the main bot: what the sleeve holds now
        # (sleeve-ledger evidence; the main bot additionally caps it at the
        # broker BIL qty). Missing file => the main bot treats it as 0.
        # Fixed path (state.py's resolve_state_dir convention) so the main
        # bot can find it without knowing our --state-dir override.
        try:
            from experiments.gapfade_midcap_paper import bil as bil_mod
            qty = bil_mod.bil_qty(state.intents())
            out["sleeve_state_qty"] = qty
            try:
                _sym = bil_mod.parking_symbol()
            except Exception:
                _sym = None
            out["sleeve_state_symbol"] = _sym
            out["sleeve_state_written"] = bil_mod.write_sleeve_state(
                qty, day=_now().date().isoformat(), symbol=_sym)
        except Exception as exc:
            print(f"after_close: sleeve parking state write failed ({exc})",
                  file=sys.stderr)
    return out


def _bil_parking_enabled_for_state() -> bool:
    try:
        from experiments.gapfade_midcap_paper import bil as bil_mod
        return bool(bil_mod.park_idle_enabled())
    except Exception:
        return False


def execute_after_close(state: StateStore, plan: dict, broker, data,
                        inp: RealAfterCloseInputs) -> dict:
    """Record official fills, refresh stops, flag exits, settle shadows.

    Order of work (official daily bars only, never intraday):
      1. real intents still without a fill are looked up once and recorded;
      2. filled entries become positions with stop = fill - 2 x ATR14[t-1];
         unfilled/missed entries are logged as misses (never chased);
      3. filled exits close the position and log the realised trade;
      4. tomorrow's stop / time-cap exits are stored for the morning pass;
      5. every open shadow advances by the same frozen exit rules.
    """
    day = plan["day"]
    bars = inp.bars
    summary = {"settled_entries": 0, "filled_entries": 0,
               "missed_entries": 0, "closed": 0,
               "pending_exits": len(plan.get("pending_exits", []))}

    for rec in list(state.intents()):
        # An order that is no longer filled (re-read as unfilled/different
        # fill) must be reset, so we never keep treating a stale fill as
        # terminal. A DAY fill after 09:30 ET is simply a fill here.
        if rec.get("kind") != "real":
            continue
        coid = rec.get("client_order_id")
        order = None
        if hasattr(broker, "order_by_client_id") and coid:
            try:
                order = broker.order_by_client_id(coid)
            except Exception as exc:      # lookup failure: retry next pass
                print(f"after_close: fill lookup {coid} failed ({exc})",
                      file=sys.stderr)
                continue
        before = (rec.get("fill_price"), int(rec.get("fill_qty") or 0),
                  bool(rec.get("missed")))
        fill = _fill(order)
        rec["order_status"] = fill["order_status"]
        rec["fill_qty"] = fill["filled_qty"]
        rec["fill_price"] = fill["fill_price"]
        rec["fill_time"] = fill["fill_time"]
        # A DAY order queued before the open often fills ~30-90 s after
        # 09:30 ET; any filled_qty > 0 is a normal fill, never a miss.
        rec["missed"] = bool(not fill["filled"])
        after = (rec.get("fill_price"), int(rec.get("fill_qty") or 0),
                 bool(rec.get("missed")))
        if before == after:
            continue                       # already settled: not new
        summary["settled_entries"] += 1
        if fill["filled"] and before[1] == 0:
            summary["filled_entries"] += 1
        if not fill["filled"] and before[1] == 0 and not before[2]:
            summary["missed_entries"] += 1
        if fill["filled"]:
            _log_fill_slippage(state, rec, day, data)

    # 2. entries -> positions (stop from ATR14 as of t-1)
    for rec in list(state.intents()):
        if rec.get("kind") != "real" or rec.get("side") != "buy":
            continue
        if not rec.get("fill_price") or not rec.get("fill_qty"):
            continue
        sym = rec["symbol"].upper()
        if sym in state.positions():
            # a deferred DAY fill may change the real entry price; a DAY
            # fill is a quote after the open, never an official-open print
            pos = state.positions()[sym]
            if _position_is_fresh(pos, rec):
                pos["entry_price"] = float(rec["fill_price"])
                pos["qty"] = int(rec["fill_qty"])
            continue
        atr = None
        if hasattr(data, "atr14"):
            try:
                atr = data.atr14(sym, day)
            except Exception as exc:
                print(f"after_close: ATR14 for {sym} failed ({exc})",
                      file=sys.stderr)
        if atr is None:
            print(f"after_close: no ATR14[t-1] for {sym}; stop not set, the "
                  "position exits on profit / time cap", file=sys.stderr)
        state.open_position({
            "symbol": sym, "entry_day": day,
            "entry_price": rec["fill_price"], "qty": int(rec["fill_qty"]),
            "stop_price": rules.stop_level(rec["fill_price"], atr)
            if atr is not None else None,
            "atr14_t_minus_1": atr,
            "client_order_id": rec["client_order_id"],
        })

    # 3. exits -> realised trades
    for rec in list(state.intents()):
        if rec.get("kind") != "real" or rec.get("side") != "sell":
            continue
        sym = rec["symbol"].upper()
        pos = state.positions().get(sym)
        if not pos:
            continue
        fill_px = rec.get("fill_price") or (bars.get(sym) or {}).get("open")
        if not fill_px:
            continue
        state.close_position(sym, {
            "symbol": sym, "entry_day": pos["entry_day"],
            "entry_price": pos["entry_price"], "qty": pos["qty"],
            "exit_day": day, "exit_price": float(fill_px),
            "exit_reason": rec.get("reason"),
            "entry_client_order_id": pos.get("client_order_id"),
            "exit_client_order_id": rec.get("client_order_id"),
        })
        summary["closed"] += 1

    # 4. tomorrow morning's deferred exits
    state.data["pending_exits"] = list(plan.get("pending_exits", []))

    # 4b. GFCASH-BIL fills / partial fills -> the ledger (never a position)
    summary["bil"] = _reconcile_bil_fills(state, broker, data)

    # 5. shadows
    sh = settle_shadows(state, data, day, inp.trading_days, bars)
    summary.update({"shadows_new": sh["new"],
                    "shadows_closed": sh["closed"],
                    "shadows_pending": sh["pending"]})
    return summary


def _no_atr(symbol, day):
    return None


def _position_is_fresh(pos: dict, rec: dict) -> bool:
    """True when `pos` was opened by THIS intent (an older position with
    the same symbol is never re-priced from a new intent record)."""
    return (str(pos.get("client_order_id") or "") == str(
        rec.get("client_order_id") or "")
        and str(pos.get("entry_day") or "") == str(rec.get("day") or ""))


_SLIPPAGE_LOGGED = "slippage_logged"


def _official_open_for(data, symbol: str, day: str) -> float | None:
    """The session's official open (Alpaca daily bar `o`), or None when the
    bar is not available yet (a bar for another day is not used: the
    source may fall back to the most recent bar)."""
    if not day or data is None:
        return None
    bar = _safe_official(data, symbol, day)
    if not isinstance(bar, dict):
        return None
    if bar.get("date") and str(bar["date"])[:10] != str(day)[:10]:
        return None                        # not this session's bar
    try:
        return float(bar["open"]) if bar.get("open") else None
    except (TypeError, ValueError):
        return None


def _configured_order_tif() -> str | None:
    """The configured TIF for the log (None when the env value is bad; the
    submit path fails closed long before this matters)."""
    try:
        from experiments.gapfade_midcap_paper import alpaca as alpaca_mod
        return alpaca_mod.resolve_order_tif()
    except Exception:
        return None


def _log_fill_slippage(state: StateStore, rec: dict, day: str,
                       data=None, pass_name: str = "after_close") -> bool:
    """Append ONE FILL_SLIPPAGE line (fill vs official open) for a filled
    morning order: entries, exit sells and every parking buy/sell/flatten
    (kind bil) alike. Idempotent per client_order_id (state flag set).

    The broker fill price is the REAL fill (a DAY fill is a quote after the
    open, never an auction print); the official open comes from
    MarketData.official_bar(). When the bar is not there yet the fill is
    still logged with official_open/slippage null (the after-close pass
    picks the open up once Alpaca has the daily bar).
    """
    if not isinstance(rec, dict) or rec.get("kind") not in ("real", "bil"):
        return False
    px = rec.get("fill_price")
    qty = rec.get("fill_qty")
    if not px or not qty or rec.get(_SLIPPAGE_LOGGED):
        return False
    sym = str(rec.get("symbol") or "").upper()
    if not sym:
        return False
    day_s = str(day or rec.get("day") or "")
    open_px = _official_open_for(data, sym, day_s) if day_s else None
    fields = {
        "event": "FILL_SLIPPAGE",
        "tif": _configured_order_tif(),
        "side": rec.get("side"), "symbol": sym, "qty": int(qty),
        "client_order_id": rec.get("client_order_id"),
        "kind": rec.get("kind"), "reason": rec.get("reason"),
        "fill_price": float(px),
        "fill_time": rec.get("fill_time"),
        "official_open": open_px,
        "slippage": round(float(px) - open_px, 6) if open_px else None,
        "slippage_frac": (round(float(px) / open_px - 1.0, 8)
                          if open_px else None),
    }
    if open_px is None:
        # TODO(2026-12): the official daily bar was not available yet; the
        # fill stands, the open/slippage stay null
        fields["note"] = "no_official_open_yet"
    log_event(state, pass_name, day_s, _now().isoformat(), **fields)
    rec[_SLIPPAGE_LOGGED] = day_s or True
    return True


def shadow_stops(state: StateStore, data, day: str) -> int:
    """Give every open shadow whose entry fill is known its frozen stop."""
    n = 0
    for sh in state.shadows():
        if sh.get("status") != "open" or sh.get("stop_price") is not None:
            continue
        if not sh.get("entry_price"):
            bar = _safe_official(data, sh["symbol"], sh["entry_day"])
            if bar and bar.get("open"):
                sh["entry_price"] = sh["entry_open"] = float(bar["open"])
            else:
                continue
        atr = (getattr(data, "atr14", None) or _no_atr)(
            sh["symbol"], sh["entry_day"])
        if atr is None:
            continue
        sh["atr14_t_minus_1"] = atr
        sh["stop_price"] = rules.stop_level(sh["entry_price"], atr)
        n += 1
    return n


def _safe_official(data, symbol, day):
    try:
        return data.official_bar(symbol, day)
    except Exception:
        return None


def settle_shadows(state: StateStore, data, day: str,
                   trading_days: list[str],
                   bars: dict[str, dict]) -> dict:
    """Advance every open shadow with the SAME frozen exits as real trades.

    A shadow enters at its name's official open on the entry day (the
    morning pass records it; the first after-close pass fills it in from the
    official bar) and is closed on an official daily bar:
      * profit: the first later official open strictly above the entry;
      * stop:   any close <= entry - 2 x ATR14[t-1] -> next official open;
      * cap:    close of entry day + 2 -> next official open.
    A shadow is never ordered; it only moves between 'open' and 'closed'.
    Returns counts for the summary line.
    """
    day_d = rules.parse_date(day)
    days = [rules.parse_date(d) for d in trading_days]
    out = {"new": 0, "closed": 0, "pending": 0}
    fresh: list[dict] = []
    # 1. entry: a shadow is filled from its name's OFFICIAL opening-auction
    #    price on the entry day (never the pre-market reference print). The
    #    fill is established by this after-close pass, so it is only
    #    recorded when `day` is the shadow's entry day or later; a run
    #    started while the entry day is still ahead leaves it untouched.
    for sh in state.shadows():
        if sh.get("status") != "open" or sh.get("entry_price"):
            continue
        if day_d < rules.parse_date(sh["entry_day"]):
            continue
        day_sym = sh["symbol"].upper()
        # the OFFICIAL opening-auction bar, first from the data source, then
        # (offline / already loaded) from the pass's official bars
        bar = _safe_official(data, day_sym, day) or bars.get(day_sym)
        price = (bar or {}).get("open")
        if not price:
            sh["note"] = "no_official_open_yet"
            continue
        sh["entry_price"] = sh["entry_open"] = float(price)
        sh["note"] = None
        out["new"] += 1
        fresh.append(sh)
    # 2. frozen stop = entry - 2 x ATR14[t-1] (as of the entry day)
    shadow_stops(state, data, day)
    # 3. exits on the same rules as a real trade. Only a shadow that was
    #    already open with a known entry at the START of this pass can
    #    exit today: a shadow filled today is skipped at the open (it is
    #    on the book from tomorrow), exactly like a real OPG fill.
    fresh_ids = {id(sh) for sh in fresh}
    for sh in state.shadows():
        if sh.get("status") != "open" or id(sh) in fresh_ids:
            continue
        sym = sh["symbol"].upper()
        entry_day = rules.parse_date(sh["entry_day"])
        if not sh.get("entry_price"):
            sh["note"] = "no_official_open_yet"
            continue
        stop = sh.get("stop_price")
        pos = rules.Position(
            symbol=sym, entry_day=entry_day,
            entry_price=float(sh["entry_price"]), qty=int(sh.get("qty", 1)),
            stop_price=float(stop) if stop is not None else float("-inf"),
            client_order_id=sh.get("real_client_order_id", ""))
        if day_d < entry_day:
            continue
        bar = bars.get(sym) or {}
        deferred = sh.get("exit_pending")
        today_open, today_close = bar.get("open"), bar.get("close")
        if deferred:
            # a stop/time-cap sell flagged at the earlier close leaves at
            # TODAY's official open, exactly like the real OPG sell; the
            # rest of today's bar is then irrelevant for this shadow
            if today_open:
                sh.update(exit_price=float(today_open), exit_day=day,
                          exit_reason=deferred, status="closed")
                sh.pop("exit_pending", None)
                out["closed"] += 1
            else:
                out["pending"] += 1
            continue
        if day_d == entry_day:
            # entry day: only a same-day close through the stop is judged;
            # a profit exit needs a LATER official open on the book
            dec = rules.decide_exit(pos, day_d, days, day_close=today_close)
        else:
            dec = rules.decide_exit(pos, day_d, days, day_open=today_open,
                                    day_close=today_close)
        if dec.reason == rules.PROFIT:
            sh.update(exit_price=dec.trigger_price, exit_day=day,
                      exit_reason=rules.PROFIT, status="closed")
            out["closed"] += 1
            continue
        if dec.reason in (rules.STOP, rules.TIME_CAP):
            sh["exit_pending"] = dec.reason
            out["pending"] += 1
    return out


# --- logging -------------------------------------------------------------
LOG_FILE = "events.log"


def log_event(state: StateStore, pass_name: str, day: str, ts: str,
              **fields) -> None:
    """Append one JSON line to <state dir>/events.log (no market data,
    no credentials, no account numbers — counts and symbols only)."""
    rec = {"ts": ts, "day": day, "pass": pass_name}
    rec.update({k: v for k, v in fields.items()})
    try:
        Path(state.dir).mkdir(parents=True, exist_ok=True)
        with open(Path(state.dir) / LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
    except OSError as exc:                    # logging never kills a pass
        print(f"runner: event log write failed ({exc})", file=sys.stderr)


# --- CLI -----------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--execute", action="store_true",
                   help="submit PAPER orders (guarded; exit 2 on failure)")
    p.add_argument("--dry-run", action="store_true",
                   help="DEFAULT: print intended orders, place none")
    p.add_argument("--pass", dest="pass_name", default="auto",
                   choices=["auto", "morning", "after_close"])
    p.add_argument("--day", default=None, help="trading day YYYY-MM-DD "
                   "(must equal today ET in the after_close pass)")
    p.add_argument("--state-dir", default=None,
                   help="state directory (default "
                        "/root/trading-data/gapfade-midcap-paper)")
    p.add_argument("--inputs", default=None,
                   help="JSON file with the morning/after-close inputs "
                        "(offline/dry-run use; live data comes from Alpaca)")
    p.add_argument("--size-fraction", type=float, default=None,
                   help="per-entry fraction of paper equity; default: "
                        "GAPFADE_SIZE_FRACTION or 3% (explicit CLI wins)")
    p.add_argument("--skip-overnight-news", dest="skip_overnight_news",
                   default=None, action=argparse.BooleanOptionalAction,
                   help="GFNEWS-002 no-overnight-news entry filter "
                        "(SEC EDGAR + Yahoo analyst actions). DEFAULT ON; "
                        "env GAPFADE_SKIP_OVERNIGHT_NEWS=0/1 also sets it; "
                        "--no-skip-overnight-news restores earnings-only "
                        "behaviour")
    p.add_argument("--seed", type=int, default=None,
                   help="RNG seed for deterministic shadow picks")
    p.add_argument("--ignore-window", action="store_true",
                   help="run the pass outside its ET window (dry run only)")
    p.add_argument("--force-pass", action="store_true",
                   help="re-run a pass that already ran today")
    p.add_argument("--dump-json", action="store_true",
                   help="print the data payload the pass consumed "
                        "(symbols/prices only, no account data)")
    return p


def _print_plan(plan: dict) -> None:
    print(f"day={plan['day']}  sells={len(plan['sells'])} "
          f"buys={len(plan['buys'])} shadows={len(plan['shadows'])}"
          + (f" bil={len(plan.get('bil_orders') or [])}"
             if plan.get("bil_orders") else ""))
    # the TIF shown is the configured one (GAPFADE_ORDER_TIF, default day);
    # an invalid value is reported here and still fails closed at submit
    from experiments.gapfade_midcap_paper import alpaca as alpaca_mod
    try:
        tif = alpaca_mod.resolve_order_tif().upper()
    except Exception as exc:
        tif = f"INVALID({exc})"
    for o in plan.get("bil_orders") or []:
        print(f"  {o.symbol}({tif})  {o.side} {o.symbol} qty={o.qty} "
              f"reason={o.reason} ref={o.price_ref} "
              f"coid={o.client_order_id}")
    for o in plan["sells"]:
        print(f"  SELL({tif}) {o.symbol} qty={o.qty} reason={o.reason} "
              f"ref={o.price_ref} coid={o.client_order_id}")
    for o in plan["buys"]:
        print(f"  BUY({tif})  {o.symbol} qty={o.qty} ref={o.price_ref:.2f} "
              f"coid={o.client_order_id}")
    for s in plan["shadows"]:
        print(f"  SHADOW(not ordered) {s['kind']} {s['symbol']} "
              f"for {s['real_symbol']} q={s['quintile']}")
    if plan.get("skipped"):
        print("  skipped: " + json.dumps(plan["skipped"], sort_keys=True))


def _trading_days(client, day: str, lookback: int = 30,
                  ahead: int = 10) -> list[str]:
    """Recent trading days (from Alpaca's market calendar) + next dates."""
    day_d = rules.parse_date(day)
    start = (day_d - timedelta(days=lookback * 2)).isoformat()
    end = (day_d + timedelta(days=ahead)).isoformat()
    cal = client.get(f"{client.base}/v2/calendar",
                     params={"start": start, "end": end})
    days = sorted({str(item.get("date", ""))[:10] for item in cal or []
                   if item.get("date")})
    # Only give up when the calendar endpoint returned NOTHING at all (then
    # the requested weekday is all we have); a real calendar that omits the
    # day means it is a holiday, and inventing it would break the time cap.
    if not days and day_d.weekday() < 5:
        days = [day_d.isoformat()]
    return days


def _resolve_day(args_day, client, now) -> str:
    if args_day:
        return rules.parse_date(args_day).isoformat()
    today = _now(now).date().isoformat()
    days = _trading_days(client, today)
    past = [d for d in days if d <= today]
    return past[-1] if past else today


# --- holiday guard (fail closed) ----------------------------------------
class CalendarUnavailable(RuntimeError):
    """The Alpaca market calendar could not be read (fail closed)."""


class _SkipToday:
    """Sentinel: the guard decided this run must submit nothing.

    A skip is a normal, quiet outcome (exit 0), never a SystemExit: a
    SystemExit inside a function would make `main()`'s own error handling
    look like an exit even if a caller caught one.
    """

    def __repr__(self) -> str:                      # pragma: no cover
        return "<SkipToday>"


_SKIP_TODAY = _SkipToday()


def _market_calendar(client) -> dict[str, dict]:
    """{session date: calendar entry} for TODAY +/- 40 calendar days.

    Reads the Alpaca PAPER trading API `GET /v2/calendar` through the
    existing client and keeps each session's real `open`/`close` times
    (early closes are marked `close_early`). Any failure -- transport,
    auth, non-list body, empty list, malformed rows -- raises
    CalendarUnavailable: the order path must never guess a session.
    """
    today = _now(None).date()
    start = (today - timedelta(days=40)).isoformat()
    end = (today + timedelta(days=40)).isoformat()
    try:
        body = client.get(f"{client.base}/v2/calendar",
                          params={"start": start, "end": end})
    except Exception as exc:                       # noqa: BLE001 - fail closed
        raise CalendarUnavailable(
            f"market calendar unreadable ({type(exc).__name__}: {exc})") from exc
    if not isinstance(body, list) or not body:
        raise CalendarUnavailable(
            "market calendar returned no sessions for "
            f"{start}..{end}")
    out: dict[str, dict] = {}
    for item in body:
        if not isinstance(item, dict):
            raise CalendarUnavailable("market calendar row is not an object")
        date_s = str(item.get("date") or "")[:10]
        if not date_s:
            raise CalendarUnavailable("market calendar row without a date")
        out[date_s] = item
    return out


def _holiday_guard(client, pass_name: str, now) -> dict:
    """Return today's calendar entry, or `_SKIP_TODAY` on a holiday.

    Skipping is NEVER an order path: a non-trading day logs ONE clear line
    naming the day and exits 0 with zero orders. A calendar we cannot read
    (or a row without session times) logs an error and exits 1. The date
    math lives entirely here -- `_resolve_day()`'s fallback is never used to
    decide the order day.
    """
    cal = _market_calendar(client)
    today = _now(now).date().isoformat()
    session = cal.get(today)
    if session is None:
        print(f"{pass_name}: {today} is not an Alpaca trading day "
              "(holiday/weekend) - skipping, 0 orders submitted",
              file=sys.stderr)
        return _SKIP_TODAY
    if not (session.get("open") and session.get("close")):
        raise CalendarUnavailable(
            f"calendar session {today} has no open/close time")
    return session


def _early_close(session: dict) -> bool:
    return bool(session.get("close_early"))


def _session_close_hour(session: dict) -> tuple[int, int]:
    """(hour, minute) ET of the session's real close (13:00 on early closes)."""
    close = str(session.get("close") or "")
    parts = close.split(":")
    if len(parts) < 2:
        raise CalendarUnavailable(f"calendar close time unreadable: {close!r}")
    try:
        return int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise CalendarUnavailable(
            f"calendar close time unreadable: {close!r}") from exc


def _prev_quote_ok(px) -> bool:
    """True for a usable positive finite quote."""
    try:
        v = float(px)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and v > 0


def _parking_broker_qty(client, symbol) -> int | None:
    """Broker shares of one parking instrument, or None when unreadable.

    None means "unknown" -> the ledger alone decides (never an assumption
    of 0, which would hide sleeve-owned shares from the flatten).
    """
    try:
        pos = client.position(symbol)
    except Exception as exc:
        print(f"morning: {symbol} position lookup failed ({exc}); "
              "using the ledger", file=sys.stderr)
        return None
    if not isinstance(pos, dict) or pos.get("qty") in (None, ""):
        return 0
    try:
        return max(0, int(float(pos["qty"])))
    except (TypeError, ValueError):
        return None


def _usable_capital_fields(state, returns, account, bil_fields) -> dict:
    """Usable capital for SIZE and the 30% sleeve cap (GAPFADE SPY parking).

    usable equity = account cash + GAPFADE open positions (entry notional)
                    + the sleeve-owned PARKING market value
    buying_power  = account CASH (Alpaca buying_power can exceed cash on
                    margin; margin is never used by this sleeve).

    The REST of the paper account is excluded: the main bot's own positions
    (C4 MDT, RSI(2), CMA, BBB...) are never counted as sleeve capital and
    are never sold to raise cash. Fail-closed: an unreadable exposure
    returns {"equity": 0.0, "buying_power": 0.0} so no entry is placed.
    Flag OFF => this helper is never called (today's behaviour).
    """
    rets = returns or {}
    try:
        cash = max(0.0, float(rets.get("cash") or 0.0))
        eq = max(0.0, float(rets.get("equity") or 0.0))
    except (TypeError, ValueError):
        cash, eq = 0.0, 0.0
    exposure = open_notional(state)
    if exposure is None:
        return {"equity": 0.0, "buying_power": 0.0,
                "usable_cash": cash, "usable_exposure": None,
                "usable_parked_mv": 0.0}
    parked_mv = 0.0
    try:
        held = int(bil_fields.get("bil_shares_held") or 0)
        px = bil_fields.get("bil_price")
        if held > 0 and px is not None:
            parked_mv += held * float(px)
        pheld = int(bil_fields.get("prior_parking_held") or 0)
        ppx = bil_fields.get("prior_parking_price")
        if pheld > 0 and ppx is not None:
            parked_mv += pheld * float(ppx)
    except (TypeError, ValueError):
        parked_mv = 0.0
    usable = max(0.0, cash) + exposure + max(0.0, parked_mv)
    return {"equity": usable, "buying_power": cash,
            "usable_cash": cash, "usable_exposure": exposure,
            "usable_parked_mv": parked_mv}


def _build_real_morning(args, state, client, now,
                        session: dict | None = None) -> RealMorningInputs:
    from experiments.gapfade_midcap_paper import earnings as earnings_mod
    from experiments.gapfade_midcap_paper import marketdata
    day = _resolve_day(getattr(args, "day", None), client, now)
    if session is not None and day != _now(now).date().isoformat():
        print(f"morning: resolved session {day} != today "
              f"{_now(now).date().isoformat()} ET - skipping, 0 orders "
              "submitted", file=sys.stderr)
        return _SKIP_TODAY
    data = marketdata.AlpacaMarketData(
        client, Path(state.dir) / "cache", today=_now(now).date())
    universe = data.members()
    # ATR needs bars from well before the entry day; the shadow vol needs 61
    # closes. 200 calendar days covers both.
    data.load_day(day, universe)
    calendar, _missing = earnings_mod.load_calendar(
        Path(state.dir) / "cache", universe, now=_now(now).astimezone(
            timezone.utc))
    prior = data.prior_close(day)
    opens = data.expected_open(day)
    vols = data.vols(day, universe)
    atr = {s: data.atr14(s, day) for s in universe}
    account = None
    try:
        account = client.account() or {}
        returns = {
            "equity": float(account.get("equity") or 0.0),
            "buying_power": float(account.get("buying_power") or 0.0),
            "cash": float(account.get("cash") or 0.0),
        }
    except Exception as exc:
        print(f"morning: account fetch failed ({exc}); sizing will skip all "
              "entries", file=sys.stderr)
        returns = {"equity": 0.0, "buying_power": 0.0, "cash": 0.0}
        account = None
    clean = set(data.eligible_clean(day, calendar))
    bil_fields: dict = {}
    accounts_fields: dict = {"sleeve_unused": 1}
    if park_idle_in_bil_enabled():
        from experiments.gapfade_midcap_paper import bil as bil_mod
        # Park quote: a snapshot for the cash instrument ONLY -- it is never
        # added to the universe, bars or candidates.
        park_sym = bil_mod.parking_symbol()
        bil_price = data.quote_price(park_sym)
        broker_bil = _parking_broker_qty(client, park_sym)
        bil_fields = _real_bil_fields(
            state, returns["equity"], bil_price=bil_price,
            account=account, account_returns=returns,
            broker_bil_held=broker_bil)
        # GAPFADE SPY parking: a switch BIL -> SPY (or SPY -> BIL) must
        # flatten the sleeve's OWN shares of the PREVIOUS instrument. Its
        # broker qty and ITS OWN quote are looked up here; nothing of the
        # previous instrument is added to the universe either.
        cur_sym = park_sym
        prior_sym = bil_mod.prior_parking_symbol(cur_sym)
        if prior_sym:
            prior_qty = _parking_broker_qty(client, prior_sym)
            prior_px = data.quote_price(prior_sym)
            # no prior quote => no flatten today (re-park after it settles)
            _p_held = bil_mod.bil_qty_for(
                state.intents(), prior_sym, broker_held=prior_qty)
            if _p_held > 0:
                bil_fields["prior_parking_symbol"] = prior_sym
                bil_fields["prior_parking_held"] = _p_held
                bil_fields["prior_parking_price"] = (
                    prior_px if _prev_quote_ok(prior_px) else None)
        unfilled = sum(
            1 for r in state.intents()
            if isinstance(r, dict) and r.get("kind") == "bil"
            and str(r.get("side", "")).lower() == "sell"
            and r.get("submitted") and not r.get("fill_price")
            and r.get("symbol")
            and str(r.get("symbol")).upper() != cur_sym)
        if unfilled:
            bil_fields["prior_parking_unfilled_sells"] = unfilled
            bil_fields.setdefault(
                "prior_parking_symbol",
                bil_mod.prior_parking_symbol(park_sym) or None)
        if prior_sym and prior_px is not None:
            bil_fields.setdefault("prior_parking_price", prior_px)
        accounts_fields = _usable_capital_fields(
            state, returns, account, bil_fields)
        log_event(state, "morning", day, _now(now).isoformat(),
                  bil_parking="on", bil_symbol=park_sym,
                  bil_held=bil_fields["bil_shares_held"],
                  bil_price=bil_fields["bil_price"],
                  sleeve_cash=bil_fields["sleeve_cash"],
                  bil_reason=bil_fields["bil_reason"],
                  prior_symbol=bil_fields.get("prior_parking_symbol"),
                  prior_held=bil_fields.get("prior_parking_held", 0),
                  usable_equity=accounts_fields.get("equity"),
                  usable_buying_power=accounts_fields.get("buying_power"))
    _eq = returns["equity"]
    _bp = returns["buying_power"]
    if "equity" in accounts_fields:
        _eq = accounts_fields["equity"]
        _bp = accounts_fields["buying_power"]
    return RealMorningInputs(
        day=day, trading_days=_trading_days(client, day),
        universe=universe, prior_close=prior,
        expected_open={s: opens[s] for s in prior if s in opens},
        expected_open_all=opens,
        earnings=calendar, eligible_clean=clean, vols=vols,
        atr14={s: v for s, v in atr.items() if v is not None},
        equity=_eq, buying_power=_bp,
        sent_at=_now(now).isoformat(), submit_day=day,
        _data=data, **bil_fields)


def _real_bil_fields(state: StateStore, equity: float,
                     bil_price: float | None = None, account=None,
                     account_returns=None, broker_bil_held=None) -> dict:
    """GFCASH-BIL inputs for the real morning pass (flag ON only).

    sleeve_cash  = the sleeve's idle cash: sleeve capital (30% of PAPER
                   equity) minus current GAPFADE open notional minus the
                   market value of BIL already parked (BIL lives inside
                   the cap), never more than the REAL account cash less
                   the cash buffer -- margin is never used. Fail-closed:
                   unknown exposure => 0 cash (no park, no funding);
    bil_price    = BIL pre-market print (snapshot, NOT a universe member);
    held         = the BROKER's BIL position when readable (attribute-only
                   sleeve orders can move it), else submitted BIL fills;
    bil_reason   = 'repark' when BIL is held below the park target after a
                   settled exit freed cash (derived from holdings, not
                   from the last intent's side).
    """
    from experiments.gapfade_midcap_paper import bil as bil_mod
    exposure = open_notional(state)
    cap = bil_mod.sleeve_capital(equity)
    held = bil_mod.bil_qty(state.intents(), broker_held=broker_bil_held)
    price = None
    try:
        price = float(bil_price) if bil_price is not None else None
        if price is not None and not (math.isfinite(price) and price > 0):
            price = None
    except (TypeError, ValueError):
        price = None
    if exposure is not None:
        cap_idle = max(0.0, cap - exposure - held * (price or 0.0))
    else:
        cap_idle = 0.0
    cash = cap_idle
    rets = account_returns or {}
    acct_cash = rets.get("cash")
    if acct_cash is None and isinstance(account, dict):
        try:
            acct_cash = float(account.get("cash") or 0.0)
        except (TypeError, ValueError):
            acct_cash = None
    if acct_cash is not None:
        try:
            real_cash = max(0.0, float(acct_cash))
        except (TypeError, ValueError):
            real_cash = 0.0
        real_cash = max(0.0, real_cash - bil_mod.cash_buffer(
            real_cash, bil_mod.cash_buffer_pct()))
        cash = min(cash, real_cash)
    # reason: exits settled and freed cash but BIL is not re-parked yet
    reason = None
    target = (bil_mod._whole_floor(cash, price)
              if price is not None else None)
    if held > 0 or any(
            isinstance(r, dict) and r.get("kind") == "bil"
            and str(r.get("side", "")).lower() == "sell"
            and r.get("fill_price") for r in state.intents()):
        if target is not None and target > held:
            reason = "repark"
        elif target is None:
            reason = "repark"
    return {"sleeve_cash": cash, "bil_shares_held": held,
            "bil_price": price, "bil_reason": reason}


def _build_real_after_close(args, state, client, now) -> RealAfterCloseInputs:
    from experiments.gapfade_midcap_paper import earnings as earnings_mod
    from experiments.gapfade_midcap_paper import marketdata
    # after_close always settles TODAY's session: _resolve_day()'s
    # last-trading-day fallback must never reach the order path (on a
    # holiday it would settle a stale close). `_holiday_guard` has already
    # confirmed today is a session before we get here.
    day = _resolve_day(getattr(args, "day", None), client, now)
    today = _now(now).date().isoformat()
    if day != today:
        print(f"after_close: resolved session {day} != today {today} ET - "
              "skipping, 0 orders submitted", file=sys.stderr)
        return _SKIP_TODAY
    data = marketdata.AlpacaMarketData(
        client, Path(state.dir) / "cache", today=_now(now).date())
    symbols = sorted(set(data.members()) | set(state.positions())
                     | {s["symbol"].upper() for s in state.shadows()
                        if s.get("status") == "open"}
                     | {r.get("symbol", "").upper() for r in state.intents()
                        if r.get("kind") == "real" and not r.get("fill_price")})
    data.load_day((rules.parse_date(day) + timedelta(days=1)).isoformat(),
                  [s for s in symbols if s])
    bars = {}
    for sym in symbols:
        bar = None
        rows = data.bars.get(sym.upper()) or []
        for row in rows:
            if row["date"] == day:
                bar = row
        if bar:
            bars[sym.upper()] = {"open": bar["open"], "close": bar["close"],
                                 "high": bar["high"], "low": bar["low"]}
        else:
            bar = _safe_official(data, sym.upper(), day)
            if bar:
                bars[sym.upper()] = {"open": bar["open"],
                                     "close": bar["close"],
                                     "high": bar["high"],
                                     "low": bar["low"]}
    if not bars:
        raise SystemExit(f"after_close: no official bars for {day} yet")
    return RealAfterCloseInputs(
        day=day, trading_days=_trading_days(client, day), bars=bars,
        prior_close=data.prior_close(day), _data=data)


def _live_news_filter(state: StateStore, now):
    """GFNEWS-002 live filter: SEC EDGAR (cached CIK map) + yfinance
    analyst actions. Never raises for a per-name source failure: the
    filter itself fails closed per candidate."""
    from experiments.gapfade_midcap_paper import news_filter as news_mod
    sec = news_mod.SecClient(Path(state.dir) / "cache")
    analyst = news_mod.yf_analyst_rows

    def _filter(symbols, day, trading_days, clock=None):
        return news_mod.filter_candidates(
            list(symbols), day, trading_days, sec, analyst_fetch=analyst,
            clock=clock or (lambda: _now(None)),
            deadline=news_mod.NEWS_CHECK_DEADLINE_ET)

    return _filter


def _alpaca_news_shadow(state: StateStore, plan: dict, inp, now) -> None:
    """GFNEWS-SHADOW: log Alpaca news for today's gap-fade candidates.

    Runs AFTER execute_morning (every OPG order is already submitted) and
    is strictly log-only: flag default OFF, one warning line at most, and
    ANY exception is swallowed here so it can never reach the runner,
    change an exit code, or touch state/orders. Never raises.
    """
    try:
        from experiments.gapfade_midcap_paper import alpaca_news_shadow \
            as shadow_mod
        if not shadow_mod.shadow_enabled():
            return
        # Only entries ACTUALLY submitted this morning count as bought:
        # execute_morning records a submitted buy as an intent with
        # side="buy", kind="real", submitted=True and day==plan day.
        day = plan.get("day") or inp.day
        bought = {str(r.get("symbol")).upper()
                  for r in state.intents()
                  if isinstance(r, dict)
                  and r.get("side") == "buy"
                  and r.get("kind") == "real"
                  and r.get("submitted") is True
                  and str(r.get("day")) == str(day)
                  and r.get("symbol")}
        shadow_mod.shadow_check(
            et_day=day,
            data_dir=state.dir,
            candidates=plan.get("news_candidates") or [],
            trading_days=list(getattr(inp, "trading_days", None)
                              or [plan.get("day") or inp.day]),
            bought=bought,
            warn=lambda line: print(f"morning: {line}", file=sys.stderr))
    except Exception as exc:                  # never affect trading
        print(f"morning: alpaca news shadow skipped "
              f"({type(exc).__name__}: {exc}); trading unaffected",
              file=sys.stderr)


def _run_real(args, pass_name, state, now, execute: bool) -> int:
    # MARKET DATA ONLY: a live dry run needs PAPER credentials but not
    # TRADING_BOT_PAPER_ONLY. Orders go through make_broker(), which always
    # runs the full guard (env + locked paper URL + kill switch).
    client = broker_mod.make_client(args, for_orders=execute)
    rng = random.Random(args.seed)
    # Holiday guard, BOTH passes, before any data load or order build.
    # A closed session returns the skip sentinel (exit 0, zero orders); an
    # unreadable calendar returns 1 (fail closed) -- a non-trading day can
    # never reach an order either way.
    try:
        session = _holiday_guard(client, pass_name, now)
    except CalendarUnavailable as exc:
        print(f"runner: FAIL CLOSED - {exc}; no orders submitted",
              file=sys.stderr)
        return 1
    if session is _SKIP_TODAY:
        return 0
    if pass_name == "morning":
        inp = _build_real_morning(args, state, client, now, session=session)
        if inp is _SKIP_TODAY:
            return 0
        now_et = _now(now)
        if execute and not within_deadline(now_et):
            print(f"morning: past the 09:28 ET deadline ({now_et.isoformat()}"
                  "); refusing to submit", file=sys.stderr)
            return guards.EXIT_GUARD_FAILED
        filter_on = skip_overnight_news_enabled(
            getattr(args, "skip_overnight_news", None))
        news_filter = None
        if filter_on:
            news_filter = _live_news_filter(state, _now(now))
            log_event(state, "morning", inp.day, _now(now).isoformat(),
                      news_filter="on")
        else:
            print("morning: GFNEWS-002 no-overnight-news filter OFF "
                  "(earnings filter only)", file=sys.stderr)
            log_event(state, "morning", inp.day, _now(now).isoformat(),
                      news_filter="off")
        plan = plan_morning(state, inp.as_signal_inputs(), now=now, rng=rng,
                            size_fraction=args.size_fraction,
                            news_filter=news_filter,
                            news_now=(_now(now) if now is not None
                                      else None))
        plan["reason_by_coid"] = {
            o.client_order_id: o.reason for o in plan["buys"]}
        for sh in plan["shadows"]:
            for o in plan["buys"]:
                if o.symbol == sh["real_symbol"]:
                    sh["real_client_order_id"] = o.client_order_id
        if args.dump_json:
            print(json.dumps({
                "day": plan["day"],
                "prior_close": inp.prior_close,
                "expected_open": inp.expected_open,
                "universe_size": len(inp.universe),
                "buy": [[o.symbol, o.qty, o.price_ref]
                        for o in plan["buys"]],
                "sell": [[o.symbol, o.qty, o.reason] for o in plan["sells"]],
                "shadows": [[s["real_symbol"], s["kind"], s["symbol"]]
                            for s in plan["shadows"]],
            }, sort_keys=True))
        _print_plan(plan)
        if not execute:
            print("DRY RUN — zero orders placed (state unchanged).")
            return 0
        if state.pass_done(plan["day"], "morning") and not args.force_pass:
            print(f"morning pass for {plan['day']} already ran (idempotent "
                  "rerun: nothing to do; --force-pass rewrites it); 0 orders "
                  "submitted", file=sys.stderr)
            return 0
        n = execute_morning(state, plan, broker_mod.make_broker(
            args, client=client), inp._data, inp, now=now)
        _alpaca_news_shadow(state, plan, inp, now)   # GFNEWS-SHADOW (log only)
        n_bil = _flush_bil_events(state, plan, "morning",
                                  _now(now).isoformat(),
                                  data=(inp._data if execute else None))
        state.record_pass(plan["day"], "morning", _now(now).isoformat())
        state.save()
        extra = {}
        if plan.get("bil_orders") or plan.get("bil_events"):
            extra = {"bil_orders": len(plan.get("bil_orders") or []),
                     "bil_events": n_bil}
        log_event(state, "morning", plan["day"], _now(now).isoformat(),
                  submitted=n, sells=len(plan["sells"]),
                  buys=len(plan["buys"]), shadows=len(plan["shadows"]),
                  news_filter_on=bool(plan.get("news_filter_on")),
                  skipped=plan.get("skipped", {}),
                  dropped_shadows=plan.get("dropped_shadows", []),
                  **extra)
        try:
            _tif = alpaca_mod.resolve_order_tif().upper()
        except Exception:
            _tif = "UNKNOWN"
        print(f"morning: submitted {n} {_tif} (morning market) order(s); "
              "state saved")
        return 0

    # Settle only a CLOSED session: on an early-close day that is the
    # calendar's real close (13:00 ET), not 16:00, and never while the
    # market is still open. Checked BEFORE any data load.
    close_h, close_m = _session_close_hour(session)
    now_et = _now(now)
    if (now_et.hour, now_et.minute) < (close_h, close_m):
        print(f"after_close: market still open until {close_h:02d}:"
              f"{close_m:02d} ET on {now_et.date().isoformat()}"
              f"{' (early close)' if _early_close(session) else ''} - "
              "skipping, 0 orders submitted", file=sys.stderr)
        return 0
    inp = _build_real_after_close(args, state, client, now)
    if inp is _SKIP_TODAY:
        return 0
    plan = plan_after_close(state, AfterCloseInputs(
        day=inp.day, trading_days=inp.trading_days, bars=inp.bars))
    if args.dump_json:
        print(json.dumps({"day": plan["day"], "pending_exits":
                          plan["pending_exits"]}, sort_keys=True))
    if not execute:
        print(f"day={plan['day']} pending exits for next open: "
              f"{json.dumps(plan['pending_exits'], sort_keys=True)}")
        print("DRY RUN — zero orders placed (state unchanged).")
        return 0
    if state.pass_done(plan["day"], "after_close") and not args.force_pass:
        print(f"after_close pass for {plan['day']} already ran (idempotent "
              "rerun: nothing to do; --force-pass rewrites it); 0 orders "
              "submitted", file=sys.stderr)
        return 0
    summary = execute_after_close(state, plan, broker_mod.make_broker(
        args, client=client), inp._data, inp)
    state.record_pass(plan["day"], "after_close", _now(now).isoformat())
    state.save()
    log_event(state, "after_close", plan["day"], _now(now).isoformat(),
              **summary)
    print(f"after_close: {json.dumps(summary, sort_keys=True)}")
    return 0


def main(argv: list[str] | None = None, execute: bool | None = None,
         ) -> int:
    """CLI entry point.

    `execute` is supplied by `guards.run_cli` (the guarded wrapper used by
    `__main__`); calling `main(argv)` directly derives it from argv and runs
    the same guard. Without any execute flag this is the DRY RUN default.
    """
    args = build_parser().parse_args(argv)
    if args.execute and args.dry_run:
        print("runner: --execute and --dry-run are mutually exclusive",
              file=sys.stderr)
        return guards.EXIT_GUARD_FAILED
    execute = bool(args.execute) if execute is None else bool(execute)

    if execute:
        try:
            guards.check_paper_only()
        except guards.GuardError as exc:
            print(f"runner: {exc}", file=sys.stderr)
            return guards.EXIT_GUARD_FAILED

    now = rules.etc_now()
    pass_name = (rules.choose_pass(now) if args.pass_name == "auto"
                 else args.pass_name)
    if pass_name is None:
        print(f"runner: outside any pass window at {now.isoformat()} ET "
              "(morning 09:20-09:28, after-close from 16:00)",
              file=sys.stderr)
        return 0 if not execute else 1
    if pass_name == "morning" and not execute and not args.ignore_window:
        print(f"runner: morning pass window is 09:20-09:28 ET (now "
              f"{now.isoformat()}); dry run continuing anyway",
              file=sys.stderr)

    state = StateStore(args.state_dir)
    state.load()

    if args.inputs is not None:
        return _main_offline(args, pass_name, state, now, execute)

    try:
        return _run_real(args, pass_name, state, now, execute)
    except broker_mod.alpaca.AuthError as exc:
        print(f"runner: {exc}", file=sys.stderr)
        return guards.EXIT_GUARD_FAILED if execute else 1
    except broker_mod.alpaca.AlpacaError as exc:
        print(f"runner: Alpaca error: {exc}", file=sys.stderr)
        return 1
    except CalendarUnavailable as exc:
        print(f"runner: FAIL CLOSED - {exc}; no orders submitted",
              file=sys.stderr)
        return 1
    except broker_mod.MarketDataError as exc:
        print(f"runner: market data unavailable ({exc}); nothing submitted",
              file=sys.stderr)
        return 1


def _main_offline(args, pass_name, state, now, execute) -> int:
    """Offline path: `--inputs JSON` (dry runs / tests, no network).

    Execute with `--inputs` is REFUSED before anything else: the offline
    payload would let a caller (or a test fixture) replace the real data the
    guards exist for. Real orders only ever come from the live `_run_real`
    path, which fetches its own Alpaca PAPER data.
    """
    if execute:
        print("runner: --execute with --inputs is not supported; live "
              "orders run from Alpaca PAPER data only (drop --inputs)",
              file=sys.stderr)
        return guards.EXIT_GUARD_FAILED
    payload = json.loads(Path(args.inputs).read_text(encoding="utf-8"))
    rng = random.Random(args.seed)

    if pass_name == "morning":
        inp = _morning_inputs(payload)
        plan = plan_morning(state, inp, now=now, rng=rng,
                            size_fraction=args.size_fraction)
        plan["reason_by_coid"] = {
            o.client_order_id: o.reason for o in plan["buys"]}
        for sh in plan["shadows"]:
            for o in plan["buys"]:
                if o.symbol == sh["real_symbol"]:
                    sh["real_client_order_id"] = o.client_order_id
        _print_plan(plan)
        for c in plan.get("candidates", []):
            print(f"  CANDIDATE {c.symbol} prior_close={c.prior_close} "
                  f"expected_open={c.expected_open}")
        print("DRY RUN — zero orders placed (state unchanged).")
        return 0

    plan = plan_after_close(state, _after_close_inputs(payload))
    print(f"day={plan['day']} pending exits for next open: "
          f"{json.dumps(plan['pending_exits'], sort_keys=True)}")
    print("DRY RUN — zero orders placed (state unchanged).")
    return 0


def _morning_inputs(payload: dict) -> MorningInputs:
    earnings = rules.EarningsCalendar(
        {k.upper(): set(v) for k, v in
         (payload.get("earnings") or {}).items()})
    universe = [s.upper() for s in payload["universe"]]
    return MorningInputs(
        day=payload["day"], trading_days=payload["trading_days"],
        universe=universe,
        prior_close={k.upper(): v for k, v in
                     payload.get("prior_close", {}).items()},
        expected_open={k.upper(): v for k, v in
                       payload.get("expected_open", {}).items()},
        all_expected_opens={k.upper(): v for k, v in
                            payload.get("all_expected_opens", {}).items()},
        earnings=earnings,
        eligible_clean={s.upper() for s in payload.get("eligible_clean", [])},
        vols={k.upper(): v for k, v in payload.get("vols", {}).items()},
        equity=float(payload.get("equity", 0)),
        buying_power=float(payload.get("buying_power", 0)))


def _after_close_inputs(payload: dict) -> AfterCloseInputs:
    return AfterCloseInputs(
        day=payload["day"], trading_days=payload["trading_days"],
        bars={k.upper(): v for k, v in payload.get("bars", {}).items()},
        all_expected_opens={k.upper(): v for k, v in
                            payload.get("all_expected_opens", {}).items()})


if __name__ == "__main__":
    sys.exit(guards.run_cli(main))
