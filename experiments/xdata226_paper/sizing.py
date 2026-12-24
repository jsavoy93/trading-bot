"""XDATA-226 whole-share equal-dollar sizing (FROZEN SPEC item 6).

Each leg gets ``LEG_PCT * account equity`` of notional (LEG_PCT default
0.05, i.e. 5% per leg). Shares per leg = floor(notional / price), whole
shares on BOTH legs. If either leg rounds to 0 shares, there is no trade.
At most MAX_OPEN_PAIRS (default 6) pairs open at once.

Pure arithmetic: no network, no I/O, no third-party imports.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

LEG_PCT = 0.05          # notional per leg as a fraction of account equity
MAX_OPEN_PAIRS = 6      # maximum simultaneously open pairs


@dataclass(frozen=True)
class LegSizing:
    shares: int
    notional: float
    price: float


@dataclass(frozen=True)
class PairSizing:
    """Result of sizing one long/short pair.

    ``ok`` is False (and BOTH legs report 0 shares) when either leg would
    round to 0 shares or an input is unusable; the caller must not trade.
    """

    ok: bool
    long: LegSizing
    short: LegSizing
    notional_per_leg: float
    reason: Optional[str] = None


def shares_for_leg(notional: float, price: float) -> int:
    """floor(notional / price), whole shares; 0 when price is invalid."""
    if price is None or price <= 0:
        return 0
    if notional is None or notional <= 0:
        return 0
    return int(math.floor(notional / price))


def size_pair(
    *,
    equity: float,
    long_price: float,
    short_price: float,
    leg_pct: float = LEG_PCT,
) -> PairSizing:
    """Size both legs with equal dollar notional and whole shares.

    ``notional_per_leg = leg_pct * equity``. Shares = floor(notional/price).
    A leg that rounds to 0 shares rejects the trade (no trade).
    """
    if equity is None or equity <= 0:
        return _rejected(equity, leg_pct, "non_positive_equity")
    notional = leg_pct * equity
    long_shares = shares_for_leg(notional, long_price)
    short_shares = shares_for_leg(notional, short_price)
    long_leg = LegSizing(long_shares, notional, float(long_price or 0.0))
    short_leg = LegSizing(short_shares, notional, float(short_price or 0.0))
    if long_shares <= 0 or short_shares <= 0:
        reason = "long_zero_shares" if long_shares <= 0 else "short_zero_shares"
        if long_shares <= 0 and short_shares <= 0:
            reason = "both_zero_shares"
        # no trade: both legs report 0 shares regardless of which leg failed
        return PairSizing(
            False,
            LegSizing(0, notional, float(long_price or 0.0)),
            LegSizing(0, notional, float(short_price or 0.0)),
            notional,
            reason,
        )
    return PairSizing(True, long_leg, short_leg, notional, None)


def _rejected(equity, leg_pct, reason) -> PairSizing:
    zero = LegSizing(0, 0.0, 0.0)
    notional = 0.0
    try:
        if equity is not None and equity > 0:
            notional = leg_pct * equity
    except TypeError:
        notional = 0.0
    return PairSizing(False, zero, zero, notional, reason)


def can_open_new_pair(open_pair_count: int, max_open_pairs: int = MAX_OPEN_PAIRS) -> bool:
    """True when the pair cap still leaves room for another entry."""
    return open_pair_count < max_open_pairs
