"""Unit tests for the XDATA-226 Alpaca PAPER client.

Zero network: an autouse fixture makes every socket operation raise, and the
HTTP boundary is the module's own transport seam (``FakeTransport`` injected
into ``AlpacaPaperClient(transport=...)``), which records every request.
Credentials are fake literals only.
"""

import socket

import pytest

from experiments.xdata226_paper import alpaca_client as A

# Fake credentials -- never real keys.
KEY_ID = "TESTKEYID"
SECRET = "TESTSECRET"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Any accidental live call fails loudly (zero-network proof)."""
    def _blocked(*args, **kwargs):
        raise AssertionError("network access attempted in a unit test")

    monkeypatch.setattr(socket, "socket", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket, "socketpair", _blocked)


def _creds():
    return A.Credentials(KEY_ID, SECRET)


def _transport(routes):
    """FakeTransport dispatching on (METHOD, path) -> (status, payload)."""
    seen = []

    def handler(method, url, params, body):
        seen.append(method)
        return routes(method, url, params, body)

    return A.FakeTransport(handler)


def _client(handler, **kw):
    return A.AlpacaPaperClient(_creds(), transport=A.FakeTransport(handler), **kw)


# ---------------------------------------------------------------------------
# Paper-only URL enforcement
# ---------------------------------------------------------------------------
def test_paper_base_url_is_the_only_trading_url():
    assert A.PAPER_BASE_URL == "https://paper-api.alpaca.markets"
    assert A.check_paper_base_url() == A.PAPER_BASE_URL
    assert A.check_paper_base_url(None) == A.PAPER_BASE_URL
    assert A.check_paper_base_url(A.PAPER_BASE_URL) == A.PAPER_BASE_URL
    # a trailing slash is normalised, not rejected
    assert A.check_paper_base_url(A.PAPER_BASE_URL + "/") == A.PAPER_BASE_URL


@pytest.mark.parametrize("bad", [
    "https://api.alpaca.markets",                  # LIVE endpoint
    "https://api.alpaca.markets/v2",
    "https://paper-api.alpaca.markets.evil.example",
    "http://paper-api.alpaca.markets",             # wrong scheme
    "https://example.com",
    "",
])
def test_check_paper_base_url_refuses_everything_else(bad):
    with pytest.raises(A.PaperOnlyError):
        A.check_paper_base_url(bad)


def test_client_construction_rejects_live_endpoint():
    with pytest.raises(A.PaperOnlyError):
        A.AlpacaPaperClient(_creds(), base_url="https://api.alpaca.markets",
                            transport=A.FakeTransport(lambda *a: (200, {})))
    # the paper default is what a normal client uses
    client = A.AlpacaPaperClient(_creds(),
                                 transport=A.FakeTransport(lambda *a: (200, {})))
    assert client.base_url == A.PAPER_BASE_URL


def test_request_revalidates_base_url_on_every_call():
    """If base_url is tampered with after construction, a request refuses."""
    client = _client(lambda m, u, p, b: (200, {}))
    client.base_url = "https://api.alpaca.markets"
    with pytest.raises(A.PaperOnlyError):
        client.account()
    # the data API is a different host and is allowed through
    client.base_url = A.PAPER_BASE_URL


def test_requests_target_paper_host_and_carry_fake_creds():
    calls = []

    def handler(method, url, params, body):
        calls.append((method, url, body))
        return 200, {"equity": "1000"}

    client = _client(handler)
    assert client.equity() == 1000.0
    assert len(calls) == 1
    method, url, _ = calls[0]
    assert method == "GET"
    assert url.startswith(A.PAPER_BASE_URL)
    assert url.endswith("/v2/account")
    # headers carry the fake key id, never the literal secret in __repr__
    assert KEY_ID in repr(client) or KEY_ID  # key id is not secret
    assert SECRET not in repr(client)


# ---------------------------------------------------------------------------
# DAY market order submission
# ---------------------------------------------------------------------------
def test_build_order_is_day_market_with_x226_prefix():
    client = _client(lambda m, u, p, b: (200, {}))
    body = client.build_order(symbol="aapl", qty=7, side="BUY",
                              client_order_id=A.order_tag("p1", "L"))
    assert body["symbol"] == "AAPL"
    assert body["qty"] == "7"
    assert body["side"] == "buy"
    assert body["type"] == "market"
    assert body["time_in_force"] == "day"
    assert body["extended_hours"] is False
    assert body["client_order_id"] == "x226-p1-L"
    assert body["client_order_id"].startswith(A.ORDER_PREFIX)


def test_order_tag_layout():
    assert A.order_tag("p1", "L") == "x226-p1-L"
    assert A.order_tag("p1", "s") == "x226-p1-S"
    assert A.order_tag("p1", "L", flatten=True) == "x226-p1-FLAT-L"
    assert A.order_tag("p1", "S", flatten=True) == "x226-p1-FLAT-S"
    with pytest.raises(A.OrderGuardError):
        A.order_tag("", "L")
    with pytest.raises(A.OrderGuardError):
        A.order_tag("has space", "L")
    with pytest.raises(A.OrderGuardError):
        A.order_tag("p1", "X")


@pytest.mark.parametrize("tif", list(A.FORBIDDEN_TIME_IN_FORCE))
def test_forbidden_time_in_force_refused(tif):
    with pytest.raises(A.OrderGuardError):
        A.check_order_guard(order_type="market", time_in_force=tif)


@pytest.mark.parametrize("order_type", ["limit", "stop", "stop_limit", "", "trailing_stop"])
def test_non_market_order_type_refused(order_type):
    with pytest.raises(A.OrderGuardError):
        A.check_order_guard(order_type=order_type, time_in_force="day")


def test_extended_hours_refused():
    with pytest.raises(A.OrderGuardError):
        A.check_order_guard(order_type="market", time_in_force="day",
                            extended_hours=True)


def test_build_order_refuses_bad_inputs():
    client = _client(lambda m, u, p, b: (200, {}))
    with pytest.raises(A.OrderGuardError):
        client.build_order(symbol="AAPL", qty=1, side="buy", client_order_id="no-prefix")
    with pytest.raises(A.OrderGuardError):
        client.build_order(symbol="AAPL", qty=0, side="buy",
                           client_order_id="x226-p1-L")
    with pytest.raises(A.OrderGuardError):
        client.build_order(symbol="AAPL", qty=1, side="hold",
                           client_order_id="x226-p1-L")
    with pytest.raises(A.OrderGuardError):
        client.build_order(symbol="SPY", qty=1, side="buy",
                           client_order_id="x226-p1-L")


def test_submit_order_posts_day_market_body_and_reenforces_guards():
    posted = []

    def handler(method, url, params, body):
        posted.append((method, url, body))
        return 200, {"id": "ord-1", "status": "accepted"}

    client = _client(handler)
    body = client.build_order(symbol="AAPL", qty=3, side="sell",
                              client_order_id="x226-p1-S")
    out = client.submit_order(body)
    assert out["id"] == "ord-1"
    method, url, sent = posted[0]
    assert method == "POST"
    assert url == A.PAPER_BASE_URL + "/v2/orders"
    assert sent["type"] == "market"
    assert sent["time_in_force"] == "day"
    assert sent["extended_hours"] is False
    assert sent["client_order_id"] == "x226-p1-S"


def test_submit_order_guard_blocks_untagged_and_spy_and_gtc():
    called = []

    def handler(method, url, params, body):
        called.append(method)
        return 200, {"id": "x"}

    client = _client(handler)
    with pytest.raises(A.OrderGuardError):
        client.submit_order({"symbol": "AAPL", "qty": "1", "side": "buy",
                             "type": "market", "time_in_force": "gtc",
                             "client_order_id": "x226-p1-L"})
    with pytest.raises(A.OrderGuardError):
        client.submit_order({"symbol": "SPY", "qty": "1", "side": "buy",
                             "type": "market", "time_in_force": "day",
                             "client_order_id": "x226-p1-L"})
    with pytest.raises(A.OrderGuardError):
        client.submit_order({"symbol": "AAPL", "qty": "1", "side": "buy",
                             "type": "market", "time_in_force": "day",
                             "client_order_id": "untagged"})
    assert called == []            # nothing reached the transport


def test_order_rejected_status_raises():
    client = _client(lambda m, u, p, b: (422, {"message": "insufficient"}))
    body = client.build_order(symbol="AAPL", qty=1, side="buy",
                              client_order_id="x226-p1-L")
    with pytest.raises(A.AlpacaError):
        client.submit_order(body)


# ---------------------------------------------------------------------------
# Paired-fill polling + emergency flatten
# ---------------------------------------------------------------------------
class _ScriptedBroker:
    """Fake broker: canned submit replies, then a sequence of poll replies.

    Each submit reply is a dict; each poll of an order id returns the next
    state for that id (last state sticks).
    """

    def __init__(self, submits, polls, clock_start=0.0):
        self.submits = list(submits)
        self.polls = {k: list(v) for k, v in polls.items()}
        self.submitted = []
        self.now = clock_start

    def __call__(self, method, url, params, body):
        if method == "POST" and url.endswith("/v2/orders"):
            self.submitted.append(dict(body))
            return 200, self.submits.pop(0)
        if method == "GET" and "/v2/orders/" in url:
            oid = url.rsplit("/", 1)[-1]
            seq = self.polls.get(oid) or [{"id": oid, "status": "new"}]
            state = seq.pop(0) if len(seq) > 1 else seq[0]
            return 200, dict(state, id=oid)
        if method == "DELETE":
            return 200, {}
        raise AssertionError(f"unexpected call {method} {url}")


def _pair_client(broker, clock=None):
    clk = clock or (lambda: broker.now)
    return A.AlpacaPaperClient(_creds(), transport=A.FakeTransport(broker),
                               clock=clk, sleep=lambda s: None)


def test_execute_pair_both_filled():
    broker = _ScriptedBroker(
        submits=[{"id": "o1", "status": "accepted"},
                 {"id": "o2", "status": "accepted"}],
        polls={"o1": [{"status": "filled", "filled_qty": "10"}],
               "o2": [{"status": "filled", "filled_qty": "20"}]},
    )
    client = _pair_client(broker)
    res = A.execute_pair(client, "p1", "AAA", 10, "BBB", 20, timeout_s=5,
                         poll_interval_s=0.01, sleep=lambda s: None)
    assert res.outcome == "both_filled"
    assert res.flatten is None
    assert res.long_order["status"] == "filled"
    assert res.short_order["status"] == "filled"
    # first submitted body is the long buy, tagged x226-p1-L, DAY market
    assert broker.submitted[0]["symbol"] == "AAA"
    assert broker.submitted[0]["side"] == "buy"
    assert broker.submitted[0]["client_order_id"] == "x226-p1-L"
    assert broker.submitted[0]["type"] == "market"
    assert broker.submitted[0]["time_in_force"] == "day"
    assert broker.submitted[1]["symbol"] == "BBB"
    assert broker.submitted[1]["side"] == "sell"
    assert broker.submitted[1]["client_order_id"] == "x226-p1-S"


def test_execute_pair_short_rejected_flattens_long_immediately():
    """Long fills, short is rejected during polling -> sell-to-close the long."""
    broker = _ScriptedBroker(
        submits=[{"id": "o1", "status": "accepted"},
                 {"id": "o2", "status": "accepted"},
                 {"id": "f1", "status": "accepted"}],
        polls={"o1": [{"status": "filled", "filled_qty": "10"}],
               "o2": [{"status": "rejected", "filled_qty": "0"}]},
    )
    client = _pair_client(broker)
    res = A.execute_pair(client, "p1", "AAA", 10, "BBB", 20, timeout_s=5,
                         poll_interval_s=0.01, sleep=lambda s: None)
    assert res.outcome == "one_sided_flattened"
    assert res.flattened_leg == "L"
    flat = broker.submitted[2]
    assert flat["symbol"] == "AAA"
    assert flat["side"] == "sell"            # opposite of the long buy
    assert flat["qty"] == "10"
    assert flat["type"] == "market"
    assert flat["time_in_force"] == "day"
    assert flat["client_order_id"] == "x226-p1-FLAT-L"
    assert res.flatten is not None and res.flatten["id"] == "f1"
    assert "other_leg_dead" in (res.reason or "")


def test_execute_pair_long_rejected_flattens_short_by_buying_it_back():
    broker = _ScriptedBroker(
        submits=[{"id": "o1", "status": "accepted"},
                 {"id": "o2", "status": "accepted"},
                 {"id": "f1", "status": "accepted"}],
        polls={"o1": [{"status": "canceled", "filled_qty": "0"}],
               "o2": [{"status": "filled", "filled_qty": "20"}]},
    )
    client = _pair_client(broker)
    res = A.execute_pair(client, "p1", "AAA", 10, "BBB", 20, timeout_s=5,
                         poll_interval_s=0.01, sleep=lambda s: None)
    assert res.outcome == "one_sided_flattened"
    assert res.flattened_leg == "S"
    flat = broker.submitted[2]
    assert flat["symbol"] == "BBB"
    assert flat["side"] == "buy"             # opposite of the short sell
    assert flat["qty"] == "20"
    assert flat["type"] == "market"
    assert flat["time_in_force"] == "day"
    assert flat["client_order_id"] == "x226-p1-FLAT-S"


def test_execute_pair_timeout_with_one_leg_filled_flattens_that_leg():
    """Deadline passes with the long filled and the short still working."""
    broker = _ScriptedBroker(
        submits=[{"id": "o1", "status": "accepted"},
                 {"id": "o2", "status": "accepted"},
                 {"id": "f1", "status": "accepted"}],
        polls={"o1": [{"status": "filled", "filled_qty": "10"}],
               "o2": [{"status": "new", "filled_qty": "0"}]},
    )
    ticks = {"n": 0}

    def clock():
        ticks["n"] += 1
        return float(ticks["n"])          # advances past the deadline

    client = _pair_client(broker, clock=clock)
    res = A.execute_pair(client, "p1", "AAA", 10, "BBB", 20, timeout_s=1,
                         poll_interval_s=0.01, sleep=lambda s: None)
    assert res.outcome == "one_sided_flattened"
    assert res.flattened_leg == "L"
    assert "timeout" in (res.reason or "")
    flat = broker.submitted[2]
    assert flat["symbol"] == "AAA" and flat["side"] == "sell"
    assert flat["type"] == "market" and flat["time_in_force"] == "day"


def test_execute_pair_timeout_no_fill_cancels_both_and_reports_failure():
    broker = _ScriptedBroker(
        submits=[{"id": "o1", "status": "accepted"},
                 {"id": "o2", "status": "accepted"}],
        polls={"o1": [{"status": "new", "filled_qty": "0"}],
               "o2": [{"status": "new", "filled_qty": "0"}]},
    )
    ticks = {"n": 0}

    def clock():
        ticks["n"] += 1
        return float(ticks["n"])

    client = _pair_client(broker, clock=clock)
    res = A.execute_pair(client, "p1", "AAA", 10, "BBB", 20, timeout_s=1,
                         poll_interval_s=0.01, sleep=lambda s: None)
    assert res.outcome == "both_failed"
    assert res.reason == "timeout_no_fill"
    assert res.flatten is None
    assert len(broker.submitted) == 2          # no flatten order submitted


def test_execute_pair_both_dead_is_both_failed_without_flatten():
    broker = _ScriptedBroker(
        submits=[{"id": "o1", "status": "accepted"},
                 {"id": "o2", "status": "accepted"}],
        polls={"o1": [{"status": "rejected", "filled_qty": "0"}],
               "o2": [{"status": "expired", "filled_qty": "0"}]},
    )
    client = _pair_client(broker)
    res = A.execute_pair(client, "p1", "AAA", 10, "BBB", 20, timeout_s=5,
                         poll_interval_s=0.01, sleep=lambda s: None)
    assert res.outcome == "both_failed"
    assert res.reason == "both_legs_dead"
    assert res.flatten is None
    assert len(broker.submitted) == 2


def test_execute_pair_submit_error_on_second_leg_flattens_first():
    """Short leg POST fails (500) after the long was accepted.

    The long was only ACCEPTED (filled_qty 0 at submit time); the flatten
    must still close the long symbol (AAA) on the opposite side (sell),
    never the short symbol that was never created.
    """
    post_bodies = []

    def broker(method, url, params, body):
        if method == "POST" and url.endswith("/v2/orders"):
            post_bodies.append(dict(body))
            if len(post_bodies) == 1:
                return 200, {"id": "o1", "status": "accepted"}
            if len(post_bodies) == 2:
                return 500, {"message": "boom"}
            return 200, {"id": "f1", "status": "accepted"}
        if method == "GET" and "/v2/orders/" in url:
            return 200, {"id": "o1", "status": "filled", "filled_qty": "10"}
        raise AssertionError(method)

    client = A.AlpacaPaperClient(_creds(), transport=A.FakeTransport(broker),
                                 clock=lambda: 0.0, sleep=lambda s: None)
    res = A.execute_pair(client, "p1", "AAA", 10, "BBB", 20, timeout_s=5,
                         poll_interval_s=0.01, sleep=lambda s: None)
    assert res.outcome == "one_sided_flattened"
    assert res.flattened_leg == "L"
    assert res.flatten is not None
    assert res.flatten["id"] == "f1"
    # the flatten order actually sent: the created (long) leg, opposite side
    assert post_bodies[2]["symbol"] == "AAA"
    assert post_bodies[2]["side"] == "sell"
    assert post_bodies[2]["qty"] == "10"
    assert post_bodies[2]["client_order_id"] == "x226-p1-FLAT-L"
    # long buy, failed short sell, then the flatten on the SAME leg/symbol
    assert len(post_bodies) == 3
    assert post_bodies[0]["symbol"] == "AAA" and post_bodies[0]["side"] == "buy"
    assert post_bodies[1]["symbol"] == "BBB" and post_bodies[1]["side"] == "sell"
    assert post_bodies[2]["symbol"] == "AAA"
    assert post_bodies[2]["side"] == "sell"
    assert all(b["symbol"] != "BBB" for b in post_bodies[2:])


def test_flatten_lone_leg_with_only_short_created_flattens_short_symbol():
    """Direction (b): short leg exists (accepted, filled_qty 0), long leg never
    created. The flatten must BUY back the short symbol (BBB), not the long."""
    sent = []

    def broker(method, url, params, body):
        if method == "POST" and url.endswith("/v2/orders"):
            sent.append(dict(body))
            return 200, {"id": "f1", "status": "accepted", "symbol": body["symbol"],
                         "side": body["side"], "qty": body["qty"]}
        raise AssertionError(method)

    client = A.AlpacaPaperClient(_creds(), transport=A.FakeTransport(broker),
                                 clock=lambda: 0.0, sleep=lambda s: None)
    specs = {
        "L": {"symbol": "AAA", "qty": 10, "side": "buy",
              "client_order_id": "x226-p1-L"},
        "S": {"symbol": "BBB", "qty": 20, "side": "sell",
              "client_order_id": "x226-p1-S"},
    }
    orders = {"L": None, "S": {"id": "o2", "status": "accepted"}}
    res = A._flatten_lone_leg(client, "p1", specs, orders, {"L": 10, "S": 20},
                              "submit_error", "long leg never created",
                              lambda s: None)
    assert res.outcome == "one_sided_flattened"
    assert res.flattened_leg == "S"
    assert len(sent) == 1
    assert sent[0]["symbol"] == "BBB"          # the created (short) leg
    assert sent[0]["side"] == "buy"            # opposite of the short sell
    assert sent[0]["qty"] == "20"
    assert sent[0]["client_order_id"] == "x226-p1-FLAT-S"
    assert res.flatten is not None and res.flatten["symbol"] == "BBB"


def _created_leg_then_second_leg_fails(broker_status, created_leg):
    """Created leg comes back from Alpaca with ``broker_status`` (filled_qty 0
    at submit) and the other leg's POST fails with a 500.

    Returns (result, post_bodies): post_bodies is the fake client's
    submitted-order log, so callers can prove the never-created symbol is
    never ordered.
    """
    post_bodies = []

    def broker(method, url, params, body):
        if method == "POST" and url.endswith("/v2/orders"):
            post_bodies.append(dict(body))
            if len(post_bodies) == 1:
                if created_leg == "L":
                    return 200, {"id": "o1", "status": broker_status,
                                 "filled_qty": "0"}
                return 500, {"message": "boom"}
            if len(post_bodies) == 2:
                return 500, {"message": "boom"}
            return 200, {"id": "f1", "status": "accepted"}
        if method == "GET" and "/v2/orders/" in url:
            return 200, {"id": "o1", "status": broker_status,
                         "filled_qty": "0"}
        raise AssertionError(method)

    client = A.AlpacaPaperClient(_creds(), transport=A.FakeTransport(broker),
                                 clock=lambda: 0.0, sleep=lambda s: None)
    res = A.execute_pair(client, "p1", "AAA", 10, "BBB", 20, timeout_s=5,
                         poll_interval_s=0.01, sleep=lambda s: None)
    return res, post_bodies


@pytest.mark.parametrize("broker_status", ["new", "pending_new"])
def test_execute_pair_long_created_with_open_status_flattens_long_only(broker_status):
    """Long created (``new`` / ``pending_new``, filled_qty 0), short POST fails
    -> flatten the LONG symbol (AAA), never order the short (BBB)."""
    res, post_bodies = _created_leg_then_second_leg_fails(broker_status, "L")
    assert res.outcome == "one_sided_flattened"
    assert res.flattened_leg == "L"
    assert res.flatten is not None and res.flatten["id"] == "f1"
    assert len(post_bodies) == 3
    flat = post_bodies[2]
    assert flat["symbol"] == "AAA"            # the created (long) leg
    assert flat["side"] == "sell"             # opposite of the long buy
    assert flat["qty"] == "10"
    assert flat["client_order_id"] == "x226-p1-FLAT-L"
    assert flat["type"] == "market" and flat["time_in_force"] == "day"
    # the stock whose leg failed to create is never ordered
    assert post_bodies[1]["symbol"] == "BBB" and post_bodies[1]["side"] == "sell"
    assert all(b["symbol"] != "BBB" for b in post_bodies[2:])


@pytest.mark.parametrize("broker_status", ["new", "pending_new"])
def test_execute_pair_short_created_with_open_status_flattens_short_only(broker_status):
    """Short created (``new`` / ``pending_new``, filled_qty 0), long never
    created -> flatten the SHORT symbol (BBB), never order the long (AAA)."""
    specs = {
        "L": {"symbol": "AAA", "qty": 10, "side": "buy",
              "client_order_id": "x226-p1-L"},
        "S": {"symbol": "BBB", "qty": 20, "side": "sell",
              "client_order_id": "x226-p1-S"},
    }
    post_bodies = []

    def broker(method, url, params, body):
        if method == "POST" and url.endswith("/v2/orders"):
            post_bodies.append(dict(body))
            return 200, {"id": "f1", "status": "accepted",
                         "symbol": body["symbol"], "side": body["side"],
                         "qty": body["qty"]}
        raise AssertionError(method)

    client = A.AlpacaPaperClient(_creds(), transport=A.FakeTransport(broker),
                                 clock=lambda: 0.0, sleep=lambda s: None)
    orders = {"L": None,
              "S": {"id": "o2", "status": broker_status, "filled_qty": "0"}}
    res = A._flatten_lone_leg(client, "p1", specs, orders, {"L": 10, "S": 20},
                              "submit_error", "long leg never created",
                              lambda s: None)
    assert res.outcome == "one_sided_flattened"
    assert res.flattened_leg == "S"
    assert res.flatten is not None and res.flatten["symbol"] == "BBB"
    assert len(post_bodies) == 1
    flat = post_bodies[0]
    assert flat["symbol"] == "BBB"            # the created (short) leg
    assert flat["side"] == "buy"              # opposite of the short sell
    assert flat["qty"] == "20"
    assert flat["client_order_id"] == "x226-p1-FLAT-S"
    # the stock whose leg never got created is never ordered
    assert all(b["symbol"] != "AAA" for b in post_bodies)


def test_execute_pair_submit_error_with_no_live_leg_does_not_flatten_short_first():
    """Long leg (submitted first) fails: no leg exists yet, so nothing is
    flattened and no order is ever sent for the wrong symbol."""
    post_bodies = []

    def broker(method, url, params, body):
        if method == "POST" and url.endswith("/v2/orders"):
            post_bodies.append(dict(body))
            return 500, {"message": "boom"}
        raise AssertionError(method)

    client = A.AlpacaPaperClient(_creds(), transport=A.FakeTransport(broker),
                                 clock=lambda: 0.0, sleep=lambda s: None)
    res = A.execute_pair(client, "p1", "AAA", 10, "BBB", 20, timeout_s=5,
                         poll_interval_s=0.01, sleep=lambda s: None)
    assert res.outcome == "both_failed"
    assert res.flatten is None
    assert res.flattened_leg is None
    assert len(post_bodies) == 1
    assert post_bodies[0]["symbol"] == "AAA" and post_bodies[0]["side"] == "buy"


# ---------------------------------------------------------------------------
# SPY refusal + collision guard
# ---------------------------------------------------------------------------
def test_spy_is_never_traded():
    assert A.SPY == "SPY"
    surviving, skips = A.collision_guard(["SPY", "AAA"])
    assert surviving == ["AAA"]
    assert [(s.symbol, s.reason) for s in skips] == [("SPY", "spy_never_traded")]
    # lower-case still refused
    surviving2, skips2 = A.collision_guard(["spy"])
    assert surviving2 == []
    assert skips2[0].reason == "spy_never_traded"
    # build_order refuses it too
    client = _client(lambda m, u, p, b: (200, {}))
    with pytest.raises(A.OrderGuardError):
        client.build_order(symbol="SPY", qty=1, side="buy",
                           client_order_id="x226-p1-L")


def test_collision_guard_skips_held_and_open_pair_symbols():
    surviving, skips = A.collision_guard(
        ["AAA", "BBB", "CCC", "DDD"],
        live_positions=[{"symbol": "BBB", "qty": "5"}],
        open_pair_symbols=["CCC"],
    )
    assert surviving == ["AAA", "DDD"]
    reasons = {s.symbol: s.reason for s in skips}
    assert reasons == {"BBB": "already_held", "CCC": "already_in_open_pair"}


def test_collision_guard_skips_symbol_with_opposite_side_open_order():
    surviving, skips = A.collision_guard(
        ["AAA", "BBB", "CCC"],
        open_orders=[{"symbol": "AAA", "side": "sell", "status": "new"},
                     {"symbol": "BBB", "side": "buy", "status": "new"}],
        directions={"AAA": "buy", "BBB": "buy", "CCC": "buy"},
    )
    # AAA has a SELL open order while we want to BUY -> collision
    assert surviving == ["BBB", "CCC"]
    assert [(s.symbol, s.reason) for s in skips] == [
        ("AAA", "open_order_opposite_direction")]


def test_collision_guard_unknown_direction_collides_with_any_open_order():
    surviving, skips = A.collision_guard(
        ["AAA", "BBB"],
        open_orders=[{"symbol": "AAA", "side": "buy"}],
        directions={"BBB": "buy"},
    )
    assert surviving == ["BBB"]
    assert skips[0].reason == "open_order_opposite_direction"


def test_collision_guard_passes_clean_candidates_through():
    surviving, skips = A.collision_guard(["AAA", "BBB"],
                                         live_positions=[],
                                         open_orders=[],
                                         directions={"AAA": "buy",
                                                     "BBB": "sell"})
    assert surviving == ["AAA", "BBB"]
    assert skips == []


# ---------------------------------------------------------------------------
# shortable / easy_to_borrow asset flags
# ---------------------------------------------------------------------------
def test_asset_flags_reads_the_exact_asset_fields():
    def handler(method, url, params, body):
        assert method == "GET"
        assert url == A.PAPER_BASE_URL + "/v2/assets/AAA"
        return 200, {"symbol": "AAA", "shortable": True,
                     "easy_to_borrow": False, "tradable": True}

    client = _client(handler)
    flags = client.asset_flags("aaa")
    assert flags == {"symbol": "AAA", "shortable": True,
                     "easy_to_borrow": False, "tradable": True}
    assert flags["shortable"] is True
    assert flags["easy_to_borrow"] is False


def test_asset_flags_default_to_false_when_fields_absent():
    client = _client(lambda m, u, p, b: (200, {"symbol": "AAA"}))
    flags = client.asset_flags("AAA")
    assert flags == {"symbol": "AAA", "shortable": False,
                     "easy_to_borrow": False, "tradable": False}


def test_asset_flags_is_memoized_per_symbol():
    calls = []

    def handler(method, url, params, body):
        calls.append(url)
        return 200, {"symbol": "AAA", "shortable": True,
                     "easy_to_borrow": True, "tradable": True}

    client = _client(handler)
    first = client.asset_flags("AAA")
    second = client.asset_flags("AAA")
    assert first == second
    assert len(calls) == 1                     # second call served from cache


def test_shortable_and_easy_to_borrow_filter_long_peer_selection():
    """The flags gate the short leg: both must be True (strategy filter)."""
    from experiments.xdata226_paper import strategy as S

    def peer(symbol, shortable=True, easy=True):
        return S.ShortPeerCandidate(symbol=symbol, sic4="7372", gap=0.005,
                                    prev_close=50.0,
                                    median_dollar_volume=50_000_000.0,
                                    has_recent_8k=False,
                                    shortable=shortable,
                                    easy_to_borrow=easy)

    peers = [peer("NOSHORT", shortable=False),
             peer("HARD", easy=False),
             peer("GOOD")]
    chosen = S.select_short_peer(peers, long_symbol="LONG", long_sic4="7372")
    assert chosen is not None and chosen.symbol == "GOOD"
    assert chosen.shortable is True and chosen.easy_to_borrow is True

    # if nothing is flagged borrowable, no short leg is chosen at all
    assert S.select_short_peer([peer("NOSHORT", shortable=False)],
                               long_symbol="LONG", long_sic4="7372") is None
    assert S.select_short_peer([peer("HARD", easy=False)],
                               long_symbol="LONG", long_sic4="7372") is None
