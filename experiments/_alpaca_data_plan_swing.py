"""ALPACA-DATA-PLAN — one place that knows which Alpaca data plan we run on.

Josh currently pays for Algo Trader Plus (real-time SIP, 10k data calls/min).
The free Basic plan only serves real-time IEX (and delays SIP); SIP history
is available only for requests whose ``end`` is at least ~15 minutes old,
``latest`` quote endpoints work on the ``delayed_sip`` feed, and the data
rate limit drops to 200 calls/min.

``ALPACA_DATA_PLAN`` selects the behaviour:
  - unset / ``plus``  => EXACTLY today's requests (no feed, no end clamp,
    no limiter). Byte-for-byte identical parameters.
  - ``basic``         => feed=sip with ``end`` clamped 16 minutes into the
    past for historical bars, ``delayed_sip`` for latest quotes, and a
    client-side sliding-window limiter (``ALPACA_DATA_MAX_CALLS_PER_MIN``,
    default 180, per process).

Any other value fails closed (``AlpacaDataPlanError``), like
``GAPFADE_ORDER_TIF`` — a typo must never silently change the feed.

The module is import-safe from both the main bot (``src/`` on sys.path) and
the experiments. Experiments that cannot import ``src`` carry a byte-for-byte
copy of this file (``experiments/_alpaca_data_plan_copy.py``); a regression
test asserts the two stay identical.
"""
from __future__ import annotations

import logging
import os
import random
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Deque, Dict, List, Optional

PLAN_ENV = "ALPACA_DATA_PLAN"
PLAN_ALLOWED = ("plus", "basic")
PLAN_DEFAULT = "plus"

MAX_CALLS_ENV = "ALPACA_DATA_MAX_CALLS_PER_MIN"
BASIC_MAX_CALLS_DEFAULT = 180

#: The free plan's SIP history needs the request window to end at least
#: 15 minutes in the past; we use 16 for a safety margin.
CLAMP_MINUTES = 16

WINDOW_SECONDS = 60.0


class AlpacaDataPlanError(ValueError):
    """ALPACA_DATA_PLAN holds an unsupported value (fail closed)."""


def resolve_plan(env: Optional[Dict[str, str]] = None) -> str:
    """The one place ALPACA_DATA_PLAN is read: ``plus`` (default) or ``basic``.

    Unset => ``plus`` (today's behaviour). Set-but-empty or any value outside
    PLAN_ALLOWED raises AlpacaDataPlanError.
    """
    src = os.environ if env is None else env
    raw = src.get(PLAN_ENV)
    if raw is None:
        return PLAN_DEFAULT
    value = str(raw).strip().lower()
    if value not in PLAN_ALLOWED:
        raise AlpacaDataPlanError(
            f"{PLAN_ENV}={raw!r} is not supported; use one of "
            f"{', '.join(PLAN_ALLOWED)} (or unset for {PLAN_DEFAULT!r})")
    return value


def is_basic(env: Optional[Dict[str, str]] = None) -> bool:
    return resolve_plan(env) == "basic"


def _now(now: Optional[datetime] = None) -> datetime:
    return now if now is not None else datetime.now(timezone.utc)


def clamp_end(end: Any, now: Optional[datetime] = None) -> Any:
    """Cap ``end`` at ``now - 16 min`` (basic mode).

    Accepts datetime / pd.Timestamp / ISO strings; the return keeps the input
    type where possible. NaT/None/empty values are returned unchanged so the
    caller behaves exactly as before (Alpaca applies its own default end).
    """
    if not is_basic():
        return end
    import pandas as pd

    if end is None:
        return end
    try:
        if pd.isna(end):
            return end
    except (TypeError, ValueError):
        pass
    # CLAMP_MINUTES / timedelta are resolved as module globals at call time so a
    # caller-supplied ``now`` is never dropped (tests patch these).
    cutoff = _now(now) - timedelta(minutes=CLAMP_MINUTES)
    if isinstance(end, str):
        try:
            ts = pd.Timestamp(end)
        except Exception:
            return end
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        cap = pd.Timestamp(cutoff)
        if cap.tzinfo is None:
            cap = cap.tz_localize("UTC")
        if ts > cap:
            return cap.isoformat().replace("+00:00", "Z")
        return end
    if isinstance(end, pd.Timestamp):
        ts = end
        cap = pd.Timestamp(cutoff)
        if (ts.tzinfo is None) != (cap.tzinfo is None):
            cap = cap.tz_localize("UTC") if ts.tzinfo is None else cap.tz_convert(ts.tzinfo)
        return ts if ts <= cap else cap
    if isinstance(end, datetime):
        ts = end
        cap = cutoff
        if ts.tzinfo is None and cap.tzinfo is not None:
            cap = cap.replace(tzinfo=None)
        elif ts.tzinfo is not None and cap.tzinfo is None:
            cap = cap.replace(tzinfo=ts.tzinfo)
        return ts if ts <= cap else cap
    return end


def safe_clamp_window(start: Any, end: Any, now: Optional[datetime] = None):
    """(start, clamped_end) where ``start`` is pulled back if it is after the
    clamped end. Returns ``(None, None)`` when the clamp leaves no window —
    callers should then produce the same result an empty response gives today.
    """
    clamped = clamp_end(end, now=now)
    if clamped is None or start is None:
        return start, clamped
    try:
        import pandas as pd
        if pd.Timestamp(start) > pd.Timestamp(clamped):
            # Shift the window back by the same length so ``start <= end``;
            # preserves lookback length instead of returning nothing.
            span = pd.Timestamp(end) - pd.Timestamp(start)
            return pd.Timestamp(clamped) - span, clamped
    except Exception:
        return start, clamped
    return start, clamped


def bars_feed():
    """Feed NAME for historical bar requests, or None in plus mode."""
    return "sip" if is_basic() else None


def bars_kwargs() -> Dict[str, Any]:
    """Extra kwargs for a StockBarsRequest / REST bar call: {} in plus mode."""
    if not is_basic():
        return {}
    return {"feed": bars_feed()}


def quote_feed():
    """Feed NAME for latest-quote requests, or None in plus mode."""
    return "delayed_sip" if is_basic() else None


def quote_kwargs() -> Dict[str, Any]:
    if not is_basic():
        return {}
    return {"feed": quote_feed()}


def bars_params(params: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    """Server-side params for a plain-REST bars request.

    Plus mode: the SAME dict object, untouched (byte-identical request).
    Basic mode: a shallow copy with ``feed=sip`` and ``end`` clamped so the
    history is at least 16 minutes old.
    """
    if not is_basic():
        return params
    out = dict(params)
    out["feed"] = "sip"
    if "end" in out:
        out["end"] = clamp_end(out["end"], now=now)
    return out


def summary_line(label: str = "swing") -> str:
    """``data_requests label=<x> plan=<plan> calls=<N> peak_per_min=<M>``."""
    snap = get_counter().snapshot()
    try:
        plan = resolve_plan()
    except AlpacaDataPlanError:
        plan = "invalid"
    return (f"data_requests label={label} plan={plan} "
            f"calls={snap['total']} peak_per_min={snap['window_peak_per_min']}")


def feed_param_name(feed: Any) -> Optional[str]:
    """'sip' / 'delayed_sip' / None for the REST ``feed=`` query param."""
    if feed is None:
        return None
    return str(getattr(feed, "value", feed)).lower()


def requests_per_min_limit(env: Optional[Dict[str, str]] = None) -> Optional[int]:
    """Max data calls per minute for the limiter; None = no limiter (plus)."""
    if not is_basic(env):
        return None
    src = os.environ if env is None else env
    raw = src.get(MAX_CALLS_ENV)
    if raw is None or str(raw).strip() == "":
        return BASIC_MAX_CALLS_DEFAULT
    try:
        value = int(str(raw).strip())
    except ValueError:
        raise AlpacaDataPlanError(
            f"{MAX_CALLS_ENV}={raw!r} is not an integer")
    if value <= 0:
        raise AlpacaDataPlanError(
            f"{MAX_CALLS_ENV}={raw!r} must be a positive integer")
    return value


class RateLimiter:
    """Sliding-window limiter: at most ``limit`` permits per ``window`` seconds.

    Blocks (sleeps) instead of erroring. ``clock``/``sleeper`` are injectable
    for tests. A no-op when ``limit`` is None (plus mode).
    """

    def __init__(self, limit: Optional[int], window: float = WINDOW_SECONDS,
                 clock: Optional[Callable[[], float]] = None,
                 sleeper: Optional[Callable[[float], None]] = None):
        self.limit = limit
        self.window = float(window)
        self._clock = clock or time.monotonic
        self._sleep = sleeper or time.sleep
        self._hits: Deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        if not self.limit:
            return
        while True:
            with self._lock:
                now = self._clock()
                while self._hits and now - self._hits[0] >= self.window:
                    self._hits.popleft()
                if len(self._hits) < self.limit:
                    self._hits.append(now)
                    return
                wait = self.window - (now - self._hits[0])
            if wait > 0:
                self._sleep(wait)

    def window_calls(self) -> int:
        with self._lock:
            now = self._clock()
            while self._hits and now - self._hits[0] >= self.window:
                self._hits.popleft()
            return len(self._hits)


_LIMITER_LOCK = threading.Lock()
_LIMITER: Optional[RateLimiter] = None


def get_limiter() -> RateLimiter:
    """Process-wide limiter built from the env on first use."""
    global _LIMITER
    with _LIMITER_LOCK:
        if _LIMITER is None:
            _LIMITER = RateLimiter(requests_per_min_limit())
        return _LIMITER


def reset_limiter() -> None:
    """Tests only: forget the process-wide limiter."""
    global _LIMITER
    with _LIMITER_LOCK:
        _LIMITER = None


def acquire() -> None:
    get_limiter().acquire()


# ------------------------------------------------------------- counting
class RequestCounter:
    """Counts data API calls per process and tracks the busiest 60 s window."""

    def __init__(self, clock: Optional[Callable[[], float]] = None):
        self._clock = clock or time.monotonic
        self.total = 0
        self._window: Deque[float] = deque()
        self.peak_window = 0
        self._lock = threading.Lock()

    def record(self, n: int = 1) -> None:
        with self._lock:
            now = self._clock()
            self.total += n
            for _ in range(n):
                self._window.append(now)
            while self._window and now - self._window[0] >= WINDOW_SECONDS:
                self._window.popleft()
            if len(self._window) > self.peak_window:
                self.peak_window = len(self._window)

    def window_calls(self) -> int:
        with self._lock:
            now = self._clock()
            while self._window and now - self._window[0] >= WINDOW_SECONDS:
                self._window.popleft()
            return len(self._window)

    def snapshot(self) -> Dict[str, int]:
        with self._lock:
            return {"total": self.total, "window_peak_per_min": self.peak_window}


_COUNTER_LOCK = threading.Lock()
_COUNTER: Optional[RequestCounter] = None


def get_counter() -> RequestCounter:
    global _COUNTER
    with _COUNTER_LOCK:
        if _COUNTER is None:
            _COUNTER = RequestCounter()
        return _COUNTER


def reset_counter() -> None:
    global _COUNTER
    with _COUNTER_LOCK:
        _COUNTER = None


def note_call(n: int = 1) -> None:
    """Record data API calls on the process-wide counter."""
    get_counter().record(n)


def cycle_log_line(cycle: int) -> str:
    """One-line per-cycle summary (no keys, no symbols)."""
    snap = get_counter().snapshot()
    try:
        plan = resolve_plan()
    except AlpacaDataPlanError:
        plan = "invalid"
    return (f"data_requests cycle={cycle} calls={snap['total']} plan={plan} "
            f"window_peak_per_min={snap['window_peak_per_min']}")


def log_cycle(cycle: int) -> str:
    line = cycle_log_line(cycle)
    logging.info(line)
    return line


def summary_log_line(run: str = "swing") -> str:
    snap = get_counter().snapshot()
    try:
        plan = resolve_plan()
    except AlpacaDataPlanError:
        plan = "invalid"
    return (f"data_requests run={run} calls={snap['total']} plan={plan} "
            f"window_peak_per_min={snap['window_peak_per_min']}")


def log_summary(run: str = "swing") -> str:
    line = summary_log_line(run)
    logging.info(line)
    return line


# ---------------------------------------------------------- 429 backoff
RETRY_BASE_S = 1.0
RETRY_MAX_S = 30.0
RETRY_CAP_S = 60.0


def retry_delays(max_retries: int = 4,
                 random_fn: Optional[Callable[[], float]] = None) -> List[float]:
    """Bounded exponential backoff with jitter (seconds) for 429 retries."""
    rnd = random_fn or random.random
    out = []
    for i in range(max_retries):
        base = min(RETRY_MAX_S, RETRY_BASE_S * (2 ** i))
        out.append(base + rnd() * base * 0.25)
    return out


def retry_after_seconds(headers: Any) -> Optional[float]:
    """Seconds from a numeric Retry-After header, if present and sane."""
    if not headers:
        return None
    try:
        raw = headers.get("Retry-After") if hasattr(headers, "get") else None
    except Exception:
        return None
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value < 0:
        return None
    return min(value, RETRY_CAP_S)


def call_with_retry(fn: Callable[[], Any],
                    is_rate_limited: Optional[Callable[[Any], bool]] = None,
                    headers_of: Optional[Callable[[Any], Any]] = None,
                    sleeper: Optional[Callable[[float], None]] = None,
                    max_retries: int = 4,
                    random_fn: Optional[Callable[[], float]] = None) -> Any:
    """Call ``fn``, retrying bounded times when it reports a 429.

    ``fn`` may either raise an exception whose object carries ``status_code``/
    ``response`` or return a response-like object. The final attempt's result
    is returned unchanged so the caller keeps today's failure behaviour.
    """
    sleep = sleeper or time.sleep
    delays = retry_delays(max_retries, random_fn=random_fn)
    attempt = 0
    while True:
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001 - re-raised unless a 429
            limited = False
            if is_rate_limited is not None:
                try:
                    limited = is_rate_limited(exc)
                except Exception:
                    limited = False
            if not limited or attempt >= len(delays):
                raise
            aw = retry_after_seconds(headers_of(exc) if headers_of else None)
            sleep(aw if aw is not None else delays[attempt])
            attempt += 1
            continue
        if is_rate_limited is not None and is_rate_limited(result):
            if attempt >= len(delays):
                return result
            aw = retry_after_seconds(headers_of(result) if headers_of else None)
            sleep(aw if aw is not None else delays[attempt])
            attempt += 1
            continue
        return result


def call_limited_with_retry(fn: Callable[[], Any],
                            is_rate_limited: Optional[Callable[[Any], bool]] = None,
                            headers_of: Optional[Callable[[Any], Any]] = None,
                            sleeper: Optional[Callable[[float], None]] = None,
                            max_retries: int = 4,
                            random_fn: Optional[Callable[[], float]] = None,
                            acquire_fn: Optional[Callable[[], None]] = None,
                            note_fn: Optional[Callable[[], None]] = None) -> Any:
    """``call_with_retry`` where EVERY attempt is paced and counted.

    Before each attempt (the first one and every retry) ``acquire_fn``
    (default: this module's ``acquire``) is called once and then ``note_fn``
    (default: ``note_call``). Callers must NOT count the call separately.
    """
    pace = acquire_fn if acquire_fn is not None else acquire
    note = note_fn if note_fn is not None else note_call

    def _fn() -> Any:
        pace()
        note()
        return fn()

    return call_with_retry(_fn, is_rate_limited=is_rate_limited,
                           headers_of=headers_of, sleeper=sleeper,
                           max_retries=max_retries, random_fn=random_fn)


def chunked(symbols: Any, size: int = 100) -> List[List[str]]:
    """Unique symbols (order preserved) split into lists of at most ``size``."""
    seen: List[str] = []
    have = set()
    for sym in symbols:
        if sym in have:
            continue
        have.add(sym)
        seen.append(sym)
    size = max(1, int(size))
    return [seen[i:i + size] for i in range(0, len(seen), size)]


def fetch_multi_bars(session_get: Callable[..., Any], url: str, headers: Any,
                     symbols: Any, base_params: Dict[str, Any],
                     chunk_size: int = 100, retry: bool = True,
                     now: Optional[datetime] = None,
                     is_rate_limited: Optional[Callable[[Any], bool]] = None,
                     acquire_fn: Optional[Callable[[], None]] = None,
                     note_fn: Optional[Callable[[], None]] = None,
                     max_pages: int = 50) -> Dict[str, Any]:
    """Basic-mode multi-symbol bars fetch (``GET /v2/stocks/bars``).

    Returns ``{"bars": {SYMBOL: [row dicts in ascending t order]},
    "errors": set_of_symbols_on_failed_chunks}``. ``session_get`` is called as
    ``session_get(url, params=..., headers=..., timeout=30)``; ``url`` is the
    *base* data URL (``/v2/stocks/bars`` is appended if missing).
    A failed chunk (non-200 after retries) is reported in ``errors`` so the
    caller can fall back to the per-symbol path; symbols are never dropped.
    """
    limit_of = is_rate_limited or (lambda resp: getattr(resp, "status_code", None) == 429)
    endpoint = url if url.rstrip("/").endswith("/v2/stocks/bars") else url.rstrip("/") + "/v2/stocks/bars"
    out: Dict[str, List[Any]] = {}
    errors = set()
    for chunk in chunked(symbols, chunk_size):
        params = bars_params(dict(base_params), now=now)
        params["symbols"] = ",".join(chunk)
        params["limit"] = 10000
        page = 0
        failed = False
        # Accumulate this chunk's rows privately; merge into ``out`` only if
        # the whole chunk (every page) succeeded.
        pending: Dict[str, List[Any]] = {}
        while True:
            current = dict(params)
            try:
                resp = call_limited_with_retry(
                    lambda p=current: session_get(endpoint, params=p, headers=headers, timeout=30),
                    is_rate_limited=limit_of, acquire_fn=acquire_fn, note_fn=note_fn)
            except Exception:
                failed = True
                break
            if getattr(resp, "status_code", None) != 200:
                failed = True
                break
            body = resp.json() or {}
            for sym, rows in (body.get("bars") or {}).items():
                pending.setdefault(sym, []).extend(rows or [])
            token = body.get("next_page_token")
            page += 1
            if not token:
                break
            if page >= max_pages:
                # Truncation: more pages exist but we refuse to continue.
                failed = True
                break
            params["page_token"] = token
        if failed:
            errors.update(chunk)
        else:
            for sym, rows in pending.items():
                out.setdefault(sym, []).extend(rows)
    return {"bars": out, "errors": errors}
