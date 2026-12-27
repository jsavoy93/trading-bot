"""Unit tests for XDATA-226 whole-share equal-dollar sizing."""

import pytest

from experiments.xdata226_paper import sizing as Z


def test_defaults_are_five_percent_and_six_pairs():
    assert Z.LEG_PCT == 0.05
    assert Z.MAX_OPEN_PAIRS == 6


def test_integer_shares_both_legs_equal_dollar_within_one_share():
    eq = 100_000.0                       # notional/leg = 5,000
    s = Z.size_pair(equity=eq, long_price=45.30, short_price=38.10)
    assert s.ok is True
    assert s.long.shares == 110          # floor(5000/45.30) = 110
    assert s.short.shares == 131         # floor(5000/38.10) = 131
    assert isinstance(s.long.shares, int) and isinstance(s.short.shares, int)
    # equal-dollar within one share: notional gap < one share of the pricier leg
    long_notional = s.long.shares * 45.30
    short_notional = s.short.shares * 38.10
    assert abs(long_notional - short_notional) < 45.30


def test_notional_is_leg_pct_times_equity():
    s = Z.size_pair(equity=200_000.0, long_price=50.0, short_price=25.0)
    assert s.notional_per_leg == pytest.approx(10_000.0)
    assert s.long.shares == 200 and s.short.shares == 400


def test_floor_rounding_never_rounds_up():
    # 5000 / 49.99 = 100.02 -> 100 shares, not 101
    s = Z.size_pair(equity=100_000.0, long_price=49.99, short_price=49.99)
    assert s.long.shares == 100 and s.short.shares == 100
    assert Z.shares_for_leg(5000.0, 49.99) == 100
    assert Z.shares_for_leg(5000.0, 50.0) == 100


def test_zero_share_leg_means_no_trade():
    # price above the per-leg notional -> 0 shares -> no trade
    s = Z.size_pair(equity=100_000.0, long_price=6000.0, short_price=50.0)
    assert s.ok is False
    assert s.long.shares == 0 and s.short.shares == 0
    assert s.reason == "long_zero_shares"
    s2 = Z.size_pair(equity=100_000.0, long_price=50.0, short_price=6000.0)
    assert s2.ok is False and s2.reason == "short_zero_shares"
    s3 = Z.size_pair(equity=100_000.0, long_price=6000.0, short_price=6000.0)
    assert s3.ok is False and s3.reason == "both_zero_shares"


def test_non_positive_equity_rejects():
    s = Z.size_pair(equity=0.0, long_price=50.0, short_price=50.0)
    assert s.ok is False and s.reason == "non_positive_equity"
    s2 = Z.size_pair(equity=-5.0, long_price=50.0, short_price=50.0)
    assert s2.ok is False


def test_invalid_price_rejects_leg():
    assert Z.shares_for_leg(5000.0, 0.0) == 0
    assert Z.shares_for_leg(5000.0, -1.0) == 0
    assert Z.shares_for_leg(5000.0, None) == 0
    assert Z.shares_for_leg(0.0, 50.0) == 0


def test_pair_cap_helper_uses_max_open_pairs_default():
    assert Z.can_open_new_pair(0) is True
    assert Z.can_open_new_pair(5) is True
    assert Z.can_open_new_pair(6) is False
    assert Z.can_open_new_pair(7) is False
    assert Z.can_open_new_pair(2, max_open_pairs=2) is False


def test_explicit_leg_pct_override():
    s = Z.size_pair(equity=10_000.0, long_price=100.0, short_price=40.0, leg_pct=0.10)
    assert s.notional_per_leg == pytest.approx(1000.0)
    assert s.long.shares == 10 and s.short.shares == 25
