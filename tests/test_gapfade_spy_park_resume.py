"""GAPFADE SPY parking (resume items 0-3): targeted regression tests.

Covers: missing ledger symbol counts as BIL (not SPY); shrink labels only
for DROPPED names; the parking ETF is out of exits/stops; usable capital
excludes non-sleeve market value and buying_power is capped at cash;
flatten sells only sleeve-owned BIL; env-unset defaults are unchanged.
Offline only (no broker, no /root/trading-data).
"""

import json
import sys
from datetime import date
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
from experiments.gapfade_midcap_paper import bil  # noqa: E402
from experiments.gapfade_midcap_paper import rules  # noqa: E402
from experiments.gapfade_midcap_paper import runner  # noqa: E402
from experiments.gapfade_midcap_paper.state import StateStore  # noqa: E402

DAY = "2026-11-04"
ENV_KEYS = ("GAPFADE_PARK_SYMBOL", "GAPFADE_PARK_IDLE_IN_BIL",
            "GAPFADE_SIZE_FRACTION", "GAPFADE_SLEEVE_CAP_FRACTION",
            "GAPFADE_SHRINK_TO_FIT")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ENV_KEYS:
        monkeypatch.delenv(k, raising=False)


def _bil_rec(side, qty, symbol=None, submitted=True):
    rec = {"kind": bil.BIL_KIND, "side": side, "qty": qty,
           "submitted": submitted}
    if symbol is not None:
        rec["symbol"] = symbol
    return rec


# --- item 1: a missing ledger symbol is historical BIL --------------------

def test_missing_ledger_symbol_counts_as_bil_not_spy(monkeypatch):
    recs = [_bil_rec("buy", 10)]
    assert bil.bil_qty(recs, symbol="BIL") == 10
    monkeypatch.setenv("GAPFADE_PARK_SYMBOL", "SPY")
    # SPY parking must NOT claim the symbol-less (BIL-era) shares
    assert bil.bil_qty(recs, symbol="SPY") == 0
    assert bil.bil_qty(recs, symbol="BIL") == 10


def test_explicit_symbol_still_scoped(monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_SYMBOL", "SPY")
    recs = [_bil_rec("buy", 3, symbol="SPY"), _bil_rec("buy", 7, symbol="BIL")]
    assert bil.bil_qty(recs, symbol="SPY") == 3
    assert bil.bil_qty(recs, symbol="BIL") == 7


# --- item 2: shrink labels only for names actually DROPPED ----------------

def _cand(sym, pc, eo):
    return rules.Candidate(sym, pc, eo)


def test_shrink_labels_only_dropped_names():
    # equity 10_000 @ 3% = 300/name; 3 names => 900 > 30% cap (3000)?? no:
    # force the shrink with a small budget via total_open_notional.
    cands = [_cand(s, 100.0, 95.0) for s in "ABC"]
    dec = rules.rank_candidates(
        cands, held=set(), skipped={}, entry_day=date(2026, 11, 4),
        entries_today=0, open_positions=0, equity=10_000.0,
        buying_power=10_000.0, total_open_notional=2_550.0,
        total_cap_fraction=0.30, shrink_to_fit=True)
    bought = {p.symbol for p in dec.plans}
    assert bought, "shrink-to-fit should still buy something"
    for sym in bought:
        assert dec.skipped.get(sym) != "total_cap"


def test_shrink_off_skips_dont_shrink():
    cands = [_cand(s, 100.0, 95.0) for s in "ABC"]
    dec = rules.rank_candidates(
        cands, held=set(), skipped={}, entry_day=date(2026, 11, 4),
        entries_today=0, open_positions=0, equity=10_000.0,
        buying_power=10_000.0, total_open_notional=2_550.0,
        total_cap_fraction=0.30, shrink_to_fit=False)
    for p in dec.plans:
        assert p.qty == 3          # exact 3% size, never shrunk
    dropped = [s for s in "ABC" if s not in {p.symbol for p in dec.plans}]
    for sym in dropped:
        assert dec.skipped[sym] == "total_cap"


# --- item 3: the parking ETF is not an exit -------------------------------

def _store(tmp_path):
    st = StateStore(tmp_path / "st")
    st.load()
    return st


def _open(st, sym, entry=95.0):
    st.open_position(_pos_rec(sym, entry))


def _pos_rec(sym, entry=95.0):
    return {"symbol": sym, "entry_day": "2026-11-02",
            "entry_price": entry, "qty": 5, "stop_price": entry * 0.9,
            "client_order_id": f"gf_mid-{sym.lower()}-20261102-1",
            "stop_placed": True}


def test_parking_etf_excluded_from_morning_exits(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_SYMBOL", "SPY")
    st = _store(tmp_path)
    _open(st, "SPY")
    _open(st, "ABC")
    inp = runner.MorningInputs(
        day=DAY, trading_days=[DAY], universe=[], prior_close={},
        expected_open={"SPY": 150.0, "ABC": 120.0},  # both would profit
        all_expected_opens={}, earnings=rules.EarningsCalendar({}))
    plan = runner.plan_morning(st, inp)
    assert [o.symbol for o in plan["sells"]] == ["ABC"]


def test_parking_etf_excluded_from_after_close(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_SYMBOL", "SPY")
    st = _store(tmp_path)
    _open(st, "SPY")
    _open(st, "ABC")
    inp = runner.AfterCloseInputs(
        day="2026-11-03", trading_days=["2026-11-02", "2026-11-03", DAY],
        bars={"SPY": {"close": 80.0},   # below stop -> would flag
              "ABC": {"close": 80.0}})
    out = runner.plan_after_close(st, inp)
    assert [p["symbol"] for p in out["pending_exits"]] == ["ABC"]


# --- item 0: usable capital ----------------------------------------------

def _bil_fields(**kw):
    d = {"bil_shares_held": 0, "bil_price": None,
         "prior_parking_held": 0, "prior_parking_price": None}
    d.update(kw)
    return d


def _st_with_position(tmp_path):
    st = _store(tmp_path)
    _open(st, "ABC")                     # 5 x 95 = 475 exposure
    return st


def test_usable_equity_excludes_non_sleeve_mv(tmp_path):
    st = _st_with_position(tmp_path)
    # account reports equity 50_000 (main bot positions) but cash 20_000
    returns = {"cash": 20_000.0, "equity": 50_000.0, "buying_power": 90_000.0}
    out = runner._usable_capital_fields(
        st, returns, None, _bil_fields(bil_shares_held=10, bil_price=100.0))
    assert out["equity"] == pytest.approx(20_000.0 + 475.0 + 1_000.0)
    # buying_power is CASH only (never margin)
    assert out["buying_power"] == pytest.approx(20_000.0)


def test_usable_includes_prior_parking_mv(tmp_path):
    st = _st_with_position(tmp_path)
    returns = {"cash": 1_000.0, "equity": 9_999.0, "buying_power": 9_999.0}
    out = runner._usable_capital_fields(
        st, returns, None,
        _bil_fields(prior_parking_held=4, prior_parking_price=25.0))
    assert out["usable_parked_mv"] == pytest.approx(100.0)
    assert out["equity"] == pytest.approx(1_000.0 + 475.0 + 100.0)


def test_usable_fails_closed_on_unreadable_exposure(tmp_path):
    st = _store(tmp_path)
    st.open_position({"symbol": "ABC"})            # unreadable position
    out = runner._usable_capital_fields(
        st, {"cash": 5_000.0, "equity": 5_000.0}, None, _bil_fields())
    assert out["equity"] == 0.0 and out["buying_power"] == 0.0


# --- flatten sells only sleeve-owned BIL ---------------------------------

def test_flatten_prior_bil_is_sleeve_owned_only(monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_SYMBOL", "SPY")
    recs = [_bil_rec("buy", 20)]                   # symbol-less = BIL
    # sleeve ledger proves 20 BIL, broker shows 50 (30 belong to main bot)
    # the "prior" instrument is BIL when the current one is SPY
    assert bil.prior_parking_qty(recs, broker_held=50) == ("BIL", 20)


def test_flatten_no_sell_when_sleeve_owns_none(monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_SYMBOL", "SPY")
    # broker-only BIL (no sleeve ledger evidence) is never sold
    assert bil.prior_parking_qty([], broker_held=50) == (None, 0)


# --- env unset = today's defaults ----------------------------------------

def test_env_unset_matches_bil_defaults():
    assert bil.parking_symbol() == "BIL"
    assert rules.size_fraction() == pytest.approx(0.03)
    assert rules.sleeve_cap_fraction() == pytest.approx(0.30)
    assert rules.shrink_to_fit_enabled() is False
