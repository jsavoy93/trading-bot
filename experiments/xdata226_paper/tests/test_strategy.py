"""Unit tests for the XDATA-226 (tight_decay) frozen strategy logic."""

import pytest

from experiments.xdata226_paper import strategy as S
from experiments.xdata226_paper.strategy import ShortPeerCandidate as Peer


# ---------------------------------------------------------------------------
# AC1 - gap window: -0.04 excluded, -0.039999 included, -0.03 included,
#       -0.029999 excluded, 0.0 excluded.
# ---------------------------------------------------------------------------
def test_gap_window_boundaries_partition_exactly():
    assert S.in_long_gap_window(-0.04) is False          # -0.04 excluded
    assert S.in_long_gap_window(-0.039999) is True       # just inside
    assert S.in_long_gap_window(-0.03) is True           # -0.03 included
    assert S.in_long_gap_window(-0.029999) is False      # just outside
    assert S.in_long_gap_window(0.0) is False            # zero excluded
    assert S.in_long_gap_window(-0.05) is False
    assert S.in_long_gap_window(0.01) is False


def test_gap_window_disjoint_from_live_gap_fade():
    """The live gap-fade signal is gap <= -0.04; our window is strictly above."""
    live_gap_fade_threshold = -0.04
    for gap in (-0.04, -0.039999, -0.03, -0.029999, 0.0):
        live = gap <= live_gap_fade_threshold
        ours = S.in_long_gap_window(gap)
        assert not (live and ours), gap


def test_long_candidate_gap_window_via_open_and_prev_close():
    # gap = -3.5% -> open 96.50 on prev close 100.00
    assert S.is_long_candidate(
        is_sp400=True, open_price=96.5, prev_close=100.0,
        median_dollar_volume=5_000_000.0, has_recent_8k=False) is True
    # gap = -4.0% exactly: excluded
    assert S.is_long_candidate(
        is_sp400=True, open_price=96.0, prev_close=100.0,
        median_dollar_volume=5_000_000.0, has_recent_8k=False) is False
    # gap = -3.0% exactly: included
    assert S.is_long_candidate(
        is_sp400=True, open_price=97.0, prev_close=100.0,
        median_dollar_volume=5_000_000.0, has_recent_8k=False) is True
    # gap = -2.9999%: excluded
    assert S.is_long_candidate(
        is_sp400=True, open_price=97.0001, prev_close=100.0,
        median_dollar_volume=5_000_000.0, has_recent_8k=False) is False


# ---------------------------------------------------------------------------
# AC2 - entry filters: prev_close 5.00 in / 4.99 out; median dollar volume
#       5,000,000 in / 4,999,999 out; has_recent_8k=True blocks.
# ---------------------------------------------------------------------------
def _candidate(**over):
    kw = dict(is_sp400=True, open_price=96.5, prev_close=100.0,
              median_dollar_volume=5_000_000.0, has_recent_8k=False)
    kw.update(over)
    return S.is_long_candidate(**kw)


def test_prev_close_floor_boundary():
    # open chosen so the gap (-3.5%) is inside the window for both prices;
    # only the 5.00 price floor differs between the two calls.
    assert _candidate(prev_close=5.00, open_price=5.00 * 0.965) is True
    assert _candidate(prev_close=4.99, open_price=4.99 * 0.965) is False


def test_median_dollar_volume_boundary():
    assert _candidate(median_dollar_volume=5_000_000.0) is True
    assert _candidate(median_dollar_volume=4_999_999.0) is False


def test_recent_8k_blocks_entry():
    assert _candidate(has_recent_8k=True) is False
    assert _candidate(has_recent_8k=False) is True


def test_non_sp400_member_is_not_a_long_candidate():
    assert _candidate(is_sp400=False) is False


def test_prev_close_below_floor_uses_gap_of_valid_price():
    # 4.99 prev close, gap -3.5% would be in window but price floor blocks
    assert _candidate(prev_close=4.99, open_price=4.99 * 0.965) is False


# ---------------------------------------------------------------------------
# AC3 - short peer selection.
# ---------------------------------------------------------------------------
def _peer(symbol="AAA", sic4="3674", gap=0.005, prev_close=50.0,
          median_dollar_volume=10_000_000.0, has_recent_8k=False,
          shortable=True, easy_to_borrow=True):
    return Peer(symbol=symbol, sic4=sic4, gap=gap, prev_close=prev_close,
                median_dollar_volume=median_dollar_volume,
                has_recent_8k=has_recent_8k, shortable=shortable,
                easy_to_borrow=easy_to_borrow)


def test_different_sic4_never_matches():
    peers = [_peer(symbol="HA", sic4="3674"), _peer(symbol="HB", sic4="3675")]
    got = S.select_short_peer(peers, long_symbol="LONG", long_sic4="3674")
    assert got is not None and got.symbol == "HA"


def test_gap_negative_is_not_eligible():
    assert S.select_short_peer([_peer(gap=-0.001)], long_symbol="LONG",
                               long_sic4="3674") is None
    got = S.select_short_peer([_peer(symbol="OK", gap=0.0)], long_symbol="LONG",
                              long_sic4="3674")
    assert got is not None and got.symbol == "OK"


def test_band_preference_closest_to_half_percent_beats_closest_to_zero():
    # One peer at 0.0 (closest to 0.0) and one at 0.006 (in band, 0.001 away
    # from +0.005). The band preference must win.
    peers = [_peer(symbol="ZERO", gap=0.0), _peer(symbol="BAND", gap=0.006)]
    got = S.select_short_peer(peers, long_symbol="LONG", long_sic4="3674")
    assert got is not None and got.symbol == "BAND"


def test_fallback_to_closest_to_zero_when_no_band_peer():
    peers = [_peer(symbol="A", gap=0.02), _peer(symbol="B", gap=0.03),
             _peer(symbol="C", gap=0.012)]
    got = S.select_short_peer(peers, long_symbol="LONG", long_sic4="3674")
    assert got is not None and got.symbol == "C"   # 0.012 closest to 0


def test_shortable_and_easy_to_borrow_required():
    peers = [_peer(symbol="NS", shortable=False), _peer(symbol="NE", easy_to_borrow=False),
             _peer(symbol="GO", gap=0.005)]
    got = S.select_short_peer(peers, long_symbol="LONG", long_sic4="3674")
    assert got is not None and got.symbol == "GO"
    assert S.select_short_peer(peers[:2], long_symbol="LONG", long_sic4="3674") is None


def test_long_candidate_itself_is_excluded():
    peers = [_peer(symbol="LONG", gap=0.005), _peer(symbol="OTHER", gap=0.008)]
    got = S.select_short_peer(peers, long_symbol="LONG", long_sic4="3674")
    assert got is not None and got.symbol == "OTHER"


def test_tie_break_higher_volume_then_alphabetical():
    # equal distance from +0.005 -> higher median dollar volume wins
    peers = [_peer(symbol="LOW", gap=0.006, median_dollar_volume=8_000_000.0),
             _peer(symbol="HIGH", gap=0.004, median_dollar_volume=20_000_000.0)]
    got = S.select_short_peer(peers, long_symbol="LONG", long_sic4="3674")
    assert got is not None and got.symbol == "HIGH"
    # equal distance and equal volume -> alphabetical ticker wins
    peers = [_peer(symbol="ZZZ", gap=0.006, median_dollar_volume=10_000_000.0),
             _peer(symbol="AAA", gap=0.004, median_dollar_volume=10_000_000.0)]
    got = S.select_short_peer(peers, long_symbol="LONG", long_sic4="3674")
    assert got is not None and got.symbol == "AAA"


def test_empty_pool_returns_none():
    assert S.select_short_peer([], long_symbol="LONG", long_sic4="3674") is None


def test_peer_filters_price_volume_and_8k():
    assert S.select_short_peer(
        [_peer(symbol="P", prev_close=4.99)], long_symbol="LONG", long_sic4="3674") is None
    assert S.select_short_peer(
        [_peer(symbol="V", median_dollar_volume=4_999_999.0)],
        long_symbol="LONG", long_sic4="3674") is None
    assert S.select_short_peer(
        [_peer(symbol="K", has_recent_8k=True)], long_symbol="LONG", long_sic4="3674") is None
    got = S.select_short_peer(
        [_peer(symbol="OK", prev_close=5.0, median_dollar_volume=5_000_000.0)],
        long_symbol="LONG", long_sic4="3674")
    assert got is not None and got.symbol == "OK"


# ---------------------------------------------------------------------------
# spread_atr20 / history requirement
# ---------------------------------------------------------------------------
def test_spread_atr20_is_mean_absolute_return_of_trailing_20_days():
    returns = [0.01, -0.02] * 10                      # abs mean = 0.015
    assert S.spread_atr20(returns) == pytest.approx(0.015)
    # trailing 20 only: a leading outlier is dropped, a trailing one matters
    assert S.spread_atr20([0.5] + returns) == pytest.approx(0.015)
    assert S.spread_atr20(returns + [0.5]) == pytest.approx(
        (sum(abs(v) for v in returns[1:]) + abs(0.5)) / 20.0)


def test_fewer_than_20_days_rejects_entry():
    assert S.spread_atr20([0.01] * 19) is None
    assert S.spread_atr20([0.01] * 20) == pytest.approx(0.01)
    assert S.has_enough_history(19) is False
    assert S.has_enough_history(20) is True


# ---------------------------------------------------------------------------
# AC4 - exits.
# ---------------------------------------------------------------------------
def test_hard_stop_boundary_is_inclusive():
    atr = 0.02
    stop = -1.5 * atr                                 # -0.03
    d = S.exit_decision(day=2, r_spread=stop, spread_atr20=atr,
                        initial_gap_long=-0.035)
    assert d.should_exit is True and d.reason == S.EXIT_STOP
    d2 = S.exit_decision(day=2, r_spread=stop - 1e-9, spread_atr20=atr,
                         initial_gap_long=-0.035)
    assert d2.should_exit is True and d2.reason == S.EXIT_STOP
    d3 = S.exit_decision(day=2, r_spread=stop + 1e-6, spread_atr20=atr,
                         initial_gap_long=-0.035)
    assert d3.should_exit is False


def test_decay_table_days_1_to_5():
    assert S.decay_target_fraction(1) == 1.00
    assert S.decay_target_fraction(2) == 0.75
    assert S.decay_target_fraction(3) == 0.50
    assert S.decay_target_fraction(4) == 0.25
    assert S.decay_target_fraction(5) == 0.00
    assert S.decay_target_fraction(15) == 0.00


def test_decay_targets_trigger_exact_boundaries():
    gap = -0.035
    atr = 0.05                                     # stop at -0.075, well clear
    for day, frac in ((1, 1.00), (2, 0.75), (3, 0.50), (4, 0.25)):
        target = frac * abs(gap)
        hit = S.exit_decision(day=day, r_spread=target, spread_atr20=atr,
                              initial_gap_long=gap)
        assert hit.should_exit is True, day
        assert hit.reason == S.EXIT_PROFIT_TARGET, day
        miss = S.exit_decision(day=day, r_spread=target - 1e-5, spread_atr20=atr,
                               initial_gap_long=gap)
        assert miss.should_exit is False, day


def test_day_5_plus_exits_once_spread_nonnegative():
    day5_hit = S.exit_decision(day=5, r_spread=0.0, spread_atr20=0.05,
                               initial_gap_long=-0.035)
    assert day5_hit.should_exit is True and day5_hit.reason == S.EXIT_DECAY
    day7_hit = S.exit_decision(day=7, r_spread=0.0005, spread_atr20=0.05,
                               initial_gap_long=-0.035)
    assert day7_hit.should_exit is True and day7_hit.reason == S.EXIT_DECAY
    day5_miss = S.exit_decision(day=5, r_spread=-0.0001, spread_atr20=0.05,
                                initial_gap_long=-0.035)
    assert day5_miss.should_exit is False and day5_miss.reason is None


def test_day_15_forced_close():
    d = S.exit_decision(day=15, r_spread=-0.001, spread_atr20=0.05,
                        initial_gap_long=-0.035)
    assert d.should_exit is True and d.reason == S.EXIT_TIME_CAP
    # day 14 with the same spread is not yet forced out
    d14 = S.exit_decision(day=14, r_spread=-0.001, spread_atr20=0.05,
                          initial_gap_long=-0.035)
    assert d14.should_exit is False
    assert S.MAX_HOLD_DAYS == 15


def test_stop_takes_precedence_over_time_cap_on_day_15():
    d = S.exit_decision(day=15, r_spread=-0.10, spread_atr20=0.05,
                        initial_gap_long=-0.035)
    assert d.should_exit is True and d.reason == S.EXIT_STOP


def test_spread_return_helper_measures_from_entry_opens():
    # long +2%, short +1% -> spread +1%
    r = S.spread_return(102.0, 100.0, 101.0, 100.0)
    assert r == pytest.approx(0.01)


def test_frozen_constants_are_module_level_names():
    assert S.STOP_ATR_MULT == 1.5
    assert S.MAX_HOLD_DAYS == 15
    assert S.GAP_MIN_EXCLUSIVE == -0.04
    assert S.GAP_MAX_INCLUSIVE == -0.03
    assert S.MIN_PREV_CLOSE == 5.00
    assert S.MIN_MEDIAN_DOLLAR_VOLUME == 5_000_000.0
    assert S.SPREAD_ATR_DAYS == 20
    assert S.DECAY_TARGET_TABLE == {1: 1.00, 2: 0.75, 3: 0.50, 4: 0.25}
    assert S.DECAY_TARGET_FLOOR == 0.00
