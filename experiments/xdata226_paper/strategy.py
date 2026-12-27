"""XDATA-226 (tight_decay) pure strategy logic (FROZEN SPEC part 1).

No network, no file I/O, no Alpaca SDK, no third-party imports: every input
is passed in by the caller (the Alpaca paper runner wires them in part 2/3).
The frozen numbers are module-level named constants; do not tune them here.

Strategy in one paragraph: a member of the current S&P 400 gaps down between
-4% and -3% overnight (strictly greater than -4.0%, at most -3.0%; the live
gap-fade strategy owns gap <= -4.0%, so the windows are disjoint). It is
bought at the open and an S&P 500 or S&P 400 peer with the EXACT same 4-digit
SIC code that gapped up (>= 0, preferring a gap in [0, +0.01] closest to
+0.005) is shorted at the open. The pair is closed when the spread return
r_spread = r_long - r_short hits a hard stop of -1.5 * spread_atr20, or a
time-decaying profit target as a fraction of the initial |gap_long|, or at
the day-15 open at the latest.

Interpretation notes (frozen by the spec, recorded here so no later part
re-reads them differently):

(a) ``spread_atr20`` is the mean of the ABSOLUTE daily spread returns over
    the 20 trading days before entry: mean(|spread_d|) for those 20 days
    (spread_d = that day's close-to-close return of the long minus the same
    return of the short). It is a positive volatility-like number.
(b) The entry day counts as trading day 1. All returns are measured from the
    entry open prices: at trading day N the long's return is
    price_long(N) / entry_open_long - 1 and likewise for the short, where
    N = 1 is the entry day itself (so day 1 observes the same-day open/close
    or intraday price supplied by the runner).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Optional, Sequence

# ---------------------------------------------------------------------------
# Frozen numbers (XDATA-226). Never tune these in code.
# ---------------------------------------------------------------------------
GAP_MIN_EXCLUSIVE = -0.04          # gap must be STRICTLY greater than -4.0%
GAP_MAX_INCLUSIVE = -0.03          # and <= -3.0% (live gap-fade owns <= -4.0%)
MIN_PREV_CLOSE = 5.00              # previous close price floor, USD
MIN_MEDIAN_DOLLAR_VOLUME = 5_000_000.0   # 20-day median daily dollar volume
STOP_ATR_MULT = 1.5                # hard stop: r_spread <= -1.5 * spread_atr20
MAX_HOLD_DAYS = 15                 # day 15 cap: force-close at the day-15 open
SPREAD_ATR_DAYS = 20               # trailing days needed for spread_atr20
MIN_HISTORY_DAYS = SPREAD_ATR_DAYS  # fewer than 20 days => no entry

# Time-decaying profit target as a fraction of the initial |gap_long|.
# Key = trading day number (entry day = day 1). Days beyond the table use
# the day-5+ floor of 0.00 (exit at open once spread >= 0).
DECAY_TARGET_TABLE = {1: 1.00, 2: 0.75, 3: 0.50, 4: 0.25}
DECAY_TARGET_FLOOR = 0.00

# Short peer gap selection: prefer a gap inside [0.0, +0.01] closest to
# +0.005, else the gap closest to 0.0.
SHORT_PEER_GAP_MIN = 0.0           # gap >= 0.0 enforced
SHORT_PEER_BAND_MIN = 0.0
SHORT_PEER_BAND_MAX = 0.01
SHORT_PEER_BAND_TARGET = 0.005
SHORT_PEER_FALLBACK_TARGET = 0.0

# Exit reasons (strings recorded in pair state).
EXIT_STOP = "stop"
EXIT_PROFIT_TARGET = "profit_target"
EXIT_DECAY = "decay_target"
EXIT_TIME_CAP = "time_cap"

# Tolerance for float boundary comparisons so a value that is mathematically
# exactly on a frozen boundary (e.g. -1.5 * spread_atr20) is treated as on it.
_EPS = 1e-12


@dataclass(frozen=True)
class ShortPeerCandidate:
    """One candidate short leg (all fields supplied by the caller)."""

    symbol: str
    sic4: str
    gap: float
    prev_close: float
    median_dollar_volume: float
    has_recent_8k: bool = False
    shortable: bool = True
    easy_to_borrow: bool = True


@dataclass(frozen=True)
class ExitDecision:
    """Result of one exit evaluation."""

    should_exit: bool
    reason: Optional[str]
    target_fraction: float
    r_spread: float


def overnight_gap(open_price: float, prev_close: float) -> float:
    """Overnight gap = open / prev_close - 1."""
    if prev_close is None or prev_close <= 0:
        raise ValueError("prev_close must be positive")
    return open_price / prev_close - 1.0


def in_long_gap_window(gap: float) -> bool:
    """True when gap is strictly in (-0.04, -0.03].

    -0.04 excluded, -0.03 included. Disjoint from the live gap-fade
    strategy's gap <= -4.0% signal. Boundaries are compared with a tiny
    tolerance so a value mathematically equal to a boundary lands the same
    way it would by exact arithmetic.
    """
    return gap > GAP_MIN_EXCLUSIVE + _EPS and gap <= GAP_MAX_INCLUSIVE + _EPS


def is_long_candidate(
    *,
    is_sp400: bool,
    open_price: float,
    prev_close: float,
    median_dollar_volume: float,
    has_recent_8k: bool,
) -> bool:
    """Long-leg entry filter (SPEC item 1). All inputs are caller-supplied.

    Requires: current S&P 400 member; overnight gap strictly in
    (-0.04, -0.03]; prev_close >= 5.00; 20-day median daily dollar volume
    >= 5,000,000; no SEC EDGAR 8-K or 8-K/A filed on t-1 or t.
    """
    if not is_sp400:
        return False
    if has_recent_8k:
        return False
    if prev_close is None or prev_close < MIN_PREV_CLOSE:
        return False
    if median_dollar_volume is None or median_dollar_volume < MIN_MEDIAN_DOLLAR_VOLUME:
        return False
    if open_price is None or open_price <= 0:
        return False
    gap = overnight_gap(open_price, prev_close)
    return in_long_gap_window(gap)


def spread_atr20(spread_returns: Sequence[float]) -> Optional[float]:
    """Mean absolute daily spread return over the 20 days before entry.

    ``spread_returns`` are the daily spread returns (long_return -
    short_return) for the trailing window. Returns None when fewer than 20
    observations are supplied, which the caller must treat as "no entry"
    (SPEC item 3).
    """
    values = list(spread_returns)
    if len(values) < MIN_HISTORY_DAYS:
        return None
    window = values[-SPREAD_ATR_DAYS:]
    return sum(abs(v) for v in window) / float(SPREAD_ATR_DAYS)


def has_enough_history(history_days: int) -> bool:
    """An entry needs at least 20 days of history (SPEC item 3)."""
    return history_days >= MIN_HISTORY_DAYS


def _peer_eligible(peer: ShortPeerCandidate, long_symbol: str, long_sic4: str) -> bool:
    """Short-leg eligibility filter (SPEC item 2), excluding the gap pref."""
    if peer.symbol == long_symbol:
        return False
    if str(peer.sic4) != str(long_sic4):
        return False
    if peer.gap is None or peer.gap < SHORT_PEER_GAP_MIN - _EPS:
        return False
    if peer.prev_close is None or peer.prev_close < MIN_PREV_CLOSE:
        return False
    if peer.median_dollar_volume is None or peer.median_dollar_volume < MIN_MEDIAN_DOLLAR_VOLUME:
        return False
    if peer.has_recent_8k:
        return False
    if not peer.shortable:
        return False
    if not peer.easy_to_borrow:
        return False
    return True


def select_short_peer(
    peers: Iterable[ShortPeerCandidate],
    *,
    long_symbol: str,
    long_sic4: str,
) -> Optional[ShortPeerCandidate]:
    """Pick the deterministic short peer for the long candidate (SPEC item 2).

    Pool = S&P 500 + S&P 400 (already merged by the caller), the long
    candidate itself excluded, EXACT same 4-digit SIC, gap >= 0, prev_close
    >= 5.00, 20-day median dollar volume >= 5,000,000, no recent 8-K/A,
    shortable and easy_to_borrow. Among eligible peers prefer a gap inside
    [0.0, +0.01] closest to +0.005; if none is in that band, the gap
    closest to 0.0.

    Tie-break when distances are equal: higher 20-day median dollar volume,
    then alphabetical ticker. Returns None when nothing is eligible.
    """
    eligible = [p for p in peers if _peer_eligible(p, long_symbol, long_sic4)]
    if not eligible:
        return None
    in_band = [
        p for p in eligible
        if p.gap >= SHORT_PEER_BAND_MIN - _EPS and p.gap <= SHORT_PEER_BAND_MAX + _EPS
    ]
    if in_band:
        pool = in_band
        distance = lambda p: abs(p.gap - SHORT_PEER_BAND_TARGET)  # noqa: E731
    else:
        pool = eligible
        distance = lambda p: abs(p.gap - SHORT_PEER_FALLBACK_TARGET)  # noqa: E731
    return min(pool, key=lambda p: (round(distance(p), 12), -p.median_dollar_volume, p.symbol))


def decay_target_fraction(day: int) -> float:
    """Profit-target fraction of the initial |gap_long| for a trading day.

    Day 1 = 1.00, day 2 = 0.75, day 3 = 0.50, day 4 = 0.25, day 5+ = 0.00.
    The entry day is trading day 1 (SPEC interpretation note (b)).
    """
    if day < 1:
        raise ValueError("trading day must be >= 1 (entry day is day 1)")
    if day > 4:
        return DECAY_TARGET_FLOOR
    return DECAY_TARGET_TABLE[day]


def exit_decision(
    *,
    day: int,
    r_spread: float,
    spread_atr20: float,
    initial_gap_long: float,
) -> ExitDecision:
    """Evaluate the tight_decay exit rules for one trading day (SPEC item 4).

    Returns measured from the entry open prices; ``day`` is the trading day
    number with the entry day = day 1; ``initial_gap_long`` is the frozen
    entry gap (negative) whose absolute value scales the profit target.

    Order of checks:
    1. Hard stop: r_spread <= -1.5 * spread_atr20 (boundary included).
    2. Day 15 cap: force-close at the day-15 open (MAX_HOLD_DAYS).
    3. Time-decaying profit target: r_spread >= target_fraction *
       |initial_gap_long| where target_fraction is 1.00/0.75/0.50/0.25/0.00
       for days 1/2/3/4/5+; from day 5 the target is 0.00 (spread >= 0).
    """
    if day < 1:
        raise ValueError("trading day must be >= 1 (entry day is day 1)")
    if spread_atr20 is None or spread_atr20 < 0:
        raise ValueError("spread_atr20 must be a non-negative number")

    stop_level = -STOP_ATR_MULT * spread_atr20
    if r_spread <= stop_level + _EPS:
        return ExitDecision(True, EXIT_STOP, decay_target_fraction(day), r_spread)

    if day >= MAX_HOLD_DAYS:
        return ExitDecision(True, EXIT_TIME_CAP, decay_target_fraction(day), r_spread)

    frac = decay_target_fraction(day)
    target = frac * abs(initial_gap_long)
    if r_spread >= target - _EPS:
        reason = EXIT_DECAY if frac == DECAY_TARGET_FLOOR else EXIT_PROFIT_TARGET
        return ExitDecision(True, reason, frac, r_spread)

    return ExitDecision(False, None, frac, r_spread)


def spread_return(price_long: float, entry_open_long: float,
                  price_short: float, entry_open_short: float) -> float:
    """r_spread = r_long - r_short measured from the entry open prices."""
    r_long = price_long / entry_open_long - 1.0
    r_short = price_short / entry_open_short - 1.0
    return r_long - r_short
