"""Unit tests for the XDATA-226 paper runner CLI.

Zero network: an autouse fixture makes every socket operation raise, and all
broker IO goes through ``alpaca_client.FakeTransport`` injected into the
client.  Universe / EDGAR data are passed in as plain records, so no test
touches the network or /root/trading-data.
"""

import argparse
import datetime as dt
import json
import socket

import pytest

from experiments.xdata226_paper import alpaca_client as A
from experiments.xdata226_paper import runner, sizing, state, strategy, universes

# Fake credentials -- never real keys.
KEY_ID = "TESTKEYID"
SECRET = "TESTSECRET"
PAPER = A.PAPER_BASE_URL
TODAY = dt.date(2026, 12, 18)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Any accidental live call fails loudly (zero-network proof)."""
    def _blocked(*args, **kwargs):
        raise AssertionError("network access attempted in a unit test")

    monkeypatch.setattr(socket, "socket", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket, "socketpair", _blocked)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class Broker:
    """In-memory Alpaca PAPER broker behind FakeTransport."""

    def __init__(self, *, equity=100_000.0, positions=None, open_orders=None,
                 snapshots=None, bars=None, assets=None, fail_symbols=None,
                 reject_status=None):
        self.equity_value = float(equity)
        self.positions_value = list(positions or [])
        self.open_orders_value = list(open_orders or [])
        self.snapshots_value = dict(snapshots or {})
        self.bars_value = dict(bars or {})
        self.assets_value = dict(assets or {})
        self.fail_symbols = set(fail_symbols or [])
        self.reject_status = dict(reject_status or {})
        self.submitted = []
        self.orders = {}
        self._seq = 0
        self.transport = A.FakeTransport(self._handle)

    # -- transport handler ------------------------------------------------
    def _handle(self, method, url, params, body):
        path = url.split("paper-api.alpaca.markets")[-1]
        if url.startswith("https://data.alpaca.markets"):
            path = url.split("data.alpaca.markets")[-1]
        if method == "GET" and path == "/v2/account":
            return 200, {"equity": str(self.equity_value)}
        if method == "GET" and path == "/v2/positions":
            return 200, self.positions_value
        if method == "GET" and path == "/v2/orders":
            return 200, self.open_orders_value
        if method == "POST" and path == "/v2/orders":
            return self._submit(body)
        if method == "GET" and path.startswith("/v2/orders/"):
            oid = path.rsplit("/", 1)[-1]
            return 200, self.orders[oid]
        if method == "GET" and path.startswith("/v2/assets/"):
            sym = path.rsplit("/", 1)[-1].upper()
            return 200, self.assets_value.get(sym, {"shortable": True,
                                                    "easy_to_borrow": True,
                                                    "tradable": True})
        if method == "GET" and path == "/v2/stocks/snapshots":
            wanted = str(params.get("symbols", "")).split(",")
            return 200, {s: self.snapshots_value[s] for s in wanted
                         if s in self.snapshots_value}
        if method == "GET" and path == "/v2/stocks/bars":
            sym = str(params.get("symbols", "")).upper()
            days = int(params.get("limit", 30))
            return 200, {"bars": {sym: list(self.bars_value.get(sym, []))[-days:]}}
        raise AssertionError(f"unexpected broker call: {method} {url} {params}")

    def _submit(self, body):
        self._seq += 1
        oid = f"ord{self._seq}"
        sym = str(body["symbol"]).upper()
        self.submitted.append({"id": oid, **dict(body)})
        status = self.reject_status.get(body.get("client_order_id"),
                                       self.reject_status.get(sym))
        if sym in self.fail_symbols or status:
            order = {"id": oid, "symbol": sym, "side": body["side"],
                     "status": status or "rejected", "filled_qty": "0",
                     "client_order_id": body["client_order_id"]}
        else:
            order = {"id": oid, "symbol": sym, "side": body["side"],
                     "status": "filled", "filled_qty": str(body["qty"]),
                     "client_order_id": body["client_order_id"]}
        self.orders[oid] = order
        return 200, order

    # -- convenience ------------------------------------------------------
    def order_posts(self):
        return [c for c in self.transport.calls
                if c["method"] == "POST" and c["url"].endswith("/v2/orders")]

    def client(self):
        return _client(self)


def _client(broker):
    return A.AlpacaPaperClient(A.Credentials(KEY_ID, SECRET), base_url=PAPER,
                               transport=broker.transport, clock=lambda: 0.0,
                               sleep=lambda s: None)


def _args(command, state_dir, **over):
    base = argparse.Namespace(command=command, leg_pct=sizing.LEG_PCT,
                              max_pairs=sizing.MAX_OPEN_PAIRS,
                              state_dir=str(state_dir), dry_run=False,
                              base_url=None, log_level="INFO")
    base.__dict__.update(over)
    return base


def _snap(open_price, prev_close, *, prev_date=None, daily_date=None,
          daily_close=None):
    """Snapshot; ``prevDailyBar``/``dailyBar`` optionally carry a ``t`` date."""
    out = {"latestTrade": {"p": open_price}, "minuteBar": {"c": open_price},
           "prevDailyBar": {"c": prev_close}}
    if prev_date is not None:
        out["prevDailyBar"]["t"] = f"{prev_date}T00:00:00Z"
    if daily_date is not None:
        out["dailyBar"] = {"c": daily_close if daily_close is not None else prev_close,
                           "t": f"{daily_date}T00:00:00Z"}
    return out


def _bars(price, volume=2_000_000, *, days=30, last="2026-12-17"):
    """Daily bars ending on ``last`` (inclusive), oldest first, dated."""
    import datetime as _d
    end = _d.date.fromisoformat(str(last))
    stamps = []
    cur = end
    while len(stamps) < days:
        if cur.weekday() < 5:
            stamps.append(cur)
        cur = cur - _d.timedelta(days=1)
    stamps.reverse()
    return [{"t": f"{d.isoformat()}T04:00:00Z", "c": price, "v": volume,
             "o": price, "h": price, "l": price} for d in stamps]


def _uni(symbol, indices, sic4="1234", cik=None):
    return universes.UniverseRecord(
        ticker=symbol, indices=frozenset(indices), cik=cik or f"000{symbol}",
        sic4=sic4)



class FakeEdgar:
    """EDGAR stand-in: no network, 8-K answer configurable."""

    def __init__(self, has_8k=False, raise_on_ask=False):
        self.has_8k = bool(has_8k)
        self.raise_on_ask = bool(raise_on_ask)
        self.asked = []
        self.kwargs = []

    def has_recent_8k(self, cik, t_minus_1_date, t_date, **kw):
        self.asked.append((cik, str(t_minus_1_date), str(t_date)))
        self.kwargs.append(dict(kw))
        if self.raise_on_ask:
            raise RuntimeError("EDGAR down")
        return self.has_8k

    def sic4(self, cik, today=None):
        return "7372"


def _open_pair(state_dir, **over):
    rec = state.new_pair_record(
        pair_id=over.pop("pair_id", "x226-20261215-AAA-BBB"),
        long_symbol=over.pop("long_symbol", "AAA"),
        short_symbol=over.pop("short_symbol", "BBB"),
        long_shares=over.pop("long_shares", 10),
        short_shares=over.pop("short_shares", 12),
        entry_price_long=over.pop("entry_price_long", 50.0),
        entry_price_short=over.pop("entry_price_short", 40.0),
        entry_date=over.pop("entry_date", "2026-12-15"),
        initial_gap_long=over.pop("initial_gap_long", -0.035),
        spread_atr20=over.pop("spread_atr20", 0.01),
    )
    store = state.PairStore(str(state_dir))
    store.save(rec)
    return rec


# ---------------------------------------------------------------------------
# CLI / safety
# ---------------------------------------------------------------------------
def test_cli_registers_three_subcommands_and_defaults():
    parser = runner.build_parser()
    for name in ("after-close", "open-exits", "open-entries"):
        a = parser.parse_args([name])
        assert a.command == name
        assert a.leg_pct == pytest.approx(0.05)
        assert a.max_pairs == 6
        assert a.state_dir == state.DEFAULT_STATE_DIR
        assert a.dry_run is False


def test_cli_accepts_overrides():
    a = runner.build_parser().parse_args(
        ["open-entries", "--leg-pct", "0.02", "--max-pairs", "3",
         "--state-dir", "/tmp/x226", "--dry-run"])
    assert (a.leg_pct, a.max_pairs, a.state_dir, a.dry_run) == (0.02, 3, "/tmp/x226", True)


def test_main_refuses_non_paper_base_url(tmp_path, capsys):
    code = runner.main(["after-close", "--state-dir", str(tmp_path),
                        "--base-url", "https://api.alpaca.markets"])
    out = capsys.readouterr()
    assert code == 2
    assert "REFUSING" in out.err
    assert "paper-api.alpaca.markets" in out.err


def test_main_refuses_paper_url_with_wrong_host(tmp_path, capsys):
    code = runner.main(["open-entries", "--state-dir", str(tmp_path),
                        "--base-url", "https://paper-api.alpaca.markets.example.net"])
    assert code == 2
    assert "REFUSING" in capsys.readouterr().err


def test_check_paper_base_url_accepts_only_paper():
    assert A.check_paper_base_url(PAPER) == PAPER
    with pytest.raises(A.PaperOnlyError):
        A.check_paper_base_url("https://api.alpaca.markets")


# ---------------------------------------------------------------------------
# after-close
# ---------------------------------------------------------------------------
def test_after_close_marks_profit_target_exit(tmp_path):
    _open_pair(tmp_path)
    broker = Broker(snapshots={"AAA": _snap(54.0, 53.0), "BBB": _snap(39.0, 40.0)})
    store = state.PairStore(str(tmp_path))
    marks = runner.run_after_close(_args("after-close", tmp_path), client=broker.client(),
                                   store=store, today=TODAY, universe_rows=[])
    assert len(marks) == 1
    rec = store.load("x226-20261215-AAA-BBB")
    assert rec.status == state.STATUS_EXIT_MARKED
    assert rec.exit_reason in (strategy.EXIT_PROFIT_TARGET, strategy.EXIT_DECAY)
    assert rec.exit_date == TODAY.isoformat()
    assert broker.order_posts() == []          # marking never sends orders


def test_after_close_marks_stop_exit(tmp_path):
    _open_pair(tmp_path, spread_atr20=0.01)
    # r_spread deeply negative -> stop (-1.5 * 0.01 = -0.015)
    broker = Broker(snapshots={"AAA": _snap(48.0, 48.0), "BBB": _snap(42.0, 42.0)})
    store = state.PairStore(str(tmp_path))
    marks = runner.run_after_close(_args("after-close", tmp_path), client=broker.client(),
                                   store=store, today=TODAY, universe_rows=[])
    assert [m["reason"] for m in marks] == [strategy.EXIT_STOP]
    assert store.load("x226-20261215-AAA-BBB").status == state.STATUS_EXIT_MARKED


def test_after_close_leaves_quiet_pair_open(tmp_path):
    _open_pair(tmp_path, spread_atr20=0.01)
    broker = Broker(snapshots={"AAA": _snap(50.0, 50.0), "BBB": _snap(40.0, 40.0)})
    store = state.PairStore(str(tmp_path))
    marks = runner.run_after_close(_args("after-close", tmp_path), client=broker.client(),
                                   store=store, today=TODAY, universe_rows=[])
    assert marks == []
    assert store.load("x226-20261215-AAA-BBB").status == state.STATUS_OPEN


# ---------------------------------------------------------------------------
# open-exits
# ---------------------------------------------------------------------------
def test_open_exits_closes_marked_pair_with_both_legs(tmp_path):
    _open_pair(tmp_path)
    store = state.PairStore(str(tmp_path))
    rec = store.load("x226-20261215-AAA-BBB")
    rec.transition(state.STATUS_EXIT_MARKED, exit_reason=strategy.EXIT_STOP,
                   exit_date=TODAY.isoformat())
    store.save(rec)
    broker = Broker(snapshots={"AAA": _snap(49.0, 49.0), "BBB": _snap(41.0, 41.0)})
    res = runner.run_open_exits(_args("open-exits", tmp_path), client=broker.client(),
                                store=store, today=TODAY)
    assert res and res[0]["closed"] is True
    posts = broker.order_posts()
    assert len(posts) == 2
    assert posts[0]["body"]["symbol"] == "AAA" and posts[0]["body"]["side"] == "sell"
    assert posts[1]["body"]["symbol"] == "BBB" and posts[1]["body"]["side"] == "buy"
    assert posts[0]["body"]["client_order_id"].startswith("x226-")
    assert posts[0]["body"]["time_in_force"] == "day"
    after = store.load("x226-20261215-AAA-BBB")
    assert after.status == state.STATUS_CLOSED
    assert after.exit_reason == strategy.EXIT_STOP
    assert after.exit_price_long == 49.0 and after.exit_price_short == 41.0


def test_open_exits_closes_on_gap_through_day15(tmp_path):
    _open_pair(tmp_path, entry_date="2026-12-01")
    store = state.PairStore(str(tmp_path))
    broker = Broker(snapshots={"AAA": _snap(50.0, 50.0), "BBB": _snap(40.0, 40.0)})
    res = runner.run_open_exits(_args("open-exits", tmp_path), client=broker.client(),
                                store=store, today=TODAY)
    assert res and res[0]["closed"] is True
    assert store.load("x226-20261215-AAA-BBB").status == state.STATUS_CLOSED
    assert store.load("x226-20261215-AAA-BBB").exit_reason == strategy.EXIT_TIME_CAP


def test_open_exits_dry_run_sends_nothing(tmp_path):
    rec = _open_pair(tmp_path)
    store = state.PairStore(str(tmp_path))
    rec.transition(state.STATUS_EXIT_MARKED, exit_reason=strategy.EXIT_STOP)
    store.save(rec)
    broker = Broker(snapshots={"AAA": _snap(49.0, 49.0), "BBB": _snap(41.0, 41.0)})
    runner.run_open_exits(_args("open-exits", tmp_path, dry_run=True),
                          client=broker.client(), store=store, today=TODAY)
    assert broker.order_posts() == []
    assert store.load("x226-20261215-AAA-BBB").status == state.STATUS_EXIT_MARKED


# ---------------------------------------------------------------------------
# open-entries
# ---------------------------------------------------------------------------
def _entry_scene(tmp_path, *, long_symbol="DRO", short_symbol="PEER", gap=-0.035,
                 peer_gap=0.005, extra_universe=(), fail_symbols=(), reject_status=None,
                 positions=None, open_orders=None, shortable=True, easy=True):
    prev_long = 50.0
    open_long = prev_long * (1.0 + gap)
    prev_peer = 40.0
    open_peer = prev_peer * (1.0 + peer_gap)
    snaps = {
        long_symbol: _snap(open_long, prev_long),
        short_symbol: _snap(open_peer, prev_peer),
    }
    bars = {long_symbol: _bars(prev_long), short_symbol: _bars(prev_peer)}
    assets = {short_symbol: {"shortable": shortable, "easy_to_borrow": easy,
                             "tradable": True},
              long_symbol: {"shortable": False, "easy_to_borrow": False,
                            "tradable": True}}
    uni = [_uni(long_symbol, [universes.SP400], sic4="7372"),
           _uni(short_symbol, [universes.SP500], sic4="7372"), *extra_universe]
    broker = Broker(equity=100_000.0, snapshots=snaps, bars=bars, assets=assets,
                    positions=positions, open_orders=open_orders,
                    fail_symbols=fail_symbols, reject_status=reject_status)
    return broker, uni, long_symbol, short_symbol


def test_open_entries_opens_a_pair(tmp_path):
    broker, uni, long_sym, short_sym = _entry_scene(tmp_path)
    store = state.PairStore(str(tmp_path))
    res = runner.run_open_entries(_args("open-entries", tmp_path),
                                  client=broker.client(), store=store, today=TODAY,
                                  edgar=FakeEdgar(), universe_rows=uni)
    assert res["opened"], res
    posts = broker.order_posts()
    assert len(posts) == 2
    assert posts[0]["body"]["symbol"] == long_sym and posts[0]["body"]["side"] == "buy"
    assert posts[1]["body"]["symbol"] == short_sym and posts[1]["body"]["side"] == "sell"
    assert posts[0]["body"]["client_order_id"].startswith("x226-")
    assert posts[0]["body"]["time_in_force"] == "day"
    pairs = store.open_pairs()
    assert len(pairs) == 1
    rec = list(pairs.values())[0]
    assert rec.long_symbol == long_sym and rec.short_symbol == short_sym
    # 5% of 100k = $5,000/leg: 5000/48.25 -> 103 long, 5000/40.20 -> 124 short
    assert rec.long_shares == 103 and rec.short_shares == 124
    assert rec.status == state.STATUS_OPEN


def test_open_entries_dry_run_submits_no_orders(tmp_path):
    broker, uni, _, _ = _entry_scene(tmp_path)
    store = state.PairStore(str(tmp_path))
    res = runner.run_open_entries(_args("open-entries", tmp_path, dry_run=True),
                                  client=broker.client(), store=store, today=TODAY,
                                  edgar=FakeEdgar(), universe_rows=uni)
    assert res["opened"] and res["opened"][0].get("dry_run") is True
    assert broker.order_posts() == []
    assert store.open_pairs() == {}


def test_open_entries_skips_on_position_collision(tmp_path):
    broker, uni, long_sym, _ = _entry_scene(tmp_path)
    broker.positions_value = [{"symbol": long_sym, "qty": "10"}]
    store = state.PairStore(str(tmp_path))
    res = runner.run_open_entries(_args("open-entries", tmp_path),
                                  client=broker.client(), store=store, today=TODAY,
                                  edgar=FakeEdgar(), universe_rows=uni)
    assert res["opened"] == []
    assert any(s["reason"] == "already_held" for s in res["skipped"])
    assert broker.order_posts() == []


def test_open_entries_skips_opposite_open_order(tmp_path):
    broker, uni, long_sym, _ = _entry_scene(tmp_path)
    broker.open_orders_value = [{"symbol": long_sym, "side": "sell"}]
    store = state.PairStore(str(tmp_path))
    res = runner.run_open_entries(_args("open-entries", tmp_path),
                                  client=broker.client(), store=store, today=TODAY,
                                  edgar=FakeEdgar(), universe_rows=uni)
    assert res["opened"] == []
    assert any(s["reason"] == "open_order_opposite_direction" for s in res["skipped"])
    assert broker.order_posts() == []


def test_open_entries_skips_duplicate_open_pair_symbol(tmp_path):
    _open_pair(tmp_path, long_symbol="DRO", short_symbol="ZZZ")
    broker, uni, _, _ = _entry_scene(tmp_path)
    store = state.PairStore(str(tmp_path))
    res = runner.run_open_entries(_args("open-entries", tmp_path),
                                  client=broker.client(), store=store, today=TODAY,
                                  edgar=FakeEdgar(), universe_rows=uni)
    assert res["opened"] == []
    assert any(s["reason"] == "already_in_open_pair" for s in res["skipped"])
    assert broker.order_posts() == []


def test_open_entries_respects_max_pairs(tmp_path):
    broker, uni, long_sym, short_sym = _entry_scene(tmp_path)
    store = state.PairStore(str(tmp_path))
    # One open pair already on the books; --max-pairs 1 means no new pair.
    _open_pair(tmp_path, pair_id="x226-20261214-OLD-OLD2",
               long_symbol="OLD", short_symbol="OLD2", entry_date="2026-12-14")
    res = runner.run_open_entries(_args("open-entries", tmp_path, max_pairs=1),
                                  client=broker.client(), store=store, today=TODAY,
                                  edgar=FakeEdgar(), universe_rows=uni)
    assert res["opened"] == []
    assert any(s["reason"] == "max_pairs" for s in res["skipped"])
    assert broker.order_posts() == []


def test_open_entries_max_pairs_zero_blocks_everything(tmp_path):
    broker, uni, _, _ = _entry_scene(tmp_path)
    store = state.PairStore(str(tmp_path))
    res = runner.run_open_entries(_args("open-entries", tmp_path, max_pairs=0),
                                  client=broker.client(), store=store, today=TODAY,
                                  edgar=FakeEdgar(), universe_rows=uni)
    assert res["opened"] == []
    assert broker.order_posts() == []


def test_open_entries_one_sided_failure_flattens_the_filled_leg(tmp_path):
    broker, uni, long_sym, short_sym = _entry_scene(tmp_path)
    broker.fail_symbols.add(short_sym)      # short leg rejected, long leg fills
    store = state.PairStore(str(tmp_path))
    res = runner.run_open_entries(_args("open-entries", tmp_path),
                                  client=broker.client(), store=store, today=TODAY,
                                  edgar=FakeEdgar(), universe_rows=uni)
    assert res["opened"] == []
    posts = broker.order_posts()
    # long buy filled, short rejected -> a FLAT order for the long leg.
    flat = [p for p in posts if "-FLAT-" in str(p["body"]["client_order_id"])]
    assert len(flat) == 1
    assert flat[0]["body"]["symbol"] == long_sym
    assert flat[0]["body"]["side"] == "sell"
    assert flat[0]["body"]["client_order_id"].endswith("-FLAT-L")
    assert store.open_pairs() == {}


def test_open_entries_ignores_gap_outside_window(tmp_path):
    broker, uni, _, _ = _entry_scene(tmp_path, gap=-0.02)
    store = state.PairStore(str(tmp_path))
    res = runner.run_open_entries(_args("open-entries", tmp_path),
                                  client=broker.client(), store=store, today=TODAY,
                                  edgar=FakeEdgar(has_8k=True), universe_rows=uni)
    assert res["candidates"] == 0
    assert broker.order_posts() == []


def test_open_entries_ignores_non_shortable_peer(tmp_path):
    broker, uni, _, _ = _entry_scene(tmp_path, shortable=False, easy=False)
    store = state.PairStore(str(tmp_path))
    res = runner.run_open_entries(_args("open-entries", tmp_path),
                                  client=broker.client(), store=store, today=TODAY,
                                  edgar=FakeEdgar(), universe_rows=uni)
    assert res["opened"] == []
    assert broker.order_posts() == []


def test_open_entries_excludes_8k_filer(tmp_path):
    broker, uni, long_sym, _ = _entry_scene(tmp_path)
    store = state.PairStore(str(tmp_path))
    res = runner.run_open_entries(_args("open-entries", tmp_path),
                                  client=broker.client(), store=store, today=TODAY,
                                  edgar=FakeEdgar(has_8k=True), universe_rows=uni)
    assert res["candidates"] == 0
    assert broker.order_posts() == []
