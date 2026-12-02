"""GFCASH-BIL — the main bot treats sleeve-owned BIL as the GAPFADE sleeve's.

Once a BIL parking order fills, the broker shows BIL as a position with no
main-bot ledger row: without attribution it lands in the main bot's
long_term_book_mv (allocated budget, untouchable). Evidence that the
GAPFADE sleeve owns it is ITS OWN order labels (``gf_mid-bil-...``), the
same label-prefix mechanism swing attribution already uses. Such a
position is classified SLEEVE: never the main bot's book, never sold by it,
never counted against the long-term budget.
"""

import pytest

from src.core import allocation_policy as ap
from types import SimpleNamespace


def _order(client_order_id, symbol):
    return SimpleNamespace(client_order_id=client_order_id, symbol=symbol)


def _position(symbol, qty, market_value):
    return SimpleNamespace(symbol=symbol, qty=qty, market_value=market_value)


def test_sleeve_bil_order_labels_name_only_bil():
    orders = [
        _order("gf_mid-bil-buy-20261104-park-291", "BIL"),
        _order("gf_mid-bil-sell-20261105-funding-3", "BIL"),
        _order("gf_mid-AAA-20261104-1", "AAA"),
        _order("rsi2-BIL-20261104-1", "BIL"),          # not a BIL-owned path
        _order("gf_mid-bil-buy-20261104-park-1", "SPY"),  # equity: rejected
    ]
    assert ap.sleeve_cash_symbols(
        orders, ap.DEFAULT_SWING_ORDER_LABEL_PREFIXES) == {"BIL"}


def test_sleeve_bil_position_not_in_long_term_book():
    positions = [
        _position("BIL", 291, 29_100.0),   # sleeve cash instrument
        _position("CMA", 17, 1_507.39),    # own (ledger-proven)
        _position("AVTR", 679, 10_711.23),  # unattributed
    ]
    out = ap.classify_positions(
        positions, own_net={"CMA": 17.0}, swing_symbols=set(),
        sleeve_symbols={"BIL"})
    assert out["by_symbol"]["BIL"]["classification"] == ap.SLEEVE
    assert out["sleeve_mv"] == pytest.approx(29_100.0)
    assert out["unattributed_mv"] == pytest.approx(10_711.23)
    # the park cash never eats the main bot's 40% budget
    assert out["long_term_book_mv"] == pytest.approx(1_507.39 + 10_711.23)


def test_only_sleeve_safe_symbols_are_shielded():
    # a caller passing an equity symbol cannot leak it out of the budget
    out = ap.classify_positions(
        [_position("AAPL", 10, 2_000.0)], own_net={}, swing_symbols=set(),
        sleeve_symbols={"AAPL", "BIL"})
    assert out["by_symbol"]["AAPL"]["classification"] == ap.UNATTRIBUTED
    assert out["long_term_book_mv"] == pytest.approx(2_000.0)


def test_ledger_proven_own_bil_stays_own():
    # the main bot itself bought BIL once (own trades row FILLED): ownership
    # is proven, so it is not hidden by label evidence
    out = ap.classify_positions(
        [_position("BIL", 5, 500.0)], own_net={"BIL": 5.0},
        swing_symbols=set(), sleeve_symbols={"BIL"})
    assert out["by_symbol"]["BIL"]["classification"] == ap.OWN
    assert out["long_term_book_mv"] == pytest.approx(500.0)


def test_classification_without_sleeve_symbols_is_unchanged():
    # default-off behaviour: no sleeve_symbols => BIL behaves as before
    out = ap.classify_positions(
        [_position("BIL", 5, 500.0)], own_net={}, swing_symbols=set())
    assert out["by_symbol"]["BIL"]["classification"] == ap.UNATTRIBUTED
    assert out["sleeve_mv"] == 0.0
    assert out["long_term_book_mv"] == pytest.approx(500.0)


def _bot_with(orders):
    from src.core.smart_bot import SmartTradingBot
    bot = SmartTradingBot.__new__(SmartTradingBot)
    bot.swing_order_label_prefixes = '["sl_short-", "rsi2-", "gf_mid-"]'
    bot._swing_symbols_cache = (set(), 1e18)
    bot._own_net_cache = ({}, 1e18)
    bot.trading_client = SimpleNamespace(
        get_all_positions=lambda: [
            _position("BIL", 291, 29_100.0),
            _position("AVTR", 679, 10_711.23),
        ],
        get_orders=lambda: [
            _order("gf_mid-bil-buy-20261104-park-291", "BIL")],
    )
    return bot


def test_bot_ownership_excludes_bil_from_long_term_book():
    out = _bot_with([]).get_position_ownership(force_refresh=True)
    assert out["by_symbol"]["BIL"]["classification"] == ap.SLEEVE
    assert out["long_term_book_mv"] == pytest.approx(10_711.23)


def test_bot_ownership_without_bil_labels_is_unchanged():
    bot = _bot_with([])
    bot.trading_client.get_orders = lambda: []
    out = bot.get_position_ownership(force_refresh=True)
    assert out["by_symbol"]["BIL"]["classification"] == ap.UNATTRIBUTED
    assert out["long_term_book_mv"] == pytest.approx(29_100.0 + 10_711.23)


def test_bot_ownership_order_read_failure_fails_closed():
    bot = _bot_with([])

    def _boom():
        raise RuntimeError("orders unavailable")
    bot.trading_client.get_orders = _boom
    out = bot.get_position_ownership(force_refresh=True)
    assert out["by_symbol"]["BIL"]["classification"] == ap.UNATTRIBUTED
