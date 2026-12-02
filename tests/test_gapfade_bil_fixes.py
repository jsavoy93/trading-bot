"""GFCASH-BIL regression tests for the five post-review fixes (PR #163).

Each test is written so it FAILS on the pre-fix code (2f18484) and PASSES
at head:

  1. the REAL morning builder quotes BIL separately and keeps BIL out of
     the universe / expected opens;
  2. a broker that RAISES on BIL submit never blocks the gap-fade orders
     or the state save;
  3. after-close reconcile records a partial BIL fill from the broker (a
     smaller holding, capped at broker/ledger truth, no position);
  4. the real-cash floor in ``_real_bil_fields`` (min of sleeve idle cash
     and real cash minus buffer, never margin);
  5. rerun idempotency: the BIL order id ignores qty and an existing open
     BIL order is checked FIRST.
"""

import random
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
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


def _st(tmp_path, name="s"):
    st = StateStore(tmp_path / name)
    st.load()
    return st


def _inp(**kw):
    """Morning input pair (signal + real) like tests/test_gapfade_bil.py."""
    opens = kw.pop("opens", {"AAA": 95.0, "BBB": 96.0})
    prior = {s: 100.0 for s in opens}
    base = dict(
        day=DAY, trading_days=[d for d in DAYS if d >= DAY],
        universe=list(opens), prior_close=prior, expected_open=dict(opens),
        all_expected_opens=dict(opens),
        earnings=runner.rules.EarningsCalendar({s: [] for s in opens}),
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


class Broker:
    """Gap-fade broker fake; ``raise_bil`` makes every BIL submit RAISE."""

    def __init__(self, raise_bil=False):
        self.calls = []
        self.raise_bil = raise_bil
        self.by_coid = {}

    def _guard(self, symbol):
        if self.raise_bil and symbol == "BIL":
            raise RuntimeError("simulated BIL submit failure")

    def submit_opg_buy(self, symbol, qty, coid):
        self._guard(symbol)
        self.calls.append(("buy", symbol, qty, coid))
        resp = {"id": f"o{len(self.calls)}", "status": "accepted",
                "client_order_id": coid, "filled_qty": "0"}
        self.by_coid[coid] = resp
        return resp

    def submit_opg_sell(self, symbol, qty, coid):
        self._guard(symbol)
        self.calls.append(("sell", symbol, qty, coid))
        resp = {"id": f"o{len(self.calls)}", "status": "accepted",
                "client_order_id": coid, "filled_qty": "0"}
        self.by_coid[coid] = resp
        return resp

    def order_by_client_id(self, coid):
        return self.by_coid.get(coid)


class Data:
    def __init__(self):
        self.delays = {}

    def atr14(self, symbol, day):
        return 1.0


# --- 1. REAL builder: BIL quoted separately, never a universe name -------
class _Client:
    """Minimal Alpaca-paper client for ``_build_real_morning``."""

    base = "https://paper.local"

    def __init__(self):
        self.snapshot_calls = []

    def account(self):
        return {"equity": "100000", "buying_power": "40000",
                "cash": "40000"}

    def position(self, symbol):
        return None

    def snapshot_prices(self, symbols):
        self.snapshot_calls.append(list(symbols))
        out = {s: {"latestTrade": {"p": {"AAA": 95.0, "BBB": 96.0}[s]}}
               for s in symbols if s in ("AAA", "BBB")}
        if "BIL" in symbols:
            out["BIL"] = {"latestTrade": {"p": 100.0}}
        return out

    def daily_bars(self, symbols, start, end):
        rows = [{"t": "2026-11-02T05:00:00Z", "o": 100.0, "h": 101.0,
                 "l": 99.0, "c": 100.0, "v": 1e6},
                {"t": "2026-11-03T05:00:00Z", "o": 100.0, "h": 101.0,
                 "l": 99.0, "c": 100.0, "v": 1e6}]
        return {s: list(rows) for s in symbols if s in ("AAA", "BBB")}


def test_real_builder_quotes_bil_separately(tmp_path, monkeypatch):
    from experiments.gapfade_midcap_paper import marketdata
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    monkeypatch.setattr(
        "experiments.gapfade_midcap_paper.earnings.load_calendar",
        lambda cache_dir, symbols, **kw: (
            runner.rules.EarningsCalendar({s: [] for s in symbols}), []))
    monkeypatch.setattr(runner, "_trading_days",
                        lambda client, day, **kw: [d for d in DAYS
                                                   if d >= day])

    real_cls = marketdata.AlpacaMarketData

    class FakeData(real_cls):
        def __init__(self, client, cache_dir, **kw):
            super().__init__(client, cache_dir, today=date(2026, 11, 4))
            self._members = ["AAA", "BBB"]

    monkeypatch.setattr(marketdata, "AlpacaMarketData", FakeData)

    client = _Client()
    st = _st(tmp_path)
    inp = runner._build_real_morning(
        {"day": DAY}, st, client, EARLY,
        session={"open": "09:30", "close": "16:00"})
    assert inp is not runner._SKIP_TODAY
    # BIL's quote was fetched by a snapshot that contains ONLY BIL
    assert ["BIL"] in client.snapshot_calls
    assert inp.bil_price == 100.0
    # ...and BIL is not a universe / expected-open name
    assert "BIL" not in inp.universe
    assert "BIL" not in inp.expected_open
    assert "BIL" not in inp.expected_open_all
    assert all("BIL" not in call or call == ["BIL"]
               for call in client.snapshot_calls)


# --- 2. a BIL submit that RAISES never blocks gap-fade orders ------------
def test_bil_submit_raise_never_blocks_gapfade_or_save(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    r = _inp(sleeve_cash=2_000.0, bil_shares_held=5, bil_price=100.0)
    st = _st(tmp_path)
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3),
                               size_fraction=0.025)
    assert [o.side for o in plan["bil_orders"]] == ["sell"]
    assert plan["buys"], "expected gap-fade buys"
    br = Broker(raise_bil=True)
    n = runner.execute_morning(st, plan, br, Data(), r, now=EARLY)
    # every gap-fade buy WAS submitted despite the BIL raise
    sent = [(c[0], c[1], c[2]) for c in br.calls]
    assert sent == [("buy", o.symbol, o.qty) for o in plan["buys"]]
    assert n == len(plan["buys"])
    # the BIL intent is persisted with note=submit_error...
    bil_ints = [x for x in st.intents() if x.get("kind") == "bil"]
    assert len(bil_ints) == 1
    assert bil_ints[0]["note"] == "submit_error"
    assert bil_ints[0]["submitted"] is False
    # ...because execute_morning ended with state.save() (reload sees it)
    saved = _st(tmp_path)
    assert any(x.get("kind") == "bil" and x.get("note") == "submit_error"
               for x in saved.intents())
    assert any(x.get("kind") == "real" and x.get("symbol") == plan["buys"][0]
               .symbol for x in saved.intents())


# --- 3. partial fill reconciled after close (smaller holding) ------------
def test_partial_bil_fill_reconciled_after_close(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    st = _st(tmp_path)
    coid = bil.bil_client_order_id("buy", DAY, "park")
    st.add_intent({"kind": "bil", "side": "buy", "symbol": "BIL",
                   "qty": 10, "reason": "park", "client_order_id": coid,
                   "day": DAY, "submitted": True})

    class PartialBroker:
        def order_by_client_id(self, cid):
            if cid != coid:
                return None
            return {"id": "x1", "status": "canceled",
                    "client_order_id": cid, "filled_qty": "4",
                    "filled_avg_price": "99.9"}

    out = runner._reconcile_bil_fills(st, PartialBroker())
    rec = st.intent(coid)
    assert rec["fill_qty"] == 4
    assert rec["fill_price"] == 99.9
    assert rec["order_status"] == "canceled"
    assert out["partial"] == 1
    # the holding is the broker truth (4 shares), capped, never 10
    assert bil.bil_qty(st.intents()) == 4
    assert out["bil_held"] == 4
    # BIL is cash management: never a position
    assert "BIL" not in st.positions()
    # rerunning the pass is idempotent (a recorded fill is left alone)
    again = runner._reconcile_bil_fills(st, PartialBroker())
    assert again["settled"] == 0
    assert st.intent(coid)["fill_qty"] == 4


# --- 4. real-cash floor in _real_bil_fields ------------------------------
def test_real_cash_floor_never_margin(tmp_path):
    st = _st(tmp_path)
    fields = runner._real_bil_fields(
        st, 100_000.0, bil_price=100.0,
        account_returns={"cash": 2_000.0})
    # 30% cap would be 30_000; the REAL cash less the 3% buffer wins
    assert fields["sleeve_cash"] == pytest.approx(1_940.0)
    assert fields["sleeve_cash"] != 30_000.0
    # buying power / margin never raises the floor
    fields2 = runner._real_bil_fields(
        st, 100_000.0, bil_price=100.0,
        account={"cash": 2_000.0, "buying_power": 400_000.0},
        account_returns={"equity": 100_000.0, "cash": 2_000.0,
                         "buying_power": 400_000.0})
    assert fields2["sleeve_cash"] == pytest.approx(1_940.0)


# --- 5. rerun idempotency: qty-independent id, broker checked first ------
def test_rerun_bil_order_id_ignores_qty_and_dedupes(tmp_path, monkeypatch):
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    a = bil.bil_client_order_id("buy", DAY, "park", qty=291)
    b = bil.bil_client_order_id("buy", DAY, "park", qty=97)
    assert a == b
    assert a == bil.bil_client_order_id("buy", DAY, "park")

    # plan twice with a different sleeve cash (=> different qty), same day
    st = _st(tmp_path)
    r1 = _inp(opens={"AAA": 100.0, "BBB": 100.0}, sleeve_cash=30_000.0,
              bil_price=100.0)
    p1 = runner.plan_morning(st, r1.as_signal_inputs, rng=random.Random(3))
    r2 = _inp(opens={"AAA": 100.0, "BBB": 100.0}, sleeve_cash=10_000.0,
              bil_price=100.0)
    p2 = runner.plan_morning(st, r2.as_signal_inputs, rng=random.Random(3))
    assert p1["bil_orders"] and p2["bil_orders"]
    assert p1["bil_orders"][0].qty != p2["bil_orders"][0].qty
    assert (p1["bil_orders"][0].client_order_id
            == p2["bil_orders"][0].client_order_id)

    # execute the first plan, then the second: only ONE BIL submit, because
    # the existing order is found (broker lookup) BEFORE submitting
    br = Broker()
    runner.execute_morning(st, p1, br, Data(), r1, now=EARLY)
    runner.execute_morning(st, p2, br, Data(), r2, now=EARLY)
    bil_submits = [c for c in br.calls if c[1] == "BIL"]
    assert len(bil_submits) == 1


# --- 6. re-park after exits: sleeve cash is NET of the BIL value --------
def test_repark_after_exits_uses_net_idle_cash(tmp_path, monkeypatch):
    """209 BIL held, no exposure, $9,100 idle -> re-park the rest.

    ``sleeve_cash`` is the sleeve's idle cash ALREADY NET of the BIL market
    value, so the park target is ``held + floor((idle - buffer) / price)``.
    The pre-fix code treated the idle cash as the whole target (91 < 209)
    and never re-parked. FAILS on 13b5a7b's plan().
    """
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    r = _inp(opens={"AAA": 100.0, "BBB": 100.0}, sleeve_cash=9_100.0,
             bil_shares_held=209, bil_price=100.0)
    st = _st(tmp_path)
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3))
    assert plan["buys"] == []
    assert len(plan["bil_orders"]) == 1
    o = plan["bil_orders"][0]
    # buffer 3% of 9,100 = 273 -> floor(8,827 / 100) = 88 more shares
    assert (o.side, o.qty, o.reason) == ("buy", 88, "repark")
    # and the pure plan agrees: target = 209 + 88 = 297
    p = bil.plan(day=DAY, sleeve_equity=100_000.0, buying_power=9_100.0,
                 sleeve_cash=9_100.0, buys=[], sells=[],
                 bil_shares_held=209, bil_price=100.0, buffer_pct=3.0)
    assert p["target_shares"] == 297
    assert p["orders"][0].qty == 88


def test_negative_idle_cash_sells_bil_to_fund():
    """Idle cash below zero (settled exits still owed cash) -> SELL BIL."""
    p = bil.plan(day=DAY, sleeve_equity=100_000.0, buying_power=-500.0,
                 sleeve_cash=-500.0, buys=[], sells=[],
                 bil_shares_held=209, bil_price=100.0, buffer_pct=0.0)
    assert len(p["orders"]) == 1
    o = p["orders"][0]
    assert (o.side, o.qty, o.symbol) == ("sell", 5, "BIL")
    assert p["target_shares"] == 0
    # capped by what is held
    p2 = bil.plan(day=DAY, sleeve_equity=100_000.0, buying_power=-900.0,
                  sleeve_cash=-900.0, buys=[], sells=[],
                  bil_shares_held=3, bil_price=100.0, buffer_pct=0.0)
    assert p2["orders"][0].qty == 3
    # nothing held -> no order, explained
    p3 = bil.plan(day=DAY, sleeve_equity=100_000.0, buying_power=-900.0,
                  sleeve_cash=-900.0, buys=[], sells=[],
                  bil_shares_held=0, bil_price=100.0, buffer_pct=0.0)
    assert p3["orders"] == []
    assert p3["events"][0]["note"] == "no BIL held to fund the shortfall"


# --- 7. sleeve BIL qty is min(broker BIL, sleeve ledger) -----------------
def test_bil_qty_is_min_of_broker_and_sleeve_ledger(tmp_path, monkeypatch):
    """The main bot can hold BIL too: a funding sale must never sell BIL the
    sleeve does not own. Ledger 291 submitted buys, broker 500 -> 291."""
    monkeypatch.setenv("GAPFADE_PARK_IDLE_IN_BIL", "1")
    st = _st(tmp_path)
    coid = bil.bil_client_order_id("buy", DAY, "park")
    st.add_intent({"kind": "bil", "side": "buy", "symbol": "BIL",
                   "qty": 291, "reason": "park", "client_order_id": coid,
                   "day": DAY, "submitted": True})
    assert bil.bil_qty(st.intents(), broker_held=500) == 291
    assert bil.bil_qty(st.intents()) == 291          # ledger only
    assert bil.bil_qty(st.intents(), broker_held=100) == 100   # broker bound
    assert bil.bil_qty(st.intents(), broker_held=0) == 0
    # no ledger evidence: a sleeve that never traded BIL owns none of it
    assert bil.bil_qty([], broker_held=500) == 0
    # a rejected intent never bought a share
    st.add_intent({"kind": "bil", "side": "buy", "symbol": "BIL",
                   "qty": 50, "reason": "park",
                   "client_order_id": coid + "x", "day": DAY,
                   "submitted": False})
    assert bil.bil_qty(st.intents(), broker_held=500) == 291
    # the REAL morning fields use the same capped holding
    fields = runner._real_bil_fields(st, 100_000.0, bil_price=100.0,
                                     broker_bil_held=500)
    assert fields["bil_shares_held"] == 291


# --- 8. read-only sleeve state file (main-bot attribution) ----------------
def test_sleeve_state_roundtrip_and_zero_on_missing(tmp_path):
    """The main bot reads a fixed-path JSON; missing/garbage => 0."""
    p = tmp_path / "bil_sleeve_state.json"
    assert bil.read_sleeve_state_qty(path=p) == 0        # missing
    now = datetime.fromisoformat(DAY + "T15:00:00+00:00")
    assert bil.write_sleeve_state(291, path=p, day=DAY, now=now) is True
    assert bil.read_sleeve_state_qty(path=p, now=now) == 291
    p.write_text("not json", encoding="utf-8")           # unreadable
    assert bil.read_sleeve_state_qty(path=p) == 0
    p.write_text('{"bil_symbol": "SPY", "bil_qty": 9}', encoding="utf-8")
    assert bil.read_sleeve_state_qty(path=p) == 0        # wrong symbol
    assert bil.write_sleeve_state(-5, path=p, day=DAY, now=now) is True
    assert bil.read_sleeve_state_qty(path=p, now=now) == 0  # clamped


def test_sleeve_state_fixed_path_convention(monkeypatch, tmp_path):
    # the suite fixture pre-sets GAPFADE_SLEEVE_BIL_STATE; drop it so the
    # derived default path under GAPFADE_MIDCAP_STATE_DIR is exercised.
    monkeypatch.delenv("GAPFADE_SLEEVE_BIL_STATE", raising=False)
    monkeypatch.setenv("GAPFADE_MIDCAP_STATE_DIR", str(tmp_path))
    assert bil.sleeve_state_path() == tmp_path / "bil_sleeve_state.json"
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE", str(tmp_path / "x.json"))
    assert bil.sleeve_state_path() == tmp_path / "x.json"


def test_reconcile_writes_sleeve_state_after_fill(tmp_path, monkeypatch):
    """A filled park order leaves a state file the main bot can read."""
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
            assert c == coid
            return {"status": "filled", "filled_qty": 291,
                    "filled_avg_price": 91.5, "id": "o1"}
    out = runner._reconcile_bil_fills(st, _B())
    assert out["sleeve_state_written"] is True
    assert bil.read_sleeve_state_qty(path=state_p) == 291


def test_write_path_never_live_without_env(monkeypatch, tmp_path):
    """Belt and braces: with the isolation env in place (as the fixture
    sets it) the resolved path is under tmp, never /root/trading-data."""
    monkeypatch.setenv("GAPFADE_MIDCAP_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE",
                       str(tmp_path / "bil_sleeve_state.json"))
    assert str(bil.sleeve_state_path()).startswith(str(tmp_path))


def test_reconcile_writes_nothing_when_flag_off(tmp_path, monkeypatch):
    state_p = tmp_path / "bil_sleeve_state.json"
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE", str(state_p))
    st = _st(tmp_path)
    runner._reconcile_bil_fills(st, object())
    assert not state_p.exists()                 # no intent, no write
