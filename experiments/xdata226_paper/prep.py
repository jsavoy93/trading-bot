"""XDATA-226 pre-market prep cache (XDATA-226 prep pass).

Pre-market prep runs before the open (08:30 America/New_York weekdays) and
writes one JSON snapshot of everything ``open-entries`` needs that does NOT
depend on today's opening prices:

  * universe rows (S&P 500 + S&P 400) with CIK and 4-digit SIC4;
  * 8-K / 8-K-A flags for t-1, plus any filing dated t already available
    pre-open (``has_8k_t1`` and ``has_8k_t`` per symbol);
  * previous close (``prev_close``) per symbol;
  * 20-day median dollar volume (``median_dollar_volume``) per symbol;
  * daily closes needed for ``spread_atr20`` (``closes`` per symbol);
  * same-SIC4 peer candidate lists (``peers``: SIC4 -> sorted symbols);
  * shortable / easy_to_borrow flags per symbol.

The cache lives at ``<state-dir>/cache/prep/prep-YYYY-MM-DD.json`` and is
written atomically (temp file + rename).  It records the trading date it was
built for (``trading_date``), a schema/version marker (``schema`` = 1) and a
build timestamp (``built_at`` UTC ISO-8601).  Staleness is detected by
comparing ``trading_date`` with the trading date the caller is running for;
an unreadable, corrupt, wrong-schema or stale file is treated as missing
(``PrepCacheError``) and ``open-entries`` skips entries with no trades.

Alpaca calls are batched: one ``/v2/stocks/snapshots`` call for prev closes,
one multi-symbol ``/v2/stocks/bars`` call per 100 symbols, and the
shortable/easy_to_borrow flags come from the cached assets list when the
client can supply it (per-symbol fallback otherwise).
"""

from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from . import universes

SCHEMA = 2
PREP_SUBDIR = Path("cache") / "prep"
PREP_PREFIX = "prep-"
PREP_SUFFIX = ".json"

#: Bars per symbol requested for the 20-day dollar-volume median and the
#: 20-day spread ATR inputs (same lookback as the live scan: days=40).
BARS_DAYS = 40
BARS_CHUNK = 100
SNAPSHOT_CHUNK = 200


class PrepCacheError(RuntimeError):
    """Prep cache missing, unreadable, corrupt, wrong schema or stale."""


def prep_dir(state_dir: str | os.PathLike) -> Path:
    return Path(state_dir) / PREP_SUBDIR


def prep_path(state_dir: str | os.PathLike, trading_date: Any) -> Path:
    day = trading_date if isinstance(trading_date, date) else date.fromisoformat(str(trading_date))
    return prep_dir(state_dir) / f"{PREP_PREFIX}{day.isoformat()}{PREP_SUFFIX}"


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------
def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    data = json.dumps(payload, sort_keys=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def build_payload(*, trading_date: str, t_minus_1: str,
                  built_at: Optional[str] = None,
                  universe: Sequence[Mapping[str, Any]] = (),
                  prev_close: Mapping[str, Optional[float]] = None,
                  median_dollar_volume: Mapping[str, Optional[float]] = None,
                  closes: Mapping[str, Sequence[float]] = None,
                  has_8k_t1: Mapping[str, bool] = None,
                  has_8k_t: Mapping[str, bool] = None,
                  flags: Mapping[str, Mapping[str, Any]] = None,
                  prev_close_date: Mapping[str, str] = None) -> dict:
    """Assemble the prep payload (pure; no IO)."""
    symbols = sorted({str(row["ticker"]) for row in universe if row.get("ticker")})
    peers: dict[str, list[str]] = {}
    for row in universe:
        sym = str(row.get("ticker") or "")
        sic = str(row.get("sic4") or "")
        if not sym or not sic:
            continue
        peers.setdefault(sic, []).append(sym)
    peers = {sic: sorted(set(syms)) for sic, syms in sorted(peers.items())}
    return {
        "schema": SCHEMA,
        "trading_date": str(trading_date),
        "t_minus_1": str(t_minus_1),
        "built_at": built_at or datetime.now(timezone.utc).isoformat(),
        "symbols": symbols,
        "universe": [dict(row) for row in universe],
        "prev_close": {s: (prev_close or {}).get(s) for s in symbols},
        "prev_close_date": {s: ((prev_close_date or {}).get(s) or None)
                            for s in symbols},
        "median_dollar_volume": {s: (median_dollar_volume or {}).get(s) for s in symbols},
        "closes": {s: list((closes or {}).get(s) or []) for s in symbols},
        "has_8k_t1": {s: bool((has_8k_t1 or {}).get(s, False)) for s in symbols},
        "has_8k_t": {s: bool((has_8k_t or {}).get(s, False)) for s in symbols},
        "peers": peers,
        "flags": {s: dict((flags or {}).get(s) or {}) for s in symbols},
    }


def write_prep(state_dir: str | os.PathLike, payload: Mapping[str, Any]) -> Path:
    path = prep_path(state_dir, str(payload["trading_date"]))
    _atomic_write_json(path, payload)
    return path


# ---------------------------------------------------------------------------
# Reading / validation
# ---------------------------------------------------------------------------
def _validate(payload: Any, trading_date: str) -> dict:
    if not isinstance(payload, dict):
        raise PrepCacheError("prep cache is not a JSON object")
    if payload.get("schema") != SCHEMA:
        raise PrepCacheError(
            f"prep cache schema {payload.get('schema')!r} != {SCHEMA}")
    if str(payload.get("trading_date") or "") != str(trading_date):
        raise PrepCacheError(
            f"prep cache is stale: trading_date {payload.get('trading_date')!r} "
            f"!= {trading_date}")
    if not payload.get("built_at"):
        raise PrepCacheError("prep cache has no build timestamp")
    if not isinstance(payload.get("universe"), list) or not payload["universe"]:
        raise PrepCacheError("prep cache has no universe rows")
    if not isinstance(payload.get("peers"), dict):
        raise PrepCacheError("prep cache has no peer lists")
    return payload


def load_prep(state_dir: str | os.PathLike, trading_date: Any) -> dict:
    """Load and validate today's prep cache; raise PrepCacheError otherwise."""
    day = trading_date if isinstance(trading_date, date) else date.fromisoformat(str(trading_date))
    iso = day.isoformat()
    path = prep_path(state_dir, day)
    if not path.exists():
        raise PrepCacheError(f"prep cache missing for {iso} ({path})")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PrepCacheError(f"prep cache unreadable/corrupt for {iso}: {exc}") from exc
    return _validate(payload, iso)


def _opt_float(value: Any) -> Optional[float]:
    try:
        if value is None:
            return None
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out


def universe_rows_from_payload(payload: Mapping[str, Any]) -> list[universes.UniverseRecord]:
    """Rebuild the pooled universe records (ticker, index set, CIK, SIC4)."""
    out: list[universes.UniverseRecord] = []
    for row in payload.get("universe") or ():
        ticker = str(row.get("ticker") or "").strip().upper()
        if not ticker:
            continue
        indices = frozenset(str(i) for i in (row.get("indices") or ()))
        out.append(universes.UniverseRecord(
            ticker=ticker, indices=indices,
            cik=(str(row["cik"]) if row.get("cik") else None),
            sic4=(str(row["sic4"]) if row.get("sic4") else None)))
    return out


def prep_inputs(payload: Mapping[str, Any], symbol: str) -> dict:
    """Per-symbol precomputed inputs from the cache (missing -> None)."""
    sym = str(symbol).strip().upper()
    return {
        "prev_close": _opt_float((payload.get("prev_close") or {}).get(sym)),
        "prev_close_date": ((payload.get("prev_close_date") or {}).get(sym) or None),
        "median_dollar_volume": _opt_float(
            (payload.get("median_dollar_volume") or {}).get(sym)),
        "closes": [float(c) for c in ((payload.get("closes") or {}).get(sym) or ())
                   if _opt_float(c) is not None],
        "has_8k_t1": bool((payload.get("has_8k_t1") or {}).get(sym, False)),
        "has_8k_t": bool((payload.get("has_8k_t") or {}).get(sym, False)),
        "shortable": bool(((payload.get("flags") or {}).get(sym) or {}).get("shortable", False)),
        "easy_to_borrow": bool(
            ((payload.get("flags") or {}).get(sym) or {}).get("easy_to_borrow", False)),
    }


def peer_candidates(payload: Mapping[str, Any], long_symbol: str,
                    long_sic4: str) -> list[str]:
    """Same-SIC4 S&P 500+400 symbols for a long candidate (long excluded)."""
    if not long_sic4:
        return []
    syms = (payload.get("peers") or {}).get(str(long_sic4)) or []
    return [str(s) for s in syms if str(s) != str(long_symbol)]


def has_8k_today(payload: Mapping[str, Any], symbol: str) -> bool:
    return bool(prep_inputs(payload, symbol)["has_8k_t"])


# ---------------------------------------------------------------------------
# Building (network via caller-supplied client / edgar; never places orders)
# ---------------------------------------------------------------------------
def _chunks(seq: Sequence[str], size: int) -> Iterable[list[str]]:
    for i in range(0, len(seq), int(size)):
        yield list(seq[i:i + int(size)])


def _median_dollar_volume(bars: Sequence[Mapping[str, Any]], *, window: int = 20) -> Optional[float]:
    """Same computation as ``runner._median_dollar_volume`` (kept in sync)."""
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


def _closes(bars: Sequence[Mapping[str, Any]]) -> list[float]:
    out: list[float] = []
    for bar in bars or ():
        try:
            out.append(float(bar.get("c")))
        except (TypeError, ValueError):
            pass
    return out


def _snap_open(snap: Mapping[str, Any]) -> Optional[float]:
    """Snapshot open price: latestTrade.p, else minuteBar.c (same as scan)."""
    if not isinstance(snap, Mapping):
        return None
    price = (snap.get("latestTrade") or {}).get("p")
    if price is None:
        price = (snap.get("minuteBar") or {}).get("c")
    return _opt_float(price)


def _bar_day(bar: Mapping[str, Any]) -> Optional[date]:
    """Calendar date of a daily bar's ``t`` timestamp (None if unparseable)."""
    raw = str((bar or {}).get("t") or "").strip()[:10]
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _last_completed_bar(bars: Sequence[Mapping[str, Any]], *,
                        today: date) -> Optional[Mapping[str, Any]]:
    """Latest daily bar dated strictly before ``today`` (None if none)."""
    best: Optional[Mapping[str, Any]] = None
    best_day: Optional[date] = None
    for bar in bars or ():
        if not isinstance(bar, Mapping):
            continue
        day = _bar_day(bar)
        if day is None or day >= today:
            continue
        if best_day is None or day > best_day:
            best, best_day = bar, day
    return best


def _expected_prev_trading_day(today: date) -> date:
    """Last weekday strictly before ``today`` (holidays are not modelled)."""
    d = today - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _snap_prev_close_checked(snap: Mapping[str, Any], *, t1: date) -> Optional[float]:
    """Prev close from a snapshot ONLY when the bar's date is t-1.

    Pre-open the snapshot's ``prevDailyBar`` is t-2 while ``dailyBar`` is
    t-1; after the open ``prevDailyBar`` is t-1.  The bar whose date is t-1
    is used; if neither bar is dated t-1 the value is refused (None).
    """
    if not isinstance(snap, Mapping):
        return None
    for key in ("dailyBar", "prevDailyBar"):
        bar = snap.get(key) or {}
        if not isinstance(bar, Mapping):
            continue
        day = _bar_day(bar)
        if day is not None and day == t1:
            value = _opt_float(bar.get("c"))
            if value is not None:
                return value
    return None


def _prev_close_from_bars(bars: Sequence[Mapping[str, Any]], *,
                          today: date) -> tuple[Optional[float], Optional[str]]:
    """(prev_close, date_iso) from the last completed daily bar < today."""
    bar = _last_completed_bar(bars, today=today)
    if bar is None:
        return None, None
    return _opt_float(bar.get("c")), _bar_day(bar).isoformat()


def _8k_flags_for(edgar: Any, cik: Optional[str], t1: str, t0: str,
                  *, log: Optional[Callable[[str], None]] = None) -> tuple[bool, bool]:
    """(has_8k on t-1, has_8k on t) for one CIK.

    FAIL CLOSED: no EDGAR client, no CIK, or any EDGAR error means
    ``(True, True)`` -- the name is treated as having an 8-K and excluded.
    """
    def _log(msg: str) -> None:
        if log is not None:
            log(msg)

    if edgar is None:
        _log("prep: 8-K check unavailable (no EDGAR client); failing closed")
        return True, True
    if not cik:
        _log("prep: 8-K check unavailable (no CIK); failing closed")
        return True, True
    try:
        has_t1 = bool(edgar.has_recent_8k(cik, t1, t1))
    except Exception as exc:
        _log(f"prep: 8-K check t-1 failed for CIK {cik}: {exc}; failing closed")
        has_t1 = True
    try:
        has_t = bool(edgar.has_recent_8k(cik, t0, t0))
    except Exception as exc:
        _log(f"prep: 8-K check t failed for CIK {cik}: {exc}; failing closed")
        has_t = True
    return has_t1, has_t


def build_prep_payload(client: Any, state_dir: str | os.PathLike, *,
                       today: date, t_minus_1: Optional[date] = None,
                       edgar: Any = None, universe_rows: Optional[Sequence[Any]] = None,
                       log: Optional[Callable[[str], None]] = None) -> dict:
    """Fetch everything for the pre-market prep cache (no orders are sent)."""
    def _log(msg: str) -> None:
        if log is not None:
            log(msg)

    t0 = time.monotonic()
    t1_date = t_minus_1 or (today - timedelta(days=1))
    while t1_date.weekday() >= 5:
        t1_date = t1_date - timedelta(days=1)
    t1_iso, t0_iso = t1_date.isoformat(), today.isoformat()

    # -- stage: universe (constituents + CIK + SIC4 via EDGAR, cached) ----
    if universe_rows is None:
        cache = Path(state_dir) / "cache" / "universes"
        universe_rows = universes.load_universes(
            cache_dir=cache, today=today, edgar_client=edgar, with_sic=True)
    universe: list[dict] = []
    for rec in universe_rows or ():
        universe.append({
            "ticker": rec.ticker,
            "indices": sorted(rec.indices),
            "cik": rec.cik,
            "sic4": rec.sic4,
        })
    symbols = sorted({row["ticker"] for row in universe})
    _log(f"prep: stage universe {len(symbols)} symbols {time.monotonic() - t0:.2f}s")

    # -- stage: daily bars (median dollar volume + closes + prev_close) ---
    # Bars are fetched ONCE, with an explicit start/end and pagination, and
    # only completed bars (date < today) are kept.  prev_close comes from the
    # last completed bar whose date is t-1 (the snapshot's prevDailyBar is
    # t-2 before the open, so it is only a fallback when it is dated t-1).
    t_stage = time.monotonic()
    bars_by_symbol: dict[str, list] = {}
    multi_bars = getattr(client, "daily_bars_multi", None)
    if callable(multi_bars):
        for chunk in _chunks(symbols, BARS_CHUNK):
            try:
                got = multi_bars(chunk, days=BARS_DAYS) or {}
            except Exception as exc:
                _log(f"prep: bars chunk failed ({len(chunk)} symbols): {exc}")
                got = {}
            for sym in chunk:
                bars_by_symbol[sym] = list(got.get(sym) or [])
    else:                                  # pragma: no cover - fallback path
        for sym in symbols:
            try:
                bars_by_symbol[sym] = list(client.daily_bars(sym, days=BARS_DAYS) or [])
            except Exception:
                bars_by_symbol[sym] = []
    median_dv = {s: _median_dollar_volume(bars_by_symbol.get(s) or []) for s in symbols}
    closes = {s: _closes(bars_by_symbol.get(s) or []) for s in symbols}
    _log(f"prep: stage bars {len(symbols)} symbols {time.monotonic() - t_stage:.2f}s")

    # -- stage: previous close sanity check (date of the bar used) --------
    t_stage = time.monotonic()
    prev_close: dict[str, Optional[float]] = {}
    prev_close_date: dict[str, Optional[str]] = {}
    for sym in symbols:
        value, when = _prev_close_from_bars(bars_by_symbol.get(sym) or [],
                                            today=today)
        prev_close[sym] = value
        prev_close_date[sym] = when
        if when is not None and when != t1_iso:
            # The bar used as prev_close is not dated the last trading day
            # before today: do NOT use that value.  Fall back to a checked
            # snapshot bar dated t-1, else skip the symbol.
            _log(f"prep: prev_close for {sym} is dated {when}, expected "
                 f"{t1_iso}; ignoring it and falling back to snapshot / skip")
            prev_close[sym] = None
            prev_close_date[sym] = None
            value, when = None, None
        if when is None:
            # bars missing/unusable -> last chance: snapshot bar dated t-1
            fallback = None
            for snap_chunk in _chunks([sym], SNAPSHOT_CHUNK):
                try:
                    snap = (client.snapshots(snap_chunk) or {}).get(sym) or {}
                except Exception as exc:
                    _log(f"prep: snapshot fallback failed for {sym}: {exc}")
                    snap = {}
                fallback = _snap_prev_close_checked(snap, t1=t1_date)
            if fallback is not None:
                _log(f"prep: prev_close for {sym} from snapshot bar dated "
                     f"{t1_iso} (no usable t-1 daily bar)")
                prev_close[sym] = fallback
                prev_close_date[sym] = t1_iso
            else:
                _log(f"prep: prev_close for {sym} unavailable "
                     f"(no bar dated {t1_iso}); symbol will be skipped")
    _log(f"prep: stage prev_close {len(symbols)} symbols {time.monotonic() - t_stage:.2f}s")

    # -- stage: 8-K flags for t-1 and t (EDGAR, cached, per CIK) ---------
    t_stage = time.monotonic()
    has_8k_t1: dict[str, bool] = {}
    has_8k_t: dict[str, bool] = {}
    for row in universe:
        sym = row["ticker"]
        a, b = _8k_flags_for(edgar, row.get("cik"), t1_iso, t0_iso,
                             log=_log)
        has_8k_t1[sym] = a
        has_8k_t[sym] = b
    _log(f"prep: stage edgar_8k {len(universe)} ciks {time.monotonic() - t_stage:.2f}s")

    # -- stage: shortable / easy_to_borrow flags --------------------------
    t_stage = time.monotonic()
    flags: dict[str, dict] = {}
    listed = None
    assets_list = getattr(client, "assets_list", None)
    if callable(assets_list):
        try:
            listed = assets_list()
        except Exception as exc:
            _log(f"prep: assets list failed: {exc}")
            listed = None
    if isinstance(listed, dict) and listed:
        for sym in symbols:
            asset = listed.get(sym) or {}
            flags[sym] = {"shortable": bool(asset.get("shortable", False)),
                          "easy_to_borrow": bool(asset.get("easy_to_borrow", False)),
                          "tradable": bool(asset.get("tradable", False))}
    else:
        for sym in symbols:
            try:
                got = client.asset_flags(sym) or {}
            except Exception:
                got = {}
            flags[sym] = {"shortable": bool(got.get("shortable", False)),
                          "easy_to_borrow": bool(got.get("easy_to_borrow", False)),
                          "tradable": bool(got.get("tradable", False))}
    _log(f"prep: stage asset_flags {len(symbols)} symbols {time.monotonic() - t_stage:.2f}s")

    payload = build_payload(
        trading_date=t0_iso, t_minus_1=t1_iso,
        universe=universe, prev_close=prev_close,
        median_dollar_volume=median_dv, closes=closes,
        has_8k_t1=has_8k_t1, has_8k_t=has_8k_t, flags=flags,
        prev_close_date=prev_close_date)
    _log(f"prep: total {time.monotonic() - t0:.2f}s")
    return payload
