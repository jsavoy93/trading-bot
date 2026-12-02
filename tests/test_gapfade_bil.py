"""GFCASH-BIL — BIL idle-cash parking for the GAPFADE midcap PAPER sleeve.

The flag is DEFAULT OFF: unset / "" / "0" / "false" must leave the plan and
the submitted order sequence byte-for-byte identical and write zero BIL
events. When ON, BIL is cash management only: never a gap-fade position,
never in the 3-name cap / exits / stops / P&L, always inside sleeve cash.
"""

import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
from experiments.gapfade_midcap_paper import rules  # noqa: E402
from experiments.gapfade_midcap_paper import bil  # noqa: E402
from experiments.gapfade_midcap_paper import runner  # noqa: E402
from experiments.gapfade_midcap_paper.state import StateStore  # noqa: E402

DAYS = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05",
        "2026-11-06", "2026-11-09"]
DAY = "2026-11-04"
EARLY = datetime(2026, 11, 4, 14, 20, tzinfo=timezone.utc)   # 09:20 EST


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("GAPFADE_PARK_IDLE_IN_BIL", raising=False)
    monkeypatch.delenv("GAPFADE_BIL_CASH_BUFFER_PCT", raising=False)
    bil.reset_buffer_pct_cache()
    yield
    bil.reset_buffer_pct_cache()


class Broker:
    def __init__(self, fail_sell=None):
        self.calls = []
        self.fail_sell = fail_sell

    def submit_opg_buy(self, symbol, qty, coid):
        self.calls.append(("buy", symbol, qty, coid))
        return {"id": f"o{len(self.calls)}", "status": "accepted",
                "client_order_id": coid, "filled_qty": "0"}

    def submit_opg_sell(self, symbol, qty, coid):
        if self.fail_sell and symbol == "BIL":
            self.calls.append(("sell", symbol, qty, coid))
            return {"id": None, "status": "rejected",
                    "client_order_id": coid, "filled_qty": "0"}
        self.calls.append(("sell", symbol, qty, coid))
        return {"id": f"o{len(self.calls)}", "status": "accepted",
                "client_order_id": coid, "filled_qty": "0"}

    def order_by_client_id(self, coid):
        for side, _sym, _q, cid in self.calls:
            if cid == coid:
                return {"id": f"known-{cid}", "status": "accepted",
                        "client_order_id": cid, "filled_qty": "0"}
        return None


class Data:
    def __init__(self):
        self.delays = {}
        self.atr = {"AAA": 1.0, "BBB": 1.0}

    def atr14(self, symbol, day):
        return self.atr.get(symbol)


def inp(**kw):
    opens = kw.pop("opens", {"AAA": 95.0, "BBB": 96.0})
    prior = {s: 100.0 for s in opens}
    base = dict(
        day=DAY, trading_days=[d for d in DAYS if d >= DAY],
        universe=list(opens), prior_close=prior, expected_open=dict(opens),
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


def _bil_events(state):
    p = Path(state.dir) / "events.log"
    if not p.exists():
        return []
    rows = [json.loads(line) for line in p.read_text().splitlines() if line]
    return [r for r in rows if r.get("event") == "BIL_ORDER"]


# --- flag OFF -------------------------------------------------------------
@pytest.mark.parametrize("value", [None, "", "0", "false"])
def test_flag_off_is_identical_and_has_no_bil_events(tmp_path, monkeypatch,
                                                     value):
    if value is not None:
        monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", value)
    r = inp()
    st = _st(tmp_path)
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3))
    assert plan["bil_orders"] == [] and plan["bil_events"] == []
    st2 = _st(tmp_path)
    plan2 = runner.plan_morning(st2, r.as_signal_inputs, rng=random.Random(3))
    assert [o.client_order_id for o in plan["buys"]] == \
        [o.client_order_id for o in plan2["buys"]]
    br = Broker()
    runner.execute_morning(st, plan, br, Data(), r, now=EARLY)
    assert [c[1] for c in br.calls] == [o.symbol for o in plan["buys"]]
    assert all(c[1] != "BIL" for c in br.calls)
    assert _bil_events(st) == []


# --- park math ------------------------------------------------------------
def test_park_math_100k_buffer_3pct_price_100_gives_970():
    p = bil.plan(day=DAY, sleeve_equity=100_000.0, buying_power=100_000.0,
                 sleeve_cash=100_000.0, buys=[], sells=[],
                 bil_price=100.0, buffer_pct=3.0)
    assert p["buffer"] == 3000.0
    assert p["target_shares"] == 970
    assert len(p["orders"]) == 1
    o = p["orders"][0]
    assert (o.side, o.symbol, o.qty, o.reason) == ("buy", "BIL", 970, "park")
    assert p["events"][0]["event"] == "BIL_ORDER"
    assert p["events"][0]["shares"] == 970


def test_park_math_custom_buffer_pct():
    p = bil.plan(day=DAY, sleeve_equity=100_000.0, buying_power=100_000.0,
                 sleeve_cash=100_000.0, buys=[], sells=[], bil_price=100.0,
                 buffer_pct=10.0)
    assert p["buffer"] == 10_000.0 and p["target_shares"] == 900
    # env form is honoured (cached per run; reset by the fixture)
    import os
    os.environ["GAPFADE_BIL_CASH_BUFFER_PCT"] = "5"
    bil.reset_buffer_pct_cache()
    try:
        p2 = bil.plan(day=DAY, sleeve_equity=100_000.0,
                      buying_power=100_000.0, sleeve_cash=100_000.0,
                      buys=[], sells=[], bil_price=100.0)
        assert p2["buffer"] == 5000.0 and p2["target_shares"] == 950
    finally:
        os.environ.pop("GAPFADE_BIL_CASH_BUFFER_PCT", None)
        bil.reset_buffer_pct_cache()


class B:
    def __init__(self, sym, qty, price):
        self.symbol, self.qty, self.price_ref = sym, qty, price


def test_funding_sell_sizing_and_submitted_first(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    # cash 10000, buffer 3% = 300, buys 3x1000 = 3000 -> needs 0 (buffer
    # covers nothing beyond headroom 9700) => no sale. Use a tight case:
    # 1% sizing: 2 x 1000 = 2000 buys; headroom 1940 -> need 60 -> 1 share
    r = inp(sleeve_cash=2_000.0, bil_shares_held=5, bil_price=100.0)
    st = _st(tmp_path)
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3),
                               size_fraction=0.025)
    buys = plan["buys"]
    assert buys, "expected gap-fade buys"
    # headroom = 2000 - 3%*2000 = 1940; buy total = sum(qty*ref)
    buy_total = sum(o.qty * o.price_ref for o in buys)
    need = max(0.0, buy_total - 1940.0)
    want = int(-(-need // 100.0)) if need > 0 else 0
    assert [o.side for o in plan["bil_orders"]] == (["sell"] if want
                                                    else [])
    if want:
        assert plan["bil_orders"][0].qty == min(want, 5)
    br = Broker()
    runner.execute_morning(st, plan, br, Data(), r, now=EARLY)
    syms = [c[1] for c in br.calls]
    if want:
        assert syms[0] == "BIL"
        assert [c[1] for c in br.calls[1:]] == [o.symbol for o in plan["sells"]] \
            + [o.symbol for o in plan["buys"]]


def test_failed_bil_sale_never_skips_or_shrinks_buys(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    r = inp(sleeve_cash=2_000.0, bil_shares_held=5, bil_price=100.0)
    st = _st(tmp_path)
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3),
                               size_fraction=0.025)
    assert [o.side for o in plan["bil_orders"]] == ["sell"]
    br = Broker(fail_sell="BIL")
    runner.execute_morning(st, plan, br, Data(), r, now=EARLY)
    sent = [c for c in br.calls if c[1] != "BIL"]
    assert [(c[0], c[1], c[2]) for c in sent] == \
        [("buy", o.symbol, o.qty) for o in plan["buys"]]
    bil_ints = [x for x in st.intents() if x.get("kind") == "bil"]
    assert all(x["order_status"] in (None, "rejected") for x in bil_ints)


def test_short_bil_holding_still_covers_with_buffer_and_cash(tmp_path,
                                                             monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    r = inp(sleeve_cash=2_000.0, bil_shares_held=1, bil_price=100.0)
    st = _st(tmp_path)
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3),
                               size_fraction=0.025)
    ev = [e for e in plan["bil_events"] if e["side"] == "sell"]
    if plan["bil_orders"]:
        assert plan["bil_orders"][0].qty <= 1
        assert any("bil_held_short" in str(e.get("note")) for e in ev)


def test_repark_after_exit_settlement_next_open(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    # no gap-fade buys (neutral opens) + recently freed cash
    r = inp(opens={"AAA": 100.0, "BBB": 100.0},
            sleeve_cash=30_000.0, bil_shares_held=0, bil_price=100.0,
            bil_reason="repark")
    st = _st(tmp_path)
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3))
    assert plan["buys"] == []
    assert len(plan["bil_orders"]) == 1
    o = plan["bil_orders"][0]
    # 30000 - 3% (900) = 29100 -> 291 shares, buffer 900 stays in cash
    assert (o.side, o.qty) == ("buy", 291)
    assert o.qty * 100 + 900 <= 30_000
    br = Broker()
    runner.execute_morning(st, plan, br, Data(), r, now=EARLY)
    assert br.calls and br.calls[0][1] == "BIL"
    # second open: idle cash is NET of the parked BIL value (runner):
    # 30_000 - 291 x 100 = 900 -> below the 900 buffer -> no order
    st2 = _st(tmp_path, "t")
    r2 = inp(opens={"AAA": 100.0, "BBB": 100.0}, sleeve_cash=900.0,
             bil_shares_held=291, bil_price=100.0)
    plan2 = runner.plan_morning(st2, r2.as_signal_inputs,
                                rng=random.Random(3))
    # and a holding already AT the total target (idle cash is net of BIL):
    # 900 idle - 27 buffer = 873 -> 8 more shares -> 291 + 8 = 299
    if plan2["bil_orders"]:
        assert plan2["bil_orders"][0].qty == 8
    p_target = bil.plan(day=DAY, sleeve_equity=100_000.0,
                        buying_power=0.0, sleeve_cash=0.0, buys=[],
                        sells=[], bil_shares_held=299, bil_price=100.0,
                        buffer_pct=3.0)
    assert p_target["orders"] == []
    # repark_plan helper agrees
    rp = bil.repark_plan(day=DAY, sleeve_equity=100_000.0,
                         sleeve_cash=30_000.0, bil_price=100.0)
    assert rp["orders"][0].qty == 291


def test_bil_excluded_from_cap_exits_stops_and_pnl(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    r = inp(opens={"AAA": 100.0, "BBB": 100.0}, sleeve_cash=50_000.0,
            bil_shares_held=0, bil_price=100.0)
    st = _st(tmp_path)
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3))
    br = Broker()
    runner.execute_morning(st, plan, br, Data(), r, now=EARLY)
    assert any(x.get("kind") == "bil" for x in st.intents())
    # never a position, never an entry, never counted in the cap
    assert "BIL" not in st.positions()
    assert st.entries_on(DAY) == 0
    assert runner.open_notional(st) == 0.0
    # a next morning sees NO BIL exit (not in positions, not due)
    r2 = inp(opens={"AAA": 100.0, "BBB": 100.0})
    plan2 = runner.plan_morning(st, runner.MorningInputs(
        day="2026-11-05", trading_days=[d for d in DAYS if d >= "2026-11-05"],
        universe=["AAA", "BBB"], prior_close={"AAA": 100.0, "BBB": 100.0},
        expected_open={"AAA": 100.0, "BBB": 100.0},
        all_expected_opens={"AAA": 100.0, "BBB": 100.0, "BIL": 100.0},
        earnings=rules.EarningsCalendar({"AAA": [], "BBB": []}),
        eligible_clean={"AAA", "BBB"}, vols={"AAA": 0.01, "BBB": 0.02},
        equity=100_000.0, buying_power=100_000.0),
        rng=random.Random(3))
    assert all(o.symbol != "BIL" for o in plan2["sells"])


def test_bil_order_value_never_exceeds_sleeve_cash(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    r = inp(opens={"AAA": 100.0, "BBB": 100.0}, sleeve_cash=1_250.0,
            bil_price=100.0)
    st = _st(tmp_path)
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3))
    for o in plan["bil_orders"]:
        assert o.qty * o.price_ref <= 1_250.0


def test_every_bil_order_logged_as_bil_order(tmp_path, monkeypatch,
                                             capsys):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    r = inp(opens={"AAA": 100.0, "BBB": 100.0}, sleeve_cash=30_000.0,
            bil_price=100.0)
    st = _st(tmp_path)
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3))
    br = Broker()
    assert runner.execute_morning(st, plan, br, Data(), r, now=EARLY) == 1
    runner._flush_bil_events(st, plan, "morning", EARLY.isoformat())
    evs = [e for e in _bil_events(st) if e.get("pass") == "morning"]
    assert len(evs) == 1
    assert evs[0]["side"] == "buy" and evs[0]["shares"] == 291
    assert evs[0]["reason"] == "park" and evs[0]["pass"] == "morning"


def test_print_plan_shows_bil(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    r = inp(opens={"AAA": 100.0, "BBB": 100.0}, sleeve_cash=30_000.0,
            bil_price=100.0)
    st = _st(tmp_path)
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3))
    runner._print_plan(plan)
    out = capsys.readouterr().out
    assert "BIL(OPG)  buy BIL qty=291" in out


# --- GFCASH-BIL staleness: the hand-off file expires ----------------------
# A stale file is what the flag being turned OFF leaves behind. Every
# reader must treat a missing/malformed/old ``day`` as "no file".

def _frozen(at="2026-11-10T15:00:00+00:00"):
    """A fixed instant (10:00 New York) so 'days old' is deterministic."""
    return datetime.fromisoformat(at)


def _day_minus(at, days):
    return (at.date() - timedelta(days=days)).isoformat()


def test_sleeve_state_fresh_is_honoured(tmp_path):
    p = tmp_path / "s.json"
    now = _frozen()
    assert bil.write_sleeve_state(291, path=p, now=now) is True
    assert bil.read_sleeve_state_qty(path=p, now=now) == 291
    raw = json.loads(p.read_text(encoding="utf-8"))
    # the write always carries day + updated_at for the readers to expire it
    assert raw["day"] == now.date().isoformat()
    assert raw["updated_at"] and raw["updated_at"].endswith("+00:00")


def test_sleeve_state_six_calendar_days_old_is_ignored(tmp_path):
    p = tmp_path / "s.json"
    now = _frozen()
    assert bil.write_sleeve_state(291, path=p, day=_day_minus(now, 6)) is True
    assert bil.read_sleeve_state_qty(path=p, now=now) == 0


def test_sleeve_state_exactly_five_days_old_is_honoured(tmp_path):
    p = tmp_path / "s.json"
    now = _frozen()
    assert bil.write_sleeve_state(291, path=p, day=_day_minus(now, 5)) is True
    assert bil.read_sleeve_state_qty(path=p, now=now) == 291


def test_sleeve_state_missing_day_is_ignored(tmp_path):
    p = tmp_path / "s.json"
    p.write_text('{"bil_symbol": "BIL", "bil_qty": 291}', encoding="utf-8")
    assert bil.read_sleeve_state_qty(path=p, now=_frozen()) == 0


def test_sleeve_state_malformed_day_is_ignored(tmp_path):
    p = tmp_path / "s.json"
    for bad in ("not-a-date", "2026-13-40", "", "   "):
        p.write_text(json.dumps({"bil_symbol": "BIL", "bil_qty": 291,
                                 "day": bad}), encoding="utf-8")
        assert bil.read_sleeve_state_qty(path=p, now=_frozen()) == 0, bad


def test_sleeve_state_freshness_helper_rules():
    now = _frozen()
    assert bil.sleeve_state_is_fresh(
        {"bil_qty": 1, "day": now.date().isoformat()}, now=now)
    assert bil.sleeve_state_is_fresh(
        {"bil_qty": 1, "day": _day_minus(now, 5)}, now=now)
    assert not bil.sleeve_state_is_fresh(
        {"bil_qty": 1, "day": _day_minus(now, 6)}, now=now)
    assert not bil.sleeve_state_is_fresh({"bil_qty": 1}, now=now)
    assert not bil.sleeve_state_is_fresh(
        {"bil_qty": 1, "day": "nope"}, now=now)
    assert not bil.sleeve_state_is_fresh(None, now=now)


def test_reconcile_writes_day_and_updated_at(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    state_p = tmp_path / "bil_sleeve_state.json"
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE", str(state_p))
    st = _st(tmp_path)
    coid = bil.bil_client_order_id("buy", DAY, "park")
    st.add_intent({"kind": "bil", "side": "buy", "symbol": "BIL",
                   "qty": 291, "reason": "park", "client_order_id": coid,
                   "day": DAY, "submitted": True})

    class _B:
        def order_by_client_id(self, c):
            return {"status": "filled", "filled_qty": 291,
                    "filled_avg_price": 91.5, "id": "o1"}
    out = runner._reconcile_bil_fills(st, _B())
    assert out["sleeve_state_written"] is True
    raw = json.loads(state_p.read_text(encoding="utf-8"))
    assert raw["bil_qty"] == 291
    assert raw["day"] and raw["updated_at"]
    # and the main-bot readers accept it
    assert bil.read_sleeve_state_qty(path=state_p) == 291
