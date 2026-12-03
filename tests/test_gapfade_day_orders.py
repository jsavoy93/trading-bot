"""GAPFADE-DAY-ORDERS — DAY time-in-force, DAY fills, fill-vs-open slippage.

Paper defaults to DAY (GAPFADE_ORDER_TIF; see alpaca.resolve_order_tif):
opg is allowed but paper's engine does not simulate the auction, so a DAY
order queued before 09:28 ET filling at ~09:31 ET is a normal fill, never a
miss. These tests are offline / tmp_path only.
"""

import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
from experiments.gapfade_midcap_paper import alpaca  # noqa: E402
from experiments.gapfade_midcap_paper import bil  # noqa: E402
from experiments.gapfade_midcap_paper import broker as broker_mod  # noqa: E402
from experiments.gapfade_midcap_paper import rules  # noqa: E402
from experiments.gapfade_midcap_paper import runner  # noqa: E402
from experiments.gapfade_midcap_paper.state import StateStore  # noqa: E402

DAY = "2026-11-04"
DAYS = [DAY, "2026-11-05", "2026-11-06", "2026-11-09"]
EARLY = datetime(2026, 11, 4, 14, 20, tzinfo=timezone.utc)   # 09:20 EST
AFTER_OPEN = datetime(2026, 11, 4, 14, 40, tzinfo=timezone.utc)  # 09:40 ET
FILL_0931_ET = "2026-11-04T14:31:05Z"          # 09:31:05 ET (EST)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("GAPFADE_PARK_IDLE_IN_BIL", raising=False)
    monkeypatch.delenv("GAPFADE_BIL_CASH_BUFFER_PCT", raising=False)
    monkeypatch.setenv("TRADING_BOT_PAPER_ONLY", "1")
    bil.reset_buffer_pct_cache()
    yield
    bil.reset_buffer_pct_cache()


class Broker:
    """Records submitted bodies; order_by_client_id serves canned orders."""

    def __init__(self, orders=None):
        self.calls = []
        self.orders = dict(orders or {})

    def submit_opg_buy(self, symbol, qty, coid):
        self.calls.append(("buy", symbol, qty, coid))
        return {"id": f"o{len(self.calls)}", "status": "accepted",
                "client_order_id": coid, "filled_qty": "0",
                "submitted_at": "2026-11-04T14:20:00Z"}

    def submit_opg_sell(self, symbol, qty, coid):
        self.calls.append(("sell", symbol, qty, coid))
        return {"id": f"o{len(self.calls)}", "status": "accepted",
                "client_order_id": coid, "filled_qty": "0"}

    def order_by_client_id(self, coid):
        return self.orders.get(coid)


class Data:
    def __init__(self, opens=None, bars=None):
        self.delays = {}
        self.atr = {"AAA": 1.0, "BBB": 1.0}
        self.opens = opens or {}
        self.bars = bars or {}

    def atr14(self, symbol, day):
        return self.atr.get(symbol)

    def official_bar(self, symbol, day):
        if symbol in self.bars:
            bar = self.bars[symbol]
            if bar.get("date", day) != day:
                return None
            return bar
        if symbol in self.opens:
            return {"date": day, "open": self.opens[symbol],
                    "close": self.opens[symbol]}
        raise KeyError(symbol)


def inp(**kw):
    opens = kw.pop("opens", {"AAA": 95.0, "BBB": 96.0})
    prior = {s: 100.0 for s in opens}
    base = dict(
        day=DAY, trading_days=list(DAYS), universe=list(opens),
        prior_close=prior, expected_open=dict(opens),
        all_expected_opens=dict(opens),
        earnings=rules.EarningsCalendar({s: [] for s in opens}),
        eligible_clean=set(opens),
        vols={s: 0.01 * (i + 1) for i, s in enumerate(sorted(opens))},
        equity=100_000.0, buying_power=100_000.0)
    base.update(kw)
    sig = runner.MorningInputs(**base)
    real = runner.RealMorningInputs(
        day=sig.day, trading_days=sig.trading_days, universe=sig.universe,
        prior_close=sig.prior_close, expected_open=sig.expected_open,
        expected_open_all=sig.all_expected_opens, earnings=sig.earnings,
        eligible_clean=sig.eligible_clean, vols=sig.vols, atr14={},
        equity=sig.equity, buying_power=sig.buying_power,
        sleeve_cash=sig.sleeve_cash, bil_shares_held=sig.bil_shares_held,
        bil_price=sig.bil_price, bil_reason=sig.bil_reason)
    real.as_signal_inputs = sig
    return real


def _st(tmp_path, name="s"):
    st = StateStore(tmp_path / name)
    st.load()
    return st


def _events(state):
    p = Path(state.dir) / "events.log"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines() if x]


def _slippage(state):
    return [e for e in _events(state) if e.get("event") == "FILL_SLIPPAGE"]


def _park_plan(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    r = inp(opens={"AAA": 100.0, "BBB": 100.0}, sleeve_cash=30_000.0,
            bil_price=100.0)
    st = _st(tmp_path)
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3))
    return st, r, plan


# --- 1. TIF in the order body: entries / exits / parking -----------------
def test_configured_tif_in_body_for_entries_exits_and_parking(
        tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    monkeypatch.delenv("GAPFADE_ORDER_TIF", raising=False)
    r = inp(opens={"AAA": 100.0, "BBB": 100.0}, sleeve_cash=30_000.0,
            bil_price=100.0)
    st = _st(tmp_path)
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3))
    # force one entry buy, one exit sell and the BIL parking order
    plan["buys"] = [runner.PlannedOrder(
        "buy", "AAA", 5, "entry", "gf_mid-AAA-buy-20261104-1", 100.0)]
    plan["sells"] = [runner.PlannedOrder(
        "sell", "BBB", 4, "exit", "gf_mid-BBB-sell-20261104-1", 100.0)]
    assert plan["bil_orders"], "parking order expected"
    cl = _RecordingClient()
    pb = broker_mod.PaperBroker(cl)
    runner.execute_morning(st, plan, pb, Data(), r, now=EARLY)
    tifs = {b["client_order_id"]: b["time_in_force"] for b in cl.submitted}
    assert tifs["gf_mid-AAA-buy-20261104-1"] == "day"
    assert tifs["gf_mid-BBB-sell-20261104-1"] == "day"
    assert tifs[plan["bil_orders"][0].client_order_id] == "day"
    assert server_tifs(cl.submitted) == {"market", "day"}


class _RecordingClient:
    def __init__(self):
        self.submitted = []

    def submit_order(self, body):
        self.submitted.append(dict(body))
        return {"id": f"o{len(self.submitted)}", "status": "accepted",
                "client_order_id": body["client_order_id"],
                "filled_qty": "0"}

    def order_by_client_id(self, coid):
        return None


def server_tifs(bodies):
    return {b["type"] for b in bodies} | {b["time_in_force"] for b in bodies}


def test_configured_opg_tif_in_body_when_set(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    monkeypatch.setenv("GAPFADE_ORDER_TIF", "OPG")
    r = inp(opens={"AAA": 100.0, "BBB": 100.0}, sleeve_cash=30_000.0,
            bil_price=100.0)
    st = _st(tmp_path)
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3))
    plan["buys"] = [runner.PlannedOrder(
        "buy", "AAA", 5, "entry", "gf_mid-AAA-buy-20261104-1", 100.0)]
    cl = _RecordingClient()
    pb = broker_mod.PaperBroker(cl)
    runner.execute_morning(st, plan, pb, Data(), r, now=EARLY)
    assert {b["time_in_force"] for b in cl.submitted} == {"opg"}


# --- 2. a DAY order filling at 09:31 ET is a FILL, not a miss ------------
def _real_entry(tmp_path):
    st = _st(tmp_path)
    coid = "gf_mid-AAA-buy-20261104-1"
    st.add_intent({"kind": "real", "side": "buy", "symbol": "AAA", "qty": 5,
                   "reason": "entry", "client_order_id": coid, "day": DAY,
                   "submitted": True})
    return st, coid


def test_day_fill_after_open_is_a_fill_not_a_miss(tmp_path):
    st, coid = _real_entry(tmp_path)
    br = Broker({coid: {"id": "o1", "status": "filled", "filled_qty": "5",
                        "filled_avg_price": "95.02",
                        "filled_at": FILL_0931_ET}})
    plan = {"day": DAY, "pending_exits": []}
    data = Data(opens={"AAA": 95.0})
    ac = runner.RealAfterCloseInputs(day=DAY, trading_days=list(DAYS),
                                     bars={"AAA": {"open": 95.0,
                                                   "close": 95.2}})
    out = runner.execute_after_close(st, plan, br, data, ac)
    rec = st.intent(coid)
    assert rec["fill_qty"] == 5 and not rec["missed"]
    assert rec["fill_time"] == FILL_0931_ET
    assert out["filled_entries"] == 1 and out["missed_entries"] == 0
    assert "AAA" in st.positions()


# --- 3. an expired / unfilled DAY order is missed (never chased) ---------
def test_expired_day_order_is_missed_and_not_chased(tmp_path):
    st, coid = _real_entry(tmp_path)
    br = Broker({coid: {"id": "o1", "status": "expired", "filled_qty": "0"}})
    plan = {"day": DAY, "pending_exits": []}
    data = Data(opens={"AAA": 95.0})
    ac = runner.RealAfterCloseInputs(day=DAY, trading_days=list(DAYS),
                                     bars={"AAA": {"open": 95.0,
                                                   "close": 95.2}})
    out = runner.execute_after_close(st, plan, br, data, ac)
    rec = st.intent(coid)
    assert rec["missed"] is True and int(rec["fill_qty"] or 0) == 0
    assert out["missed_entries"] == 1
    assert "AAA" not in st.positions()
    # no new order is ever placed for a miss
    assert br.calls == []


# --- 4. FILL_SLIPPAGE: with official open, and when the open is missing --
def test_fill_slippage_logged_when_official_open_present(tmp_path):
    st, coid = _real_entry(tmp_path)
    br = Broker({coid: {"id": "o1", "status": "filled", "filled_qty": "5",
                        "filled_avg_price": "95.10",
                        "filled_at": FILL_0931_ET}})
    plan = {"day": DAY, "pending_exits": []}
    data = Data(opens={"AAA": 95.0})
    ac = runner.RealAfterCloseInputs(day=DAY, trading_days=list(DAYS),
                                     bars={"AAA": {"open": 95.0,
                                                   "close": 95.2}})
    runner.execute_after_close(st, plan, br, data, ac)
    slips = _slippage(st)
    assert len(slips) == 1
    s = slips[0]
    assert s["symbol"] == "AAA" and s["kind"] == "real"
    assert s["fill_price"] == 95.10 and s["official_open"] == 95.0
    assert abs(s["slippage"] - 0.10) < 1e-9


def test_fill_recorded_when_official_open_missing(tmp_path):
    st, coid = _real_entry(tmp_path)
    br = Broker({coid: {"id": "o1", "status": "filled", "filled_qty": "5",
                        "filled_avg_price": "95.10",
                        "filled_at": FILL_0931_ET}})
    plan = {"day": DAY, "pending_exits": []}

    class NoBar(Data):
        def official_bar(self, symbol, day):
            raise KeyError("no bar yet")

    data = NoBar()
    ac = runner.RealAfterCloseInputs(day=DAY, trading_days=list(DAYS),
                                     bars={"AAA": {"open": 95.0,
                                                   "close": 95.2}})
    runner.execute_after_close(st, plan, br, data, ac)
    rec = st.intent(coid)
    assert rec["fill_price"] == 95.10 and rec["fill_qty"] == 5
    slips = _slippage(st)
    assert len(slips) == 1
    assert slips[0]["official_open"] is None
    assert slips[0]["slippage"] is None
    assert slips[0]["note"] == "no_official_open_yet"


# --- 5. BIL parking fill also logs slippage via the flush path -----------
def test_bil_parking_fill_logs_slippage_on_flush(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    monkeypatch.delenv("GAPFADE_ORDER_TIF", raising=False)
    st = _st(tmp_path)
    coid = bil.bil_client_order_id("buy", DAY, "park")
    st.add_intent({"kind": "bil", "side": "buy", "symbol": "BIL", "qty": 291,
                   "reason": "park", "client_order_id": coid, "day": DAY,
                   "submitted": True, "fill_price": 91.52, "fill_qty": 291,
                   "fill_time": FILL_0931_ET})
    data = Data(opens={"BIL": 91.50})
    plan = {"day": DAY}
    n = runner._flush_bil_events(st, plan, "morning",
                                 AFTER_OPEN.isoformat(), data=data)
    assert n == 0                       # no pending BIL_ORDER events
    slips = _slippage(st)
    assert len(slips) == 1
    assert slips[0]["kind"] == "bil" and slips[0]["official_open"] == 91.50
    assert slips[0]["tif"] == "day"


def test_flush_bil_events_without_data_still_logs_bil_orders(
        tmp_path, monkeypatch):
    st, r, plan = _park_plan(tmp_path, monkeypatch)
    br = Broker()
    runner.execute_morning(st, plan, br, Data(), r, now=EARLY)
    n = runner._flush_bil_events(st, plan, "morning", EARLY.isoformat())
    evs = [e for e in _events(st) if e.get("event") == "BIL_ORDER"]
    assert n >= 0 and evs
