"""GFCASH-BIL — the main bot treats sleeve-owned BIL as the GAPFADE sleeve's.

Once a BIL parking order fills, the broker shows BIL as a position with no
main-bot ledger row: without attribution it lands in the main bot's
long_term_book_mv (allocated budget, untouchable). Evidence that the
GAPFADE sleeve owns it is the runner's read-only state file written after
each fill reconcile (``bil_sleeve_state.json``, ``{"bil_qty": N}``) -- open
order labels are NOT evidence, because a filled MOO leaves no order behind.
Attribution is capped at min(file qty, broker qty); ledger-proven BIL stays
OWN; a missing/unreadable file leaves the main bot identical to main.
"""

import json
from datetime import date

import pytest

from src.core import allocation_policy as ap
from types import SimpleNamespace


def _position(symbol, qty, market_value):
    return SimpleNamespace(symbol=symbol, qty=qty, market_value=market_value)


# --- pure policy ----------------------------------------------------------

def test_sleeve_cash_qty_sanitizes():
    assert ap.sleeve_cash_qty({"BIL": 291}) == {"BIL": 291}
    assert ap.sleeve_cash_qty({"BIL": "12"}) == {"BIL": 12}
    # GAPFADE SPY parking: SPY is a sleeve-safe symbol now; a 0 is dropped
    assert ap.sleeve_cash_qty({"BIL": 0, "SPY": 10}) == {"SPY": 10}
    assert ap.sleeve_cash_qty({"SPY": "x"}) == {}
    assert ap.sleeve_cash_qty({"BIL": "x"}) == {}
    assert ap.sleeve_cash_qty(None) == {}


def test_sleeve_bil_position_not_in_long_term_book():
    positions = [
        _position("BIL", 291, 29_100.0),   # sleeve cash instrument
        _position("CMA", 17, 1_507.39),    # own (ledger-proven)
        _position("AVTR", 679, 10_711.23),  # unattributed
    ]
    out = ap.classify_positions(
        positions, own_net={"CMA": 17.0}, swing_symbols=set(),
        sleeve_qty={"BIL": 291})
    assert out["by_symbol"]["BIL"]["classification"] == ap.SLEEVE
    assert out["sleeve_mv"] == pytest.approx(29_100.0)
    assert out["unattributed_mv"] == pytest.approx(10_711.23)
    assert out["long_term_book_mv"] == pytest.approx(1_507.39 + 10_711.23)


def test_only_sleeve_safe_symbols_are_shielded():
    out = ap.classify_positions(
        [_position("AAPL", 10, 2_000.0)], own_net={}, swing_symbols=set(),
        sleeve_qty={"AAPL": 10, "BIL": 3})
    assert out["by_symbol"]["AAPL"]["classification"] == ap.UNATTRIBUTED
    assert out["long_term_book_mv"] == pytest.approx(2_000.0)


def test_ledger_proven_own_bil_stays_own():
    out = ap.classify_positions(
        [_position("BIL", 5, 500.0)], own_net={"BIL": 5.0},
        swing_symbols=set(), sleeve_qty={"BIL": 5})
    assert out["by_symbol"]["BIL"]["classification"] == ap.OWN
    assert out["long_term_book_mv"] == pytest.approx(500.0)


def test_attribution_capped_at_min_file_and_broker():
    # file says 291, broker shows 500: 209 shares the sleeve does not own
    # stay unattributed (budget-counted, never sold) -- exactly as today.
    out = ap.classify_positions(
        [_position("BIL", 500, 50_000.0)], own_net={}, swing_symbols=set(),
        sleeve_qty={"BIL": 291})
    assert out["by_symbol"]["BIL"]["classification"] == ap.SLEEVE
    assert out["by_symbol"]["BIL"]["sleeve_qty"] == pytest.approx(291)
    assert out["sleeve_mv"] == pytest.approx(291 * 100.0)
    assert out["unattributed_mv"] == pytest.approx(209 * 100.0)
    assert out["long_term_book_mv"] == pytest.approx(20_900.0)
    # broker shows fewer than the file: broker wins
    out2 = ap.classify_positions(
        [_position("BIL", 100, 10_000.0)], own_net={}, swing_symbols=set(),
        sleeve_qty={"BIL": 291})
    assert out2["sleeve_mv"] == pytest.approx(10_000.0)
    assert out2["unattributed_mv"] == 0.0


def test_spy_attributed_only_with_state_file_proof():
    # broker SPY with no state-file proof stays unattributed (never sold by
    # the main bot and counted in the budget), exactly like any other name.
    out = ap.classify_positions(
        [_position("SPY", 10, 6_000.0)], own_net={}, swing_symbols=set())
    assert out["by_symbol"]["SPY"]["classification"] == ap.UNATTRIBUTED
    assert out["sleeve_mv"] == 0.0
    # proven state-file SPY is SLEEVE, capped at min(file, broker)
    out2 = ap.classify_positions(
        [_position("SPY", 12, 7_200.0)], own_net={}, swing_symbols=set(),
        sleeve_qty={"SPY": 10})
    assert out2["by_symbol"]["SPY"]["classification"] == ap.SLEEVE
    assert out2["by_symbol"]["SPY"]["sleeve_qty"] == pytest.approx(10)
    assert out2["sleeve_mv"] == pytest.approx(6_000.0)
    assert out2["long_term_book_mv"] == pytest.approx(1_200.0)
    # BIL still works alongside
    out3 = ap.classify_positions(
        [_position("BIL", 5, 500.0)], own_net={}, swing_symbols=set(),
        sleeve_qty={"BIL": 5})
    assert out3["by_symbol"]["BIL"]["classification"] == ap.SLEEVE


def test_classification_without_sleeve_qty_is_unchanged():
    out = ap.classify_positions(
        [_position("BIL", 5, 500.0)], own_net={}, swing_symbols=set())
    assert out["by_symbol"]["BIL"]["classification"] == ap.UNATTRIBUTED
    assert out["sleeve_mv"] == 0.0
    assert out["long_term_book_mv"] == pytest.approx(500.0)


def test_read_sleeve_cash_state(tmp_path, monkeypatch):
    p = tmp_path / "bil_sleeve_state.json"
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE", str(p))
    assert ap.read_sleeve_cash_state() == {}            # missing file
    _write(p, 291)
    assert ap.read_sleeve_cash_state() == {"BIL": 291}
    p.write_text("{broken", encoding="utf-8")
    assert ap.read_sleeve_cash_state() == {}            # unreadable
    p.write_text(json.dumps({"bil_symbol": "BIL", "bil_qty": 0}),
                 encoding="utf-8")
    assert ap.read_sleeve_cash_state() == {}


# --- bot wiring -----------------------------------------------------------

def _bot_with(state_path=None):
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
        # a filled steady state: nothing open, and the bot must not read
        # orders at all for sleeve attribution
        get_orders=_boom,
    )
    return bot


def _boom(*a, **k):
    raise AssertionError("get_orders must not be called for sleeve attribution")


_MISSING = object()


def _fresh_day():
    return date.today().isoformat()


def _write(path, qty, day=None):
    """Runner hand-off payload; a fresh ``day`` unless a test overrides it
    or passes ``_MISSING`` to omit it."""
    data = {"bil_symbol": "BIL", "bil_qty": qty}
    if day is not _MISSING:
        data["day"] = day if day is not None else _fresh_day()
    path.write_text(json.dumps(data), encoding="utf-8")


def test_bot_filled_steady_state_attributes_bil(tmp_path, monkeypatch):
    p = tmp_path / "bil_sleeve_state.json"
    _write(p, 291)
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE", str(p))
    out = _bot_with().get_position_ownership(force_refresh=True)
    assert out["by_symbol"]["BIL"]["classification"] == ap.SLEEVE
    assert out["sleeve_mv"] == pytest.approx(29_100.0)
    assert out["long_term_book_mv"] == pytest.approx(10_711.23)


def test_bot_without_state_file_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE",
                       str(tmp_path / "absent.json"))
    out = _bot_with().get_position_ownership(force_refresh=True)
    assert out["by_symbol"]["BIL"]["classification"] == ap.UNATTRIBUTED
    assert out["long_term_book_mv"] == pytest.approx(29_100.0 + 10_711.23)


def test_bot_unreadable_state_file_fails_closed(tmp_path, monkeypatch):
    p = tmp_path / "bil_sleeve_state.json"
    p.write_text("garbage", encoding="utf-8")
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE", str(p))
    out = _bot_with().get_position_ownership(force_refresh=True)
    assert out["by_symbol"]["BIL"]["classification"] == ap.UNATTRIBUTED
    assert out["long_term_book_mv"] == pytest.approx(29_100.0 + 10_711.23)


def test_bot_other_holdings_unaffected(tmp_path, monkeypatch):
    p = tmp_path / "bil_sleeve_state.json"
    _write(p, 291)
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE", str(p))
    bot = _bot_with()
    bot.trading_client.get_all_positions = lambda: [
        _position("BIL", 291, 29_100.0),
        _position("AVTR", 679, 10_711.23),
        _position("CMA", 17, 1_507.39),
    ]
    bot._own_net_cache = ({"CMA": 17.0}, 1e18)
    bot._ledger_own_net_qty = lambda force_refresh=False: {"CMA": 17.0}
    bot.trading_client.get_orders = lambda: []   # swing attribution only
    out = bot.get_position_ownership(force_refresh=True)
    assert out["by_symbol"]["AVTR"]["classification"] == ap.UNATTRIBUTED
    assert out["by_symbol"]["CMA"]["classification"] == ap.OWN
    assert out["long_term_book_mv"] == pytest.approx(10_711.23 + 1_507.39)


# --- GFCASH-BIL staleness: readers expire the hand-off file ----------------
from datetime import datetime, timedelta, timezone  # noqa: E402


def _now(at="2026-11-10T15:00:00+00:00"):
    return datetime.fromisoformat(at)


def _write_day(path, qty, day, updated_at="2026-11-10T13:00:00+00:00"):
    data = {"bil_symbol": "BIL", "bil_qty": qty, "updated_at": updated_at}
    if day is not _MISSING:
        data["day"] = day
    path.write_text(json.dumps(data), encoding="utf-8")


def test_sleeve_cash_state_freshness_rules():
    now = _now()
    assert ap.sleeve_cash_state_is_fresh(
        {"day": now.date().isoformat()}, now=now)
    assert ap.sleeve_cash_state_is_fresh(
        {"day": (now.date() - timedelta(days=5)).isoformat()}, now=now)
    assert not ap.sleeve_cash_state_is_fresh(
        {"day": (now.date() - timedelta(days=6)).isoformat()}, now=now)
    assert not ap.sleeve_cash_state_is_fresh({"bil_qty": 1}, now=now)
    assert not ap.sleeve_cash_state_is_fresh({"day": "garbage"}, now=now)
    assert not ap.sleeve_cash_state_is_fresh(None, now=now)


def test_read_sleeve_cash_state_staleness(tmp_path, monkeypatch):
    p = tmp_path / "bil_sleeve_state.json"
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE", str(p))
    now = _now()
    _write_day(p, 291, now.date().isoformat())
    assert ap.read_sleeve_cash_state(now=now) == {"BIL": 291}      # fresh
    _write_day(p, 291, (now.date() - timedelta(days=5)).isoformat())
    assert ap.read_sleeve_cash_state(now=now) == {"BIL": 291}      # = 5d
    _write_day(p, 291, (now.date() - timedelta(days=6)).isoformat())
    assert ap.read_sleeve_cash_state(now=now) == {}                # > 5d
    _write_day(p, 291, _MISSING)
    assert ap.read_sleeve_cash_state(now=now) == {}                # no day
    _write_day(p, 291, "2026-13-40")
    assert ap.read_sleeve_cash_state(now=now) == {}                # malformed


def test_bot_sleeve_qty_drops_stale_or_missing_day(tmp_path, monkeypatch):
    from src.core.smart_bot import SmartTradingBot
    p = tmp_path / "bil_sleeve_state.json"
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE", str(p))
    bot = SmartTradingBot.__new__(SmartTradingBot)
    # fresh file => attribution works end to end through the bot
    _write_day(p, 291, datetime.now().date().isoformat())
    assert bot.get_sleeve_cash_qty() == {"BIL": 291}
    # stale / no day => no sleeve evidence, BIL stays unattributed
    for day in ((datetime.now().date() - timedelta(days=6)).isoformat(),
                _MISSING):
        _write_day(p, 291, day)
        assert bot.get_sleeve_cash_qty() == {}, day


# --- GFCASH-BIL-LOGFIX: quiet missing file, rate-limited corrupt warning --

@pytest.fixture
def _reset_sleeve_warn():
    from src.core.smart_bot import SmartTradingBot
    SmartTradingBot._sleeve_state_warning_emitted = False
    yield
    SmartTradingBot._sleeve_state_warning_emitted = False


def _sleeve_warnings(caplog):
    return [r for r in caplog.records
            if r.levelno >= 30 and "sleeve" in r.getMessage().lower()]


def test_bot_missing_state_file_logs_nothing(tmp_path, monkeypatch, caplog,
                                            _reset_sleeve_warn):
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE",
                       str(tmp_path / "absent.json"))
    bot = _bot_with()
    with caplog.at_level(0):
        for _ in range(3):
            assert bot.get_sleeve_cash_qty() == {}
    assert _sleeve_warnings(caplog) == []
    out = bot.get_position_ownership(force_refresh=True)
    assert out["by_symbol"]["BIL"]["classification"] == ap.UNATTRIBUTED
    assert out["long_term_book_mv"] == pytest.approx(29_100.0 + 10_711.23)


def test_bot_corrupt_state_file_warns_once(tmp_path, monkeypatch, caplog,
                                          _reset_sleeve_warn):
    p = tmp_path / "bil_sleeve_state.json"
    p.write_text("{broken", encoding="utf-8")
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE", str(p))
    bot = _bot_with()
    with caplog.at_level(0):
        results = [bot.get_sleeve_cash_qty() for _ in range(5)]
    assert results == [{}] * 5
    assert len(_sleeve_warnings(caplog)) == 1
    # fail-closed attribution unchanged vs main: BIL stays UNATTRIBUTED
    out = bot.get_position_ownership(force_refresh=True)
    assert out["by_symbol"]["BIL"]["classification"] == ap.UNATTRIBUTED
    assert out["long_term_book_mv"] == pytest.approx(29_100.0 + 10_711.23)


def test_read_sleeve_cash_state_with_status(tmp_path, monkeypatch):
    p = tmp_path / "bil_sleeve_state.json"
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE", str(p))
    assert ap.read_sleeve_cash_state_with_status() == ({},
                                                       ap.SLEEVE_STATE_MISSING)
    _write(p, 291)
    assert ap.read_sleeve_cash_state_with_status() == (
        {"BIL": 291}, ap.SLEEVE_STATE_OK)
    p.write_text("{broken", encoding="utf-8")
    assert ap.read_sleeve_cash_state_with_status() == (
        {}, ap.SLEEVE_STATE_CORRUPT)
