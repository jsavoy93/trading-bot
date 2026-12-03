"""GFNEWS-SHADOW — log-only Alpaca news snapshot for gap-fade candidates.

Fully offline (FakeSession, no network, no credentials). Covers the exact
request URL/params and pagination, the jsonl schema, the hook running AFTER
order submission, fail-safe error lines + exactly one runner warning, the env
flag matrix, and the read-only offline analyzer. tmp_path only.
"""

import dataclasses
import json
import random
import sys
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from experiments.gapfade_midcap_paper import alpaca_news_shadow as shadow  # noqa: E402
from experiments.gapfade_midcap_paper import analyze_alpaca_news_shadow as ana  # noqa: E402
from experiments.gapfade_midcap_paper import news_filter  # noqa: E402
from experiments.gapfade_midcap_paper import rules  # noqa: E402
from experiments.gapfade_midcap_paper import runner  # noqa: E402
from experiments.gapfade_midcap_paper.state import StateStore  # noqa: E402

ET = news_filter.ET
DAYS = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05",
        "2026-11-06", "2026-11-09"]
DAY = "2026-11-04"
DAY_DATE = date(2026, 11, 4)
EARLY = datetime(2026, 11, 4, 14, 20, tzinfo=timezone.utc)   # 09:20 EST
FLAG = shadow.FLAG_ENV


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)
    yield


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    return True


class Resp:
    def __init__(self, body, status=200):
        self._body = body
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 300:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._body


class FakeSession:
    """Records every GET; serves queued bodies (or raises) in order."""

    def __init__(self, bodies=None, exc=None):
        self.bodies = list(bodies or [])
        self.exc = exc
        self.calls = []
        self.headers = {"APCA-API-KEY-ID": "test-key",
                        "APCA-API-SECRET-KEY": "test-secret"}

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append({"url": url, "headers": headers,
                           "params": dict(params or {}), "timeout": timeout})
        if self.exc is not None:
            raise self.exc
        body = self.bodies.pop(0) if self.bodies else {"news": []}
        return body if isinstance(body, Resp) else Resp(body)


def art(aid, created, headline="h", symbols=None):
    return {"id": aid, "created_at": created, "updated_at": created,
            "source": "benzinga", "headline": headline,
            "symbols": symbols or ["AAA"],
            # provider noise that must NOT be kept:
            "content": "LONG BODY", "summary": "LONG SUMMARY"}


def utc_iso(dt):
    return dt.astimezone(timezone.utc).isoformat()


# --- AC1: exact request + window + pagination -----------------------------
def test_ac1_request_params_window_and_pagination(on, tmp_path):
    start, end = news_filter.news_window(DAY_DATE, DAYS)
    sess = FakeSession([
        {"news": [art("n1", "2026-11-04T12:00:00Z")],
         "next_page_token": "tok-2"},
        {"news": [art("n2", "2026-11-04T13:00:00Z"),
                  art("n1", "2026-11-04T12:00:00Z")],   # dup on page 2
         "next_page_token": None},
    ])
    res = shadow.shadow_check(
        et_day=DAY, data_dir=tmp_path, trading_days=DAYS,
        candidates=[{"symbol": "aaa", "gap": -0.06}],
        bought={"AAA"}, session=sess)
    assert res == 1
    # exactly two requests; token only on the second
    assert len(sess.calls) == 2
    c1, c2 = sess.calls
    assert c1["url"] == "https://data.alpaca.markets/v1beta1/news"
    assert c1["params"] == {
        "symbols": "AAA", "start": utc_iso(start), "end": utc_iso(end),
        "limit": 50, "include_content": "false", "sort": "desc"}
    assert start == datetime(2026, 11, 3, 16, 0, tzinfo=ET)
    assert end == datetime(2026, 11, 4, 9, 30, tzinfo=ET)
    assert c1["timeout"] == shadow.REQUEST_TIMEOUT_S
    assert c2["params"]["page_token"] == "tok-2"
    assert {k: v for k, v in c2["params"].items()
            if k != "page_token"} == c1["params"]
    # headers carry the paper key pair, never logged
    assert c1["headers"] == {"APCA-API-KEY-ID": "test-key",
                             "APCA-API-SECRET-KEY": "test-secret"}
    row = json.loads((tmp_path / shadow.LOG_FILENAME).read_text())
    assert row["n_articles"] == 2                # dup id merged
    assert {a["id"] for a in row["articles"]} == {"n1", "n2"}


def test_ac1_symbols_batched_into_one_request(on, tmp_path):
    sess = FakeSession([{"news": []}])
    syms = [f"S{i:02d}" for i in range(5)]
    shadow.shadow_check(
        et_day=DAY, data_dir=tmp_path, trading_days=DAYS,
        candidates=[{"symbol": s, "gap": -0.05} for s in syms],
        session=sess)
    assert len(sess.calls) == 1
    assert sess.calls[0]["params"]["symbols"] == ",".join(syms)


def test_ac1_batched_response_articles_are_attributed_per_symbol(
        on, tmp_path):
    """One batched request must NOT hand every article to every symbol."""
    sess = FakeSession([{"news": [
        art("a1", "2026-11-04T12:00:00Z", symbols=["AAA"]),
        art("b1", "2026-11-04T12:30:00Z", symbols=["BBB"]),
        art("ab1", "2026-11-04T13:00:00Z", symbols=["aaa", "BBB"]),
        art("x1", "2026-11-04T13:10:00Z", symbols=["ZZZ"]),
    ]}])
    n = shadow.shadow_check(
        et_day=DAY, data_dir=tmp_path, trading_days=DAYS,
        candidates=[{"symbol": s, "gap": -0.05} for s in ("AAA", "BBB")],
        session=sess)
    assert n == 2
    assert len(sess.calls) == 1                        # one batch
    rows = {json.loads(x)["symbol"]: json.loads(x) for x in
            (tmp_path / shadow.LOG_FILENAME).read_text().splitlines()}
    assert {a["id"] for a in rows["AAA"]["articles"]} == {"a1", "ab1"}
    assert {a["id"] for a in rows["BBB"]["articles"]} == {"b1", "ab1"}
    assert rows["AAA"]["n_articles"] == 2
    assert rows["BBB"]["n_articles"] == 2
    assert all("x1" != a["id"]
               for r in rows.values() for a in r["articles"])


# --- AC2: jsonl schema -----------------------------------------------------
def test_ac2_row_schema_and_articles_are_brief(on, tmp_path):
    sess = FakeSession([{"news": [
        art("n1", "2026-11-04T12:00:00Z", headline="beats estimates")]}])
    err = FakeSession(exc=RuntimeError("boom"))
    shadow.shadow_check(et_day=DAY, data_dir=tmp_path, trading_days=DAYS,
                        candidates=[{"symbol": "AAA", "gap": -0.07}],
                        bought={"AAA"}, session=sess)
    shadow.shadow_check(et_day=DAY, data_dir=tmp_path, trading_days=DAYS,
                        candidates=[{"symbol": "BBB", "gap": None}],
                        session=err, warn=lambda _l: None)
    lines = (tmp_path / shadow.LOG_FILENAME).read_text().splitlines()
    assert len(lines) == 2
    want = {"et_day", "logged_at", "symbol", "gap", "status",
            "gfnews_decision", "bought", "alpaca_ok", "error", "n_articles",
            "articles"}
    rows = [json.loads(x) for x in lines]
    for row in rows:
        assert set(row) == want
        assert set(row["gfnews_decision"]) == {"decision", "reason"}
    ok, bad = rows[0], rows[1]
    assert ok["symbol"] == "AAA" and ok["alpaca_ok"] is True
    assert ok["bought"] is True and ok["error"] is None
    assert ok["gfnews_decision"] == {"decision": "allow", "reason": None}
    assert ok["n_articles"] == 1
    assert set(ok["articles"][0]) == set(shadow.ARTICLE_KEYS)
    assert bad["symbol"] == "BBB" and bad["alpaca_ok"] is False
    assert bad["bought"] is False and bad["error"]
    blob = (tmp_path / shadow.LOG_FILENAME).read_text()
    assert "LONG BODY" not in blob and "LONG SUMMARY" not in blob
    assert '"content"' not in blob and '"summary"' not in blob


def test_ac2_gfnews_skip_reason_recorded(on, tmp_path):
    verdict = types.SimpleNamespace(is_news=True, reason="overnight_news_sec",
                                    evidence={"form": "8-K"})
    sess = FakeSession([{"news": []}])
    shadow.shadow_check(et_day=DAY, data_dir=tmp_path, trading_days=DAYS,
                        candidates=[{"symbol": "CCC", "gap": -0.09,
                                     "gfnews": verdict}], session=sess)
    row = json.loads((tmp_path / shadow.LOG_FILENAME).read_text())
    assert row["gfnews_decision"] == {"decision": "skip",
                                      "reason": "overnight_news_sec"}


# --- AC3: hook AFTER order submission, allowed AND skipped ----------------
class Broker:
    def __init__(self):
        self.calls = []

    def submit_opg_buy(self, symbol, qty, coid):
        self.calls.append(("buy", symbol))
        return {"id": f"o{len(self.calls)}", "status": "accepted",
                "client_order_id": coid, "filled_qty": "0"}

    def submit_opg_sell(self, symbol, qty, coid):
        self.calls.append(("sell", symbol))
        return {"id": f"o{len(self.calls)}", "status": "accepted",
                "client_order_id": coid, "filled_qty": "0"}

    def order_by_client_id(self, coid):
        return None


class Data:
    def __init__(self):
        self.delays = {}
        self.atr = {"AAA": 1.0, "BBB": 1.0}

    def atr14(self, symbol, day):
        return self.atr.get(symbol)


def _inp(opens):
    prior = {s: 100.0 for s in opens}
    sig = runner.MorningInputs(
        day=DAY, trading_days=[d for d in DAYS if d >= DAY],
        universe=list(opens), prior_close=prior, expected_open=dict(opens),
        all_expected_opens=dict(opens),
        earnings=rules.EarningsCalendar({s: [] for s in opens}),
        eligible_clean=set(opens),
        vols={s: 0.01 * (i + 1) for i, s in enumerate(sorted(opens))},
        equity=100_000.0, buying_power=100_000.0)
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


def _skip_filter(skipped):
    def _f(symbols, day, trading_days):
        allowed = [s for s in symbols if s not in skipped]
        return allowed, {s: skipped[s] for s in symbols if s in skipped}
    return _f


def test_ac3_hook_runs_after_orders_and_covers_allow_and_skip(
        tmp_path, monkeypatch):
    order = []

    class OrderBroker(Broker):
        def submit_opg_buy(self, symbol, qty, coid):
            order.append(symbol)
            return super().submit_opg_buy(symbol, qty, coid)

    monkeypatch.setattr(shadow, "shadow_check",
                        lambda **kw: order.append(("shadow", kw)))
    monkeypatch.setenv(FLAG, "1")
    verdict = types.SimpleNamespace(is_news=True, reason="overnight_news_sec",
                                    evidence=None)
    r = _inp({"AAA": 94.0, "BBB": 93.0})            # both gap down ~6-7%
    st = StateStore(tmp_path / "s")
    st.load()
    plan = runner.plan_morning(st, r.as_signal_inputs, rng=random.Random(3),
                               news_filter=_skip_filter({"BBB": verdict}))
    assert [o.symbol for o in plan["buys"]] == ["AAA"]
    # Simulate a planned-but-unsubmitted entry: a second buy order whose
    # submit is skipped as a duplicate BEFORE the buy loop runs, so the
    # order is planned (in plan["buys"]) yet never submitted/recorded.
    ghost = dataclasses.replace(plan["buys"][0], symbol="BBB",
                                  client_order_id="gf_mid-BBB-buy-" + DAY +
                                  "-1")
    plan["buys"] = list(plan["buys"]) + [ghost]
    st.record_order_id(ghost.client_order_id)        # -> "skip duplicate"
    runner.execute_morning(st, plan, OrderBroker(), Data(), r, now=EARLY)
    assert order == ["AAA"]                          # only AAA submitted
    order.clear()
    runner._alpaca_news_shadow(st, plan, r, EARLY)
    assert order, "shadow_check was not called"
    assert order[-1][0] == "shadow"                  # strictly AFTER orders
    kw = order[-1][1]
    syms = {c["symbol"] for c in kw["candidates"]}
    assert syms == {"AAA", "BBB"}                    # allowed AND skipped
    by = {c["symbol"]: c for c in kw["candidates"]}
    assert by["BBB"]["gfnews_reason"] == "overnight_news_sec"
    assert by["AAA"]["gfnews"] is None
    assert kw["bought"] == {"AAA"}   # only the SUBMITTED entry, not BBB
    assert kw["data_dir"] == st.dir


def test_ac3_hook_is_noop_when_flag_off(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(shadow, "shadow_check",
                        lambda **kw: called.append(kw))
    st = StateStore(tmp_path / "s")
    st.load()
    runner._alpaca_news_shadow(st, {"news_candidates": [{"symbol": "AAA"}]},
                               _inp({"AAA": 94.0}), EARLY)
    assert called == []


# --- AC4: fail-safe -------------------------------------------------------
def test_ac4_http_error_one_line_per_symbol_and_one_warning(on, tmp_path):
    warns = []
    sess = FakeSession(exc=RuntimeError("network down"))
    n = shadow.shadow_check(
        et_day=DAY, data_dir=tmp_path, trading_days=DAYS,
        candidates=[{"symbol": s, "gap": -0.05}
                    for s in ("AAA", "BBB", "CCC")],
        session=sess, warn=warns.append)
    assert n == 3
    rows = [json.loads(x) for x in
            (tmp_path / shadow.LOG_FILENAME).read_text().splitlines()]
    assert len(rows) == 3
    assert [r["symbol"] for r in rows] == ["AAA", "BBB", "CCC"]
    assert all(r["alpaca_ok"] is False and r["error"] for r in rows)
    assert len(warns) == 1
    assert "3 fetch failure" in warns[0]


def test_ac4_rate_limited_is_recorded(on, tmp_path):
    sess = FakeSession([Resp({"message": "slow down"}, status=429)])
    shadow.shadow_check(et_day=DAY, data_dir=tmp_path, trading_days=DAYS,
                        candidates=[{"symbol": "AAA"}], session=sess,
                        warn=lambda _l: None)
    row = json.loads((tmp_path / shadow.LOG_FILENAME).read_text())
    assert row["alpaca_ok"] is False and row["error"] == "rate_limited"


def test_ac4_runner_hook_never_raises(tmp_path, monkeypatch):
    def boom(**kw):
        raise RuntimeError("shadow exploded")
    monkeypatch.setattr(shadow, "shadow_check", boom)
    st = StateStore(tmp_path / "s")
    st.load()
    # returns None (no exception), trading untouched
    assert runner._alpaca_news_shadow(
        st, {"news_candidates": [{"symbol": "AAA"}], "buys": []},
        _inp({"AAA": 94.0}), EARLY) is None


def test_ac4_budget_and_timeout_constants_are_enforced(on, ):
    assert shadow.TOTAL_BUDGET_S == 20.0
    assert 0 < shadow.REQUEST_TIMEOUT_S <= 10.0
    sess = FakeSession([{"news": []}])
    shadow.shadow_check(et_day=DAY, data_dir=None, trading_days=DAYS,
                        candidates=[{"symbol": "AAA"}], session=sess,
                        warn=lambda _l: None)
    # data_dir None -> log write fails inside, but never raises and the
    # HTTP timeout handed to the session is the per-request budget.
    assert sess.calls[0]["timeout"] == shadow.REQUEST_TIMEOUT_S


def test_ac4_expired_budget_makes_no_request(on, tmp_path, monkeypatch):
    monkeypatch.setattr(shadow.time, "monotonic",
                        iter([0.0, 9999.0, 9999.0, 9999.0]).__next__)
    sess = FakeSession([{"news": []}])
    shadow.shadow_check(et_day=DAY, data_dir=tmp_path, trading_days=DAYS,
                        candidates=[{"symbol": "AAA"}], session=sess,
                        warn=lambda _l: None)
    assert sess.calls == []
    row = json.loads((tmp_path / shadow.LOG_FILENAME).read_text())
    assert row["error"] == "total_budget_exceeded"


# --- AC5: flag matrix -----------------------------------------------------
@pytest.mark.parametrize("value", ["0", "off", "no", "false", "", "  "])
def test_ac5_flag_off_makes_no_calls_and_no_file(tmp_path, monkeypatch,
                                                 value):
    monkeypatch.setenv(FLAG, value)
    sess = FakeSession([{"news": []}])
    n = shadow.shadow_check(et_day=DAY, data_dir=tmp_path,
                            trading_days=DAYS,
                            candidates=[{"symbol": "AAA"}], session=sess)
    assert n == 0 and sess.calls == []
    assert not (tmp_path / shadow.LOG_FILENAME).exists()


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "Yes", "on", " ON "])
def test_ac5_flag_on_enables(tmp_path, monkeypatch, value):
    monkeypatch.setenv(FLAG, value)
    sess = FakeSession([{"news": []}])
    assert shadow.shadow_check(et_day=DAY, data_dir=tmp_path,
                               trading_days=DAYS,
                               candidates=[{"symbol": "AAA"}],
                               session=sess, warn=lambda _l: None) == 1
    assert len(sess.calls) == 1
    assert (tmp_path / shadow.LOG_FILENAME).exists()


def test_ac5_default_off_and_nothing_in_repo_enables_it():
    assert shadow.shadow_enabled(override=None) is False
    root = PROJECT_ROOT
    offenders = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix not in (".py", ".sh", ".md",
                                                     ".service", ".timer",
                                                     ".env", ".yml", ".yaml"):
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith("node_modules/") or rel.startswith(".git/"):
            continue
        if rel == ".oc-progress.md":      # scratch progress note, excluded
            continue
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if FLAG not in text:
            continue
        # tests + docs may NAME it; only an ENABLING write is forbidden
        for line in text.splitlines():
            if FLAG not in line or "GAPFADE_ALPACA_NEWS_SHADOW=" not in line:
                continue
            val = line.split("GAPFADE_ALPACA_NEWS_SHADOW=", 1)[1]
            val = val.split()[0].strip("\"'`")
            if val.lower() in ("1", "true", "yes", "on"):
                offenders.append(f"{rel}: {line.strip()[:120]}")
    assert offenders == []


# --- AC6: analyzer --------------------------------------------------------
def _write_jsonl(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _shadow_row(day, sym, n, bought=True):
    return {"et_day": day, "logged_at": "2026-11-04T14:20:00+00:00",
            "symbol": sym, "gap": -0.06, "status": "allow",
            "gfnews_decision": {"decision": "allow", "reason": None},
            "bought": bought, "alpaca_ok": True, "error": None,
            "n_articles": n, "articles": []}


def _closed(day, sym, entry, exit_, qty=100.0):
    return {"symbol": sym, "entry_day": day, "exit_price": exit_,
            "entry_price": entry, "qty": qty, "exit_reason": "target"}


def test_ac6_analyzer_splits_counts_avg_and_win_rate(tmp_path, capsys):
    rows = [
        _shadow_row("2026-11-04", "AAA", 2),   # win  +8%
        _shadow_row("2026-11-05", "BBB", 1),   # loss -4%
        _shadow_row("2026-11-06", "CCC", 0),   # win  +2%
        _shadow_row("2026-11-09", "DDD", 0),   # loss -1%
        _shadow_row("2026-11-09", "EEE", 5, bought=False),  # not bought
    ]
    _write_jsonl(tmp_path / shadow.LOG_FILENAME, rows)
    closed = [
        _closed("2026-11-04", "AAA", 100.0, 108.0),
        _closed("2026-11-05", "BBB", 100.0, 96.0),
        _closed("2026-11-06", "CCC", 100.0, 102.0),
        _closed("2026-11-09", "DDD", 100.0, 99.0),
        _closed("2026-11-09", "ZZZ", 100.0, 105.0),   # no shadow row
    ]
    (tmp_path / "state.json").write_text(json.dumps(
        {"schema": 1, "closed": closed, "positions": {}, "shadows": []}))
    before = sorted(p.name for p in tmp_path.iterdir())
    rc = ana.main(["--state-dir", str(tmp_path), "--cost-bps", "0"])
    assert rc == 0
    out = capsys.readouterr().out
    res = ana.analyze(tmp_path, None, 0.0)
    assert res["matched_bought_trades"] == 4
    assert res["unmatched_real_trades"] == 1
    b = res["buckets"]
    assert b[ana.HAS_NEWS]["count"] == 2
    assert b[ana.HAS_NEWS]["avg_net_return"] == pytest.approx(0.02)
    assert b[ana.HAS_NEWS]["win_rate"] == pytest.approx(0.5)
    assert b[ana.NO_NEWS]["count"] == 2
    # 0.0208 x (1 - 2*27/10000) + -0.0104 x (1 - 2*27/10000)
    assert b[ana.NO_NEWS]["avg_net_return"] == pytest.approx(0.005, abs=1e-6)
    assert b[ana.NO_NEWS]["win_rate"] == pytest.approx(0.5)
    assert "n_articles>0" in out and "n_articles==0" in out
    # read-only: no file written, state.json unchanged
    assert sorted(p.name for p in tmp_path.iterdir()) == before
