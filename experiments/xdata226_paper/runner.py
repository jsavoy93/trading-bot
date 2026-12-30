"""XDATA-226 (tight_decay) PAPER runner -- CLI entry point.

Wires the existing, tested modules together (``strategy``, ``sizing``,
``state``, ``alpaca_client``, ``edgar``, ``universes``).  No trading logic
lives here: every rule comes from those modules.

Subcommands (America/New_York, weekdays):

  after-close   ~16:15 ET  refresh caches (constituents / SIC / EDGAR),
                           evaluate each open pair's closing spread against
                           the tight_decay stop (-1.5 * spread_ATR20) and the
                           decaying profit target, mark pairs to exit at the
                           next open, save state.
  open-exits    ~09:30:15  check gap-through stop / target, the Day 15 cap
                           and pairs marked in after-close; close both legs
                           with DAY market orders; update state.
  open-entries  ~09:31:00  scan S&P 400 gaps in (-0.04, -0.03]; filter
                           prev_close >= $5 and 20d median dollar volume
                           >= $5M; exclude names with an 8-K / 8-K/A on t-1
                           or t; match a shortable + easy-to-borrow same-SIC4
                           S&P 500+400 peer (peer gap >= 0, closest to +0.5%
                           inside [0, +1%]); enforce the collision guard
                           (never SPY, never the opposite side of an existing
                           position/order, never a duplicate open pair);
                           size whole shares equal-dollar and execute paired
                           DAY market orders tagged ``x226-``, flattening a
                           filled leg when the other leg fails.

Safety: PAPER ONLY.  ``alpaca_client.check_paper_base_url`` runs before any
client is built, so a non-paper base URL is refused outright.  Credentials
come only from the environment via ``alpaca_client.credentials_from_env``
(never from flags, logs or code).  ``--dry-run`` logs planned orders and
submits nothing.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import logging
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from . import alpaca_client as A
from . import prep as prep_mod
from . import sizing, state, strategy, universes
from .edgar import EdgarClient

log = logging.getLogger("xdata226.runner")

AFTER_CLOSE = "after-close"
OPEN_EXITS = "open-exits"
OPEN_ENTRIES = "open-entries"
PREP = "prep"
SUBCOMMANDS = (AFTER_CLOSE, OPEN_EXITS, OPEN_ENTRIES, PREP)

#: Schedules the systemd templates under ``systemd/`` are built from.
SCHEDULES = {
    AFTER_CLOSE: "16:15 America/New_York (weekdays)",
    OPEN_EXITS: "09:30:15 America/New_York (weekdays)",
    OPEN_ENTRIES: "09:31:00 America/New_York (weekdays)",
    PREP: "08:30:00 America/New_York (weekdays)",
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ExitPlan:
    """Both legs of one pair, as an exit order plan (not yet submitted)."""

    pair_id: str
    long_symbol: str
    short_symbol: str
    long_shares: int
    short_shares: int


def _utc_today() -> _dt.date:
    return _dt.datetime.now(_dt.timezone.utc).date()


def _iso(day: _dt.date) -> str:
    return day.isoformat()


def _prev_weekday(day: _dt.date) -> _dt.date:
    """Previous weekday (t-1 for the 8-K look-back; holidays not modelled)."""
    prev = day - _dt.timedelta(days=1)
    while prev.weekday() >= 5:
        prev -= _dt.timedelta(days=1)
    return prev


def _median_dollar_volume(bars: Sequence[dict], *, window: int = 20) -> Optional[float]:
    """Median of daily dollar volume (close * volume) over the last window."""
    values: list[float] = []
    for bar in bars or ():
        try:
            close = float(bar.get("c"))
            volume = float(bar.get("v"))
        except (TypeError, ValueError):
            continue
        if close <= 0 or volume <= 0:
            continue
        values.append(close * volume)
    if not values:
        return None
    values = values[-int(window):]
    values.sort()
    mid = len(values) // 2
    if len(values) % 2:
        return values[mid]
    return (values[mid - 1] + values[mid]) / 2.0


def _gap(open_price: Optional[float], prev_close: Optional[float]) -> Optional[float]:
    if open_price is None or prev_close is None or prev_close <= 0:
        return None
    return strategy.overnight_gap(float(open_price), float(prev_close))


def _store(state_dir: str) -> state.PairStore:
    return state.PairStore(state_dir)


def _build_client(args: argparse.Namespace) -> A.AlpacaPaperClient:
    """Credentials from the environment; the base URL is guarded twice."""
    A.check_paper_base_url(getattr(args, "base_url", None) or A.PAPER_BASE_URL)
    creds = A.credentials_from_env()
    return A.AlpacaPaperClient(creds, base_url=getattr(args, "base_url", None) or A.PAPER_BASE_URL)


def _edgar_client(state_dir: str) -> EdgarClient:
    cache = Path(state_dir) / "cache" / "edgar"
    return EdgarClient(cache_dir=cache)


def _universes(state_dir: str, today: _dt.date, edgar: Optional[EdgarClient]) -> list[universes.UniverseRecord]:
    cache = Path(state_dir) / "cache" / "universes"
    return universes.load_universes(cache_dir=cache, today=today,
                                    edgar_client=edgar, with_sic=True)


# ---------------------------------------------------------------------------
# after-close  (~16:15 ET)
# ---------------------------------------------------------------------------
def run_after_close(args: argparse.Namespace, *, client: Any, store: state.PairStore,
                    today: _dt.date, edgar: Optional[EdgarClient] = None,
                    universe_rows: Optional[Sequence[universes.UniverseRecord]] = None) -> list[dict]:
    """Mark pairs to exit at the next open; save state.  No orders are sent."""
    log.info("after-close: marking exits (dry_run=%s)", bool(args.dry_run))
    # Refresh caches: constituents / SIC / EDGAR.
    if edgar is None:
        edgar = _edgar_client(str(args.state_dir))
    if universe_rows is None:
        try:
            universe_rows = _universes(str(args.state_dir), today, edgar)
        except Exception as exc:  # cache refresh must never abort the marking loop
            log.warning("after-close: universe refresh failed: %s", exc)
            universe_rows = []

    marks: list[dict] = []
    for pair_id, rec in sorted(store.open_pairs().items()):
        if rec.status != state.STATUS_OPEN:
            continue
        try:
            close_long = client.last_price(rec.long_symbol)
            close_short = client.last_price(rec.short_symbol)
        except Exception as exc:
            log.warning("after-close: no closing price for %s: %s", pair_id, exc)
            continue
        if close_long is None or close_short is None:
            log.warning("after-close: incomplete closing prices for %s", pair_id)
            continue
        r_spread = strategy.spread_return(float(close_long), float(rec.entry_price_long),
                                          float(close_short), float(rec.entry_price_short))
        day = _holding_day(rec, today)
        decision = strategy.exit_decision(day=day, r_spread=r_spread,
                                          spread_atr20=float(rec.spread_atr20),
                                          initial_gap_long=float(rec.initial_gap_long))
        if not decision.should_exit:
            continue
        rec.transition(state.STATUS_EXIT_MARKED, exit_reason=decision.reason,
                       exit_date=_iso(today))
        rec.extra = dict(rec.extra or {})
        rec.extra["after_close_mark"] = {
            "date": _iso(today), "reason": decision.reason, "r_spread": r_spread,
            "close_long": float(close_long), "close_short": float(close_short),
            "day": day,
        }
        store.save(rec)
        marks.append({"pair_id": pair_id, "reason": decision.reason, "r_spread": r_spread})
        log.info("after-close: marked %s -> exit (%s)", pair_id, decision.reason)
    return marks


def _holding_day(rec: state.PairRecord, today: _dt.date) -> int:
    """Trading day number with the entry day = 1."""
    try:
        entry = _dt.date.fromisoformat(str(rec.entry_date))
    except (TypeError, ValueError):
        return 1
    days = (today - entry).days
    day = 1 + max(0, days)
    return max(1, int(day))


# ---------------------------------------------------------------------------
# open-exits  (~09:30:15 ET)
# ---------------------------------------------------------------------------
def _close_pair(client: Any, plan: ExitPlan, *, dry_run: bool) -> dict:
    """Close both legs with DAY market orders (long = sell, short = buy)."""
    legs = (
        ("L", plan.long_symbol, plan.long_shares, "sell", A.order_tag(plan.pair_id, "L")),
        ("S", plan.short_symbol, plan.short_shares, "buy", A.order_tag(plan.pair_id, "S")),
    )
    submitted: dict[str, Any] = {}
    for leg, symbol, qty, side, cid in legs:
        body = client.build_order(symbol=symbol, qty=int(qty), side=side, client_order_id=cid)
        if dry_run:
            log.info("open-exits: DRY-RUN would submit %s", body)
            submitted[leg] = {"dry_run": True, "symbol": symbol, "qty": int(qty), "side": side}
            continue
        submitted[leg] = client.submit_order(body)
    return submitted


def run_open_exits(args: argparse.Namespace, *, client: Any, store: state.PairStore,
                   today: _dt.date) -> list[dict]:
    """Close pairs marked at after-close, plus gap-through stop/target and Day 15."""
    log.info("open-exits: checking exits (dry_run=%s)", bool(args.dry_run))
    results: list[dict] = []
    for pair_id, rec in sorted(store.open_pairs().items()):
        if rec.status not in (state.STATUS_OPEN, state.STATUS_EXIT_MARKED):
            continue
        decision = None
        day = _holding_day(rec, today)
        if rec.status == state.STATUS_OPEN:
            try:
                open_long = client.last_price(rec.long_symbol)
                open_short = client.last_price(rec.short_symbol)
            except Exception as exc:
                log.warning("open-exits: no open price for %s: %s", pair_id, exc)
                continue
            if open_long is None or open_short is None:
                log.warning("open-exits: incomplete open prices for %s", pair_id)
                continue
            r_spread = strategy.spread_return(float(open_long), float(rec.entry_price_long),
                                              float(open_short), float(rec.entry_price_short))
            decision = strategy.exit_decision(day=day, r_spread=r_spread,
                                              spread_atr20=float(rec.spread_atr20),
                                              initial_gap_long=float(rec.initial_gap_long))
            if not decision.should_exit:
                continue
        reason = decision.reason if decision is not None else (rec.exit_reason or "marked")
        if args.dry_run:
            log.info("open-exits: DRY-RUN would close %s (%s)", pair_id, reason)
            results.append({"pair_id": pair_id, "reason": reason, "dry_run": True})
            continue
        plan = ExitPlan(pair_id, rec.long_symbol, rec.short_symbol,
                        int(rec.long_shares), int(rec.short_shares))
        try:
            _close_pair(client, plan, dry_run=False)
        except Exception as exc:
            log.warning("open-exits: close failed for %s: %s", pair_id, exc)
            results.append({"pair_id": pair_id, "reason": reason, "error": str(exc)})
            continue
        rec.exit_reason = reason
        if rec.status != state.STATUS_EXIT_MARKED:
            rec.transition(state.STATUS_EXIT_MARKED, exit_reason=reason, exit_date=_iso(today))
        rec.transition(state.STATUS_CLOSED, exit_reason=reason, exit_date=_iso(today))
        try:
            rec.exit_price_long = client.last_price(rec.long_symbol)
            rec.exit_price_short = client.last_price(rec.short_symbol)
        except Exception:
            pass
        store.save(rec)
        results.append({"pair_id": pair_id, "reason": reason, "closed": True})
        log.info("open-exits: closed %s (%s)", pair_id, reason)
    return results


# ---------------------------------------------------------------------------
# open-entries  (~09:31:00 ET)
# ---------------------------------------------------------------------------
@dataclass
class _Candidate:
    symbol: str
    cik: Optional[str]
    sic4: Optional[str]
    open_price: float
    prev_close: float
    gap: float


def _scan_long_candidates(client: Any, universe_rows: Iterable[universes.UniverseRecord],
                          today: _dt.date, edgar: Optional[EdgarClient]) -> list[_Candidate]:
    """S&P 400 gap-down names in the window that pass the long-leg filters."""
    sp400 = [u for u in (universe_rows or []) if u.in_index(universes.SP400)]
    by_symbol = {u.ticker: u for u in sp400}
    symbols = sorted(by_symbol)
    if not symbols:
        return []
    try:
        snaps = client.snapshots(symbols)
    except Exception as exc:
        log.warning("open-entries: snapshot fetch failed: %s", exc)
        return []
    t1 = _iso(_prev_weekday(today))
    t0 = _iso(today)
    out: list[_Candidate] = []
    for sym in symbols:
        snap = (snaps or {}).get(sym) or {}
        open_price = (snap.get("latestTrade") or {}).get("p")
        if open_price is None:
            open_price = (snap.get("minuteBar") or {}).get("c")
        prev_close = (snap.get("prevDailyBar") or {}).get("c")
        if open_price is None or prev_close is None:
            continue
        gap = _gap(float(open_price), float(prev_close))
        if gap is None or not strategy.in_long_gap_window(gap):
            continue
        try:
            bars = client.daily_bars(sym, days=30)
        except Exception as exc:
            log.warning("open-entries: bars failed for %s: %s", sym, exc)
            continue
        median_dv = _median_dollar_volume(bars)
        rec = by_symbol[sym]
        cik = rec.cik
        has_8k = False
        if edgar is not None and cik:
            try:
                has_8k = bool(edgar.has_recent_8k(cik, t1, t0))
            except Exception as exc:
                log.warning("open-entries: EDGAR 8-K check failed for %s: %s", sym, exc)
                has_8k = True  # fail closed: no entry when the 8-K check is unavailable
        ok = strategy.is_long_candidate(
            is_sp400=True, open_price=float(open_price), prev_close=float(prev_close),
            median_dollar_volume=median_dv, has_recent_8k=has_8k)
        if not ok:
            continue
        out.append(_Candidate(sym, cik, rec.sic4, float(open_price), float(prev_close), float(gap)))
    return out


def _peer_pool(client: Any, universe_rows: Iterable[universes.UniverseRecord],
               long_symbol: str, long_sic4: str, *, today: Optional[_dt.date] = None,
               edgar: Optional[EdgarClient] = None) -> list[strategy.ShortPeerCandidate]:
    """Same-SIC4 S&P 500+400 peers with asset flags + gap + volume.

    ``has_recent_8k`` is populated the same way for every peer: EDGAR
    ``has_recent_8k(cik, t-1, t)`` (fail closed: an error means True, so the
    peer is excluded).  ``strategy._peer_eligible`` then applies the
    "no 8-K/8-K-A on t-1 or t" rule to short peers too.
    """
    pool = [u for u in (universe_rows or [])
            if u.ticker != long_symbol
            and (u.in_index(universes.SP500) or u.in_index(universes.SP400))]
    pool = [u for u in pool if u.sic4 and long_sic4 and u.sic4 == long_sic4]
    if not pool:
        return []
    symbols = sorted({u.ticker for u in pool})
    by_symbol = {u.ticker: u for u in pool}
    t1 = _iso(_prev_weekday(today)) if today is not None else None
    t0 = _iso(today) if today is not None else None
    try:
        snaps = client.snapshots(symbols)
    except Exception as exc:
        log.warning("open-entries: peer snapshot failed: %s", exc)
        return []
    out: list[strategy.ShortPeerCandidate] = []
    for sym in symbols:
        snap = (snaps or {}).get(sym) or {}
        open_price = (snap.get("latestTrade") or {}).get("p")
        if open_price is None:
            open_price = (snap.get("minuteBar") or {}).get("c")
        prev_close = (snap.get("prevDailyBar") or {}).get("c")
        if open_price is None or prev_close is None:
            continue
        gap = _gap(float(open_price), float(prev_close))
        if gap is None:
            continue
        try:
            flags = client.asset_flags(sym)
        except Exception:
            flags = {}
        try:
            bars = client.daily_bars(sym, days=30)
        except Exception:
            bars = []
        rec = by_symbol.get(sym)
        has_8k = False
        if edgar is not None and rec is not None and rec.cik and t1 and t0:
            try:
                has_8k = bool(edgar.has_recent_8k(rec.cik, t1, t0))
            except Exception as exc:
                log.warning("open-entries: EDGAR 8-K check failed for peer %s: %s", sym, exc)
                has_8k = True      # fail closed: exclude the peer when the check errors
        out.append(strategy.ShortPeerCandidate(
            symbol=sym, sic4=str(long_sic4), gap=float(gap), prev_close=float(prev_close),
            median_dollar_volume=_median_dollar_volume(bars) or 0.0,
            has_recent_8k=has_8k,
            shortable=bool((flags or {}).get("shortable", False)),
            easy_to_borrow=bool((flags or {}).get("easy_to_borrow", False))))
    return out


def _open_pair_symbols(store: state.PairStore) -> set[str]:
    out: set[str] = set()
    for rec in store.open_pairs().values():
        out.add(rec.long_symbol.upper())
        out.add(rec.short_symbol.upper())
    return out


def _existing_orders(rec: state.PairRecord) -> bool:
    orders = rec.extra.get("orders") if isinstance(rec.extra, dict) else None
    return bool(orders)


# ---------------------------------------------------------------------------
# open-entries -- FAST path (reads today's prep cache; never the slow scan)
# ---------------------------------------------------------------------------
def _batched_snapshots(client: Any, symbols: Sequence[str]) -> dict:
    """Opening snapshots for the full pooled universe (S&P 500 + S&P 400).

    Chunked (``prep.SNAPSHOT_CHUNK``) so the whole pool is at most a handful
    of batched calls.  A failed chunk logs a warning and contributes no
    snapshots (those symbols are skipped for this run).
    """
    out: dict = {}
    syms = sorted({str(s).strip().upper() for s in symbols if str(s).strip()})
    for chunk in prep_mod._chunks(syms, prep_mod.SNAPSHOT_CHUNK):
        try:
            got = client.snapshots(chunk) or {}
        except Exception as exc:
            log.warning("open-entries: snapshot chunk failed (%d symbols): %s",
                        len(chunk), exc)
            continue
        if isinstance(got, Mapping):
            out.update(got)
    return out


def _log_stage(stage: str, started: float) -> None:
    log.info("open-entries: stage %s finished in %.2fs", stage, time.monotonic() - started)


def _live_prev_close(snap: Mapping[str, Any], pre: Mapping[str, Any],
                      today: Optional[_dt.date]) -> Optional[float]:
    """Previous close used for the gap at the open.

    Preference: the live snapshot ``prevDailyBar.c`` (after the open this is
    t-1).  Only if that is missing fall back to the prep ``prev_close`` - and
    only when the prep bar is dated the last trading day before today (never
    a stale value from an earlier session).
    """
    live = (snap.get("prevDailyBar") or {}).get("c")
    if live is not None:
        return live
    value = pre.get("prev_close")
    if value is None:
        return None
    when = pre.get("prev_close_date")
    if today is not None:
        t1 = _iso(_prev_weekday(today))
        if when != t1:
            log.warning("open-entries: prep prev_close stamped %s (expected %s); "
                        "ignoring it", when, t1)
            return None
    return value


def _fast_long_candidates(client: Any, payload: dict, snapshots: dict, *,
                          today: Optional[_dt.date] = None,
                          edgar: Optional[EdgarClient] = None) -> list[_Candidate]:
    """Long candidates from the prep cache + today's batched snapshots.

    A candidate that passes the cache filters and the gap window gets one
    fail-closed day-t EDGAR re-check (``_fast_8k_recheck``); an error means
    has_8k=True and the name is not traded.
    """
    cands: list[_Candidate] = []
    universe_rows = prep_mod.universe_rows_from_payload(payload)
    sp400 = [u for u in universe_rows if u.in_index(universes.SP400)]
    for rec in sp400:
        sym = rec.ticker
        snap = (snapshots or {}).get(sym) or {}
        open_price = (snap.get("latestTrade") or {}).get("p")
        if open_price is None:
            open_price = (snap.get("minuteBar") or {}).get("c")
        pre = prep_mod.prep_inputs(payload, sym)
        prev_close = _live_prev_close(snap, pre, today)
        if open_price is None or prev_close is None:
            continue
        gap = _gap(float(open_price), float(prev_close))
        if gap is None or not strategy.in_long_gap_window(gap):
            continue
        has_8k = bool(pre["has_8k_t1"]) or bool(pre["has_8k_t"])
        ok = strategy.is_long_candidate(
            is_sp400=True, open_price=float(open_price), prev_close=float(prev_close),
            median_dollar_volume=pre["median_dollar_volume"], has_recent_8k=has_8k)
        if not ok:
            continue
        cands.append(_Candidate(sym, rec.cik, rec.sic4, float(open_price),
                                float(prev_close), float(gap)))
    out: list[_Candidate] = []
    for cand in cands:
        if today is not None and _fast_8k_recheck(edgar, cand.symbol, cand.cik, today):
            log.info("open-entries: %s has an 8-K dated %s; not a candidate",
                     cand.symbol, _iso(today))
            continue
        out.append(cand)
    return out


def _fast_peer_pool(payload: dict, snapshots: dict, long_symbol: str,
                    long_sic4: str, *, today: Optional[_dt.date] = None,
                    edgar: Optional[EdgarClient] = None) -> list[strategy.ShortPeerCandidate]:
    """Same-SIC4 peer candidates from the prep cache + today's snapshots.

    ``has_recent_8k`` = prep ``has_8k_t1`` (8-K/8-K-A on t-1) OR a fail-closed
    day-t EDGAR re-check (``_fast_8k_recheck``: error -> True).  Set BEFORE
    ``strategy.select_short_peer`` so an 8-K peer is excluded and the next
    eligible peer is chosen, exactly like the tested rules.
    """
    out: list[strategy.ShortPeerCandidate] = []
    for sym in prep_mod.peer_candidates(payload, long_symbol, long_sic4):
        snap = (snapshots or {}).get(sym) or {}
        open_price = (snap.get("latestTrade") or {}).get("p")
        if open_price is None:
            open_price = (snap.get("minuteBar") or {}).get("c")
        pre = prep_mod.prep_inputs(payload, sym)
        prev_close = _live_prev_close(snap, pre, today)
        if open_price is None or prev_close is None:
            continue
        gap = _gap(float(open_price), float(prev_close))
        if gap is None:
            continue
        has_8k = bool(pre["has_8k_t1"]) or bool(pre["has_8k_t"])
        if today is not None and not has_8k:
            has_8k = _fast_8k_recheck(edgar, sym, _cik_for(payload, sym), today)
        out.append(strategy.ShortPeerCandidate(
            symbol=sym, sic4=str(long_sic4), gap=float(gap), prev_close=float(prev_close),
            median_dollar_volume=float(pre["median_dollar_volume"] or 0.0),
            has_recent_8k=has_8k, shortable=bool(pre["shortable"]),
            easy_to_borrow=bool(pre["easy_to_borrow"])))
    return out


def _fast_8k_recheck(edgar: Optional[EdgarClient], symbol: str, cik: Optional[str],
                     today: _dt.date) -> bool:
    """Fail-closed re-check of 8-K/8-K-A filings dated t-1 or t for one symbol.

    Forces a fresh SEC fetch (``force_refresh=True``) so the cache cannot hide
    a filing made since the prep run.  A missing client/CIK or any error means
    ``True`` (no entry / peer excluded).
    """
    if edgar is None or not cik:
        log.warning("open-entries: EDGAR 8-K re-check unavailable for %s (no client/cik); "
                    "fail closed", symbol)
        return True
    t1 = _iso(_prev_weekday(today))
    t0 = _iso(today)
    try:
        return bool(edgar.has_recent_8k(cik, t1, t0, force_refresh=True))
    except Exception as exc:
        log.warning("open-entries: EDGAR 8-K re-check failed for %s: %s", symbol, exc)
        return True                    # fail closed: no entry when the check errors


def run_open_entries_fast(args: argparse.Namespace, *, client: Any, store: state.PairStore,
                          today: _dt.date, edgar: Optional[EdgarClient]) -> dict:
    """Prep-cache entry scan.  Missing/stale/corrupt cache => skip, no trades."""
    started = time.monotonic()
    stage = time.monotonic()
    try:
        payload = prep_mod.load_prep(str(args.state_dir), today)
    except prep_mod.PrepCacheError as exc:
        log.warning("open-entries: prep cache missing/stale for %s; skipping entries (%s)",
                    _iso(today), exc)
        return {"candidates": 0, "opened": [], "skipped": [],
                "prep": {"skipped": True, "reason": str(exc)},
                "elapsed_s": time.monotonic() - started}
    _log_stage("prep_load", stage)

    stage = time.monotonic()
    universe_rows = prep_mod.universe_rows_from_payload(payload)
    pooled = sorted(u.ticker for u in universe_rows
                    if u.in_index(universes.SP400) or u.in_index(universes.SP500))
    snaps = _batched_snapshots(client, pooled)
    _log_stage("snapshots", stage)

    stage = time.monotonic()
    candidates = _fast_long_candidates(client, payload, snaps, today=today, edgar=edgar)
    _log_stage("long_scan", stage)

    summary: dict[str, Any] = {"candidates": len(candidates), "opened": [], "skipped": []}
    if not candidates:
        log.info("open-entries: fast path total %.2fs (candidates=0)",
                 time.monotonic() - started)
        summary["elapsed_s"] = time.monotonic() - started
        return summary
    try:
        live_positions = client.positions()
        open_orders = client.open_orders()
    except Exception as exc:
        log.warning("open-entries: position/order fetch failed: %s", exc)
        summary["error"] = str(exc)
        summary["elapsed_s"] = time.monotonic() - started
        return summary
    open_syms = _open_pair_symbols(store)
    equity = None
    for cand in candidates:
        if not sizing.can_open_new_pair(store.open_pair_count(), args.max_pairs):
            summary["skipped"].append({"symbol": cand.symbol, "reason": "max_pairs"})
            continue
        if equity is None:
            try:
                equity = float(client.equity())
            except Exception as exc:
                log.warning("open-entries: equity fetch failed: %s", exc)
                summary["error"] = str(exc)
                break
        peers = _fast_peer_pool(payload, snaps, cand.symbol, cand.sic4 or "",
                                today=today, edgar=edgar)
        if not peers:
            summary["skipped"].append({"symbol": cand.symbol, "reason": "no_peer"})
            continue
        peer = strategy.select_short_peer(peers, long_symbol=cand.symbol,
                                         long_sic4=cand.sic4 or "")
        if peer is None:
            summary["skipped"].append({"symbol": cand.symbol, "reason": "no_peer"})
            continue
        directions = {cand.symbol: "buy", peer.symbol: "sell"}
        surviving, skips = A.collision_guard(
            [cand.symbol, peer.symbol], live_positions=live_positions,
            open_orders=open_orders, open_pair_symbols=open_syms, directions=directions)
        for skip in skips:
            summary["skipped"].append({"symbol": skip.symbol, "reason": skip.reason})
        if set(surviving) != {cand.symbol, peer.symbol}:
            continue
        pair_id = f"x226-{today.strftime('%Y%m%d')}-{cand.symbol}-{peer.symbol}"
        peer_open = peer.prev_close * (1.0 + peer.gap)
        sizing_result = sizing.size_pair(equity=equity, long_price=cand.open_price,
                                         short_price=peer_open,
                                         leg_pct=float(args.leg_pct))
        if not sizing_result.ok:
            summary["skipped"].append({"symbol": cand.symbol, "reason": sizing_result.reason})
            continue
        if args.dry_run:
            log.info("open-entries: DRY-RUN would open %s (long %s x%s, short %s x%s)",
                     pair_id, cand.symbol, sizing_result.long.shares,
                     peer.symbol, sizing_result.short.shares)
            summary["opened"].append({"pair_id": pair_id, "dry_run": True})
            open_syms.update({cand.symbol, peer.symbol})
            continue
        exec_res = A.execute_pair(client, pair_id, cand.symbol, int(sizing_result.long.shares),
                                  peer.symbol, int(sizing_result.short.shares))
        if exec_res.outcome != "both_filled":
            log.warning("open-entries: %s outcome=%s (%s)", pair_id, exec_res.outcome,
                        exec_res.reason or exec_res.error)
            summary["skipped"].append({"symbol": cand.symbol,
                                       "reason": f"execution_{exec_res.outcome}"})
            continue
        spread_atr = _entry_spread_atr_from_prep(payload, cand.symbol, peer.symbol)
        if spread_atr is None:
            spread_atr = 0.0
        rec = state.new_pair_record(
            pair_id=pair_id, long_symbol=cand.symbol, short_symbol=peer.symbol,
            long_shares=int(sizing_result.long.shares),
            short_shares=int(sizing_result.short.shares),
            entry_price_long=cand.open_price, entry_price_short=peer_open,
            entry_date=_iso(today), initial_gap_long=cand.gap, spread_atr20=spread_atr)
        rec.extra = {"orders": {"long": exec_res.long_order, "short": exec_res.short_order},
                     "gap_short": peer.gap}
        store.save(rec)
        summary["opened"].append({"pair_id": pair_id})
        open_syms.update({cand.symbol, peer.symbol})
        log.info("open-entries: opened %s", pair_id)
    summary["elapsed_s"] = time.monotonic() - started
    log.info("open-entries: fast path total %.2fs (candidates=%d opened=%d)",
             summary["elapsed_s"], len(candidates), len(summary["opened"]))
    return summary


def _cik_for(payload: dict, symbol: str) -> Optional[str]:
    sym = str(symbol).strip().upper()
    for row in payload.get("universe") or ():
        if str(row.get("ticker") or "").upper() == sym:
            return row.get("cik")
    return None


def _entry_spread_atr_from_prep(payload: dict, long_symbol: str,
                                short_symbol: str) -> Optional[float]:
    """spread_atr20 from cached daily closes (same math as _entry_spread_atr)."""
    lc = prep_mod.prep_inputs(payload, long_symbol)["closes"]
    sc = prep_mod.prep_inputs(payload, short_symbol)["closes"]
    n = min(len(lc), len(sc)) - 1
    if n < strategy.MIN_HISTORY_DAYS:
        return None
    returns = []
    for i in range(n - strategy.SPREAD_ATR_DAYS, n):
        if lc[i] <= 0 or sc[i] <= 0:
            return None
        returns.append(strategy.spread_return(lc[i + 1], lc[i], sc[i + 1], sc[i]))
    return strategy.spread_atr20(returns)


def run_open_entries(args: argparse.Namespace, *, client: Any, store: state.PairStore,
                     today: _dt.date, edgar: Optional[EdgarClient] = None,
                     universe_rows: Optional[Sequence[universes.UniverseRecord]] = None) -> dict:
    """Scan, filter, collision-guard, size and execute paired entries."""
    log.info("open-entries: scanning (max_pairs=%s leg_pct=%s dry_run=%s)",
             args.max_pairs, args.leg_pct, bool(args.dry_run))
    if edgar is None:
        edgar = _edgar_client(str(args.state_dir))
    if universe_rows is None:
        # Production path: fast prep-cache scan.  Never falls back to the
        # slow full universe/SIC scan after the open.
        return run_open_entries_fast(args, client=client, store=store,
                                     today=today, edgar=edgar)
    candidates = _scan_long_candidates(client, universe_rows, today, edgar)
    summary: dict[str, Any] = {"candidates": len(candidates), "opened": [], "skipped": []}
    if not candidates:
        return summary
    try:
        live_positions = client.positions()
        open_orders = client.open_orders()
    except Exception as exc:
        log.warning("open-entries: position/order fetch failed: %s", exc)
        summary["error"] = str(exc)
        return summary
    open_syms = _open_pair_symbols(store)
    equity = None
    for cand in candidates:
        if not sizing.can_open_new_pair(store.open_pair_count(), args.max_pairs):
            summary["skipped"].append({"symbol": cand.symbol, "reason": "max_pairs"})
            continue
        if equity is None:
            try:
                equity = float(client.equity())
            except Exception as exc:
                log.warning("open-entries: equity fetch failed: %s", exc)
                summary["error"] = str(exc)
                return summary
        peers = _peer_pool(client, universe_rows, cand.symbol, cand.sic4 or "",
                           today=today, edgar=edgar)
        if not peers:
            summary["skipped"].append({"symbol": cand.symbol, "reason": "no_peer"})
            continue
        peer = strategy.select_short_peer(peers, long_symbol=cand.symbol,
                                         long_sic4=cand.sic4 or "")
        if peer is None:
            summary["skipped"].append({"symbol": cand.symbol, "reason": "no_peer"})
            continue
        directions = {cand.symbol: "buy", peer.symbol: "sell"}
        surviving, skips = A.collision_guard(
            [cand.symbol, peer.symbol], live_positions=live_positions,
            open_orders=open_orders, open_pair_symbols=open_syms, directions=directions)
        for skip in skips:
            summary["skipped"].append({"symbol": skip.symbol, "reason": skip.reason})
        if set(surviving) != {cand.symbol, peer.symbol}:
            continue
        pair_id = f"x226-{today.strftime('%Y%m%d')}-{cand.symbol}-{peer.symbol}"
        # Peer fill price for sizing: the peer's opening price (gap applied).
        peer_open = peer.prev_close * (1.0 + peer.gap)
        sizing_result = sizing.size_pair(equity=equity, long_price=cand.open_price,
                                         short_price=peer_open,
                                         leg_pct=float(args.leg_pct))
        if not sizing_result.ok:
            summary["skipped"].append({"symbol": cand.symbol, "reason": sizing_result.reason})
            continue
        if args.dry_run:
            log.info("open-entries: DRY-RUN would open %s (long %s x%s, short %s x%s)",
                     pair_id, cand.symbol, sizing_result.long.shares,
                     peer.symbol, sizing_result.short.shares)
            summary["opened"].append({"pair_id": pair_id, "dry_run": True})
            open_syms.update({cand.symbol, peer.symbol})
            continue
        exec_res = A.execute_pair(client, pair_id, cand.symbol, int(sizing_result.long.shares),
                                  peer.symbol, int(sizing_result.short.shares))
        if exec_res.outcome != "both_filled":
            log.warning("open-entries: %s outcome=%s (%s)", pair_id, exec_res.outcome,
                        exec_res.reason or exec_res.error)
            summary["skipped"].append({"symbol": cand.symbol,
                                       "reason": f"execution_{exec_res.outcome}"})
            continue
        spread_atr = _entry_spread_atr(client, cand.symbol, peer.symbol, today)
        if spread_atr is None:
            spread_atr = 0.0
        rec = state.new_pair_record(
            pair_id=pair_id, long_symbol=cand.symbol, short_symbol=peer.symbol,
            long_shares=int(sizing_result.long.shares),
            short_shares=int(sizing_result.short.shares),
            entry_price_long=cand.open_price, entry_price_short=peer_open,
            entry_date=_iso(today), initial_gap_long=cand.gap, spread_atr20=spread_atr)
        rec.extra = {"orders": {"long": exec_res.long_order, "short": exec_res.short_order},
                     "gap_short": peer.gap}
        store.save(rec)
        summary["opened"].append({"pair_id": pair_id})
        open_syms.update({cand.symbol, peer.symbol})
        log.info("open-entries: opened %s", pair_id)
    return summary


def _entry_spread_atr(client: Any, long_symbol: str, short_symbol: str,
                      today: _dt.date) -> Optional[float]:
    """20-day mean absolute spread return BEFORE entry (None if short history)."""
    try:
        lb = client.daily_bars(long_symbol, days=40)
        sb = client.daily_bars(short_symbol, days=40)
    except Exception:
        return None
    def _closes(bars):
        out = []
        for b in bars or ():
            try:
                out.append(float(b.get("c")))
            except (TypeError, ValueError):
                pass
        return out
    lc, sc = _closes(lb), _closes(sb)
    n = min(len(lc), len(sc)) - 1
    if n < strategy.MIN_HISTORY_DAYS:
        return None
    returns = []
    for i in range(n - strategy.SPREAD_ATR_DAYS, n):
        if lc[i] <= 0 or sc[i] <= 0:
            return None
        returns.append(strategy.spread_return(lc[i + 1], lc[i], sc[i + 1], sc[i]))
    return strategy.spread_atr20(returns)


# ---------------------------------------------------------------------------
# prep  (08:30 ET, pre-market prep cache)
# ---------------------------------------------------------------------------
def run_prep(args: argparse.Namespace, *, client: Any, store: state.PairStore,
             today: _dt.date, edgar: Optional[EdgarClient] = None,
             universe_rows: Optional[Sequence[universes.UniverseRecord]] = None) -> dict:
    """Build the pre-market prep cache.  Never places orders, never trades."""
    started = time.monotonic()
    log.info("prep: building prep cache for %s (dry_run=%s)", _iso(today), bool(args.dry_run))
    if edgar is None:
        edgar = _edgar_client(str(args.state_dir))
    payload = prep_mod.build_prep_payload(
        client, str(args.state_dir), today=today, edgar=edgar,
        universe_rows=universe_rows, log=log.info)
    path = prep_mod.write_prep(str(args.state_dir), payload)
    elapsed = time.monotonic() - started
    log.info("prep: wrote %s (%s symbols) in %.2fs", path,
             len(payload.get("symbols") or ()), elapsed)
    return {"path": str(path), "symbols": len(payload.get("symbols") or ()),
            "elapsed_s": elapsed, "orders": 0}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def add_common_flags(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument("--leg-pct", type=float, default=sizing.LEG_PCT,
                        help="fraction of equity per leg (default 0.05)")
    parser.add_argument("--max-pairs", type=int, default=sizing.MAX_OPEN_PAIRS,
                        help="max open pairs (default 6)")
    parser.add_argument("--state-dir", default=state.DEFAULT_STATE_DIR,
                        help="state/cache directory (default %s)" % state.DEFAULT_STATE_DIR)
    parser.add_argument("--dry-run", action="store_true",
                        help="log planned orders without submitting anything")
    parser.add_argument("--base-url", default=None,
                        help="Alpaca trading base URL; PAPER only")
    parser.add_argument("--log-level", default="INFO")
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="runner.py",
        description="XDATA-226 (tight_decay) PAPER runner: after-close, open-exits, open-entries")
    add_common_flags(parser)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
            (AFTER_CLOSE, "mark exits at the close (~16:15 ET weekdays)"),
            (OPEN_EXITS, "close marked/stop/target/day-15 pairs at the open (~09:30:15 ET weekdays)"),
            (OPEN_ENTRIES, "scan and open new pairs (~09:31:00 ET weekdays)"),
            (PREP, "build the pre-market prep cache (~08:30 ET weekdays)")):
        child = sub.add_parser(name, help=help_text)
        add_common_flags(child)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=getattr(logging, str(args.log_level).upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # PAPER-ONLY guard: refuse a non-paper base URL before anything else.
    try:
        A.check_paper_base_url(args.base_url or A.PAPER_BASE_URL)
    except A.PaperOnlyError as exc:
        log.error("REFUSING: %s", exc)
        print(f"REFUSING: {exc}", file=sys.stderr)
        return 2
    today = _utc_today()
    store = _store(args.state_dir)
    try:
        client = _build_client(args)
    except A.AlpacaError as exc:
        log.error("cannot build client: %s", exc)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 3
    try:
        if args.command == AFTER_CLOSE:
            run_after_close(args, client=client, store=store, today=today)
        elif args.command == OPEN_EXITS:
            run_open_exits(args, client=client, store=store, today=today)
        elif args.command == OPEN_ENTRIES:
            run_open_entries(args, client=client, store=store, today=today)
        elif args.command == PREP:
            run_prep(args, client=client, store=store, today=today)
        else:                                   # pragma: no cover - argparse guards this
            parser.error(f"unknown command {args.command!r}")
    except A.PaperOnlyError as exc:
        log.error("REFUSING: %s", exc)
        print(f"REFUSING: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
