"""Call-site tests for the free-tier Alpaca data plan (mocks only)."""
from __future__ import annotations

import importlib.util
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
EXP = ROOT / "experiments"
for _p in (str(SRC), str(EXP), str(EXP / "strat_023"), str(EXP / "strat_026_shadow")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import data.alpaca_data_plan as p  # noqa: E402
import _alpaca_data_plan_swing as copy_plan  # noqa: E402


class Resp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload or {}

    def json(self):
        return self._payload


class Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append({"url": url, "params": params})
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ALPACA_DATA_PLAN", raising=False)
    monkeypatch.delenv("ALPACA_DATA_MAX_CALLS_PER_MIN", raising=False)
    for mod in (p, copy_plan):
        mod.reset_limiter()
        mod.reset_counter()
    yield
    for mod in (p, copy_plan):
        mod.reset_limiter()
        mod.reset_counter()


@pytest.fixture
def basic(monkeypatch):
    monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")


@pytest.fixture(autouse=True)
def _fresh_plan_plus(monkeypatch):
    """Tests that load a runner with importlib get a FRESH plan module
    aliased as `_alpaca_data_plan_swing`; bind it to plus by default so the
    autouse env cleanup above cannot leak a basic plan into them."""
    yield
    sys.modules.pop("_alpaca_data_plan_swing", None)


@pytest.fixture
def no_sleep(monkeypatch):
    sleeps = []
    # Capture this file's TWO plan-module objects AND the freshly loaded copy
    # each runner imports, so a real sleep is never taken.
    old = time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s) or None)
    for mod in (p, copy_plan):
        monkeypatch.setattr(mod.time, "sleep", lambda s: sleeps.append(s))
    return sleeps


def _load(path, name):
    sys.modules.pop("_alpaca_data_plan_swing", None)
    spec = importlib.util.spec_from_file_location(name, path)  # fresh plan copy
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- copy
def test_swing_copy_is_byte_identical():
    assert (ROOT / "experiments/_alpaca_data_plan_swing.py").read_bytes() == (
        SRC / "data/alpaca_data_plan.py").read_bytes()


# ---------------------------------------------------------------- swing
def _swing_runner():
    sys.modules.pop("signals", None)
    return _load(EXP / "swing_paper/runner.py", "swing_runner_sites")


NOW = datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc)


def _swing_client(mod, session):
    api = mod.AlpacaPaper.__new__(mod.AlpacaPaper)
    api.key, api.secret, api.dry_run = "k", "s", True
    api.session = session
    return api


@pytest.mark.parametrize("plan_env,expect_feed", [(None, False), ("basic", True)])
def test_swing_runner_daily_bars(monkeypatch, no_sleep, plan_env, expect_feed):
    if plan_env:
        monkeypatch.setenv("ALPACA_DATA_PLAN", plan_env)
    mod = _swing_runner()
    sess = Session([Resp(200, {"bars": [{"t": "x", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}]})])
    api = _swing_client(mod, sess)
    assert api.daily_bars("AAPL", NOW) is not None
    assert len(sess.calls) == 1
    params = sess.calls[0]["params"]
    assert params["timeframe"] == "1Day"
    assert params["adjustment"] == "split"
    if expect_feed:
        assert params["feed"] == "sip"
        end = datetime.fromisoformat(params["end"])
        assert end <= NOW - timedelta(minutes=16)
    else:
        assert "feed" not in params
        assert params["end"] == NOW.isoformat()
    assert no_sleep == []


def _swing_429_then_200(monkeypatch, mod, api, calls=1):
    sess = api.session
    api.daily_bars("AAPL", NOW)
    return sess.calls


def test_swing_runner_429_then_200_basic(monkeypatch, basic, no_sleep):
    mod = _swing_runner()
    sess = Session([Resp(429), Resp(200, {"bars": [{"t": "x"}]})])
    api = _swing_client(mod, sess)
    df = api.daily_bars("AAPL", NOW)
    assert df is not None and len(sess.calls) == 2
    assert no_sleep  # bounded backoff used the sleeper


def test_swing_runner_429_exhausted_basic(monkeypatch, basic, no_sleep):
    mod = _swing_runner()
    p.reset_counter()
    sess = Session([Resp(429)] * 8)
    api = _swing_client(mod, sess)
    assert api.daily_bars("AAPL", NOW) is None  # today's non-200 path
    assert len(sess.calls) == 5  # 1 + 4 bounded retries


def test_swing_runner_plus_429_no_retry(monkeypatch, no_sleep):
    """Plus mode: EXACTLY one request (no retry, no limiter pacing) and a
    429 surfaces as today's None with params identical to main."""
    mod = _swing_runner()
    sess = Session([Resp(429)] * 8)
    api = _swing_client(mod, sess)
    assert api.daily_bars("AAPL", NOW) is None
    assert len(sess.calls) == 1
    assert sess.calls[0]["params"]["end"] == NOW.isoformat()
    assert sess.calls[0]["params"]["adjustment"] == "split"
    assert "feed" not in sess.calls[0]["params"]
    assert no_sleep == []


def test_swing_runner_basic_retry_acquires_and_counts_per_attempt(
        monkeypatch, basic, no_sleep):
    """Basic mode: every attempt (first + retries) goes through the limiter
    and the counter exactly once."""
    mod = _swing_runner()
    plan = sys.modules["_alpaca_data_plan_swing"]
    acq, notes = [], []
    monkeypatch.setattr(plan, "acquire", lambda: acq.append(1))
    monkeypatch.setattr(plan, "note_call", lambda n=1: notes.append(n))
    sess = Session([Resp(429), Resp(429), Resp(200, {"bars": [
        {"t": "x", "o": 1, "h": 1, "l": 1, "c": 5, "v": 100}]})])
    api = _swing_client(mod, sess)
    assert api.daily_bars("AAPL", NOW) is not None
    assert len(sess.calls) == 3 and len(acq) == 3 and len(notes) == 3


# ---------------------------------------------------------------- strat 023 / 026
def _run_rest_fetch(mod, fetch, session_kw):
    sess = Session([Resp(200, {"bars": {"AAPL": [{"t": "x", "o": 1, "h": 1,
                                                 "l": 1, "c": 5, "v": 100}]},
                              "next_page_token": None})])
    import requests
    class Ctx:
        def __enter__(self):
            return sess
        def __exit__(self, *a):
            return False
    orig = requests.Session
    requests.Session = lambda *a, **k: Ctx()
    try:
        if session_kw:
            fetch("AAPL", "k", "s", session=sess)
        else:
            fetch("AAPL", "k", "s")
    finally:
        requests.Session = orig
    return sess


@pytest.mark.parametrize("name,path,uses_session", [
    ("s023", EXP / "strat_023/shadow_runner.py", False),
    ("s026", EXP / "strat_026_shadow/shadow_runner.py", True),
])
@pytest.mark.parametrize("plan_env,expect_feed", [(None, False), ("basic", True)])
def test_rest_fetch_params(monkeypatch, no_sleep, name, path, uses_session,
                           plan_env, expect_feed):
    if plan_env:
        monkeypatch.setenv("ALPACA_DATA_PLAN", plan_env)
    mod = _load(path, f"rest_{name}_sites")
    sess = _run_rest_fetch(mod, mod.fetch_bars, uses_session)
    assert len(sess.calls) == 1
    params = sess.calls[0]["params"]
    assert params["adjustment"] == "raw"
    assert params["symbols"] == "AAPL"
    if expect_feed:
        assert params["feed"] == "sip"
    else:
        assert "feed" not in params
    assert no_sleep == []


@pytest.mark.parametrize("name,path,uses_session", [
    ("s023", EXP / "strat_023/shadow_runner.py", False),
    ("s026", EXP / "strat_026_shadow/shadow_runner.py", True),
])
def test_rest_fetch_basic_429_then_200(monkeypatch, basic, no_sleep,
                                       name, path, uses_session):
    mod = _load(path, f"rest_{name}_429")
    import requests
    sess = Session([Resp(429), Resp(200, {"bars": {"AAPL": [{"t": "x", "o": 1,
                "h": 1, "l": 1, "c": 5, "v": 100}]}, "next_page_token": None})])
    class Ctx:
        def __enter__(self): return sess
        def __exit__(self, *a): return False
    orig = requests.Session
    requests.Session = lambda *a, **k: Ctx()
    try:
        if uses_session:
            df = mod.fetch_bars("AAPL", "k", "s", session=sess)
        else:
            df = mod.fetch_bars("AAPL", "k", "s")
    finally:
        requests.Session = orig
    assert df is not None
    assert len(sess.calls) == 2


@pytest.mark.parametrize("name,path,uses_session", [
    ("s023", EXP / "strat_023/shadow_runner.py", False),
    ("s026", EXP / "strat_026_shadow/shadow_runner.py", True),
])
def test_rest_fetch_plus_429_single_call_then_20s_sleep(
        monkeypatch, no_sleep, name, path, uses_session):
    """Plus mode keeps MAIN's behaviour: one call per attempt, a 20 s sleep
    on 429 and the loop continues; the params carry no feed."""
    mod = _load(path, f"rest_{name}_plus429")
    mod.LOOKBACK_DAYS = getattr(mod, "LOOKBACK_DAYS", 30)
    ok = Resp(200, {"bars": {"AAPL": [{"t": "x", "o": 1, "h": 1, "l": 1,
                                      "c": 5, "v": 100}]},
                    "next_page_token": None})
    sess = Session([Resp(429), ok])
    import requests
    class Ctx:
        def __enter__(self): return sess
        def __exit__(self, *a): return False
    orig = requests.Session
    requests.Session = lambda *a, **k: Ctx()
    try:
        df = mod.fetch_bars("AAPL", "k", "s", session=sess) if uses_session \
            else mod.fetch_bars("AAPL", "k", "s")
    finally:
        requests.Session = orig
    assert df is not None and df["c"].iloc[0] == 5
    assert len(sess.calls) == 2  # no retry inside a single attempt
    # main's 20 s pause was used (the retry backoff is scaled, < 20)
    assert 20 in list(no_sleep)
    assert "feed" not in sess.calls[0]["params"]


# ---------------------------------------------------------------- main bot
def test_historical_pipeline_retry_wrap_basic(monkeypatch):
    """Basic mode: a 429 from the client is retried via call_with_retry,
    then re-raised into the existing except (returns None)."""
    import data.historical_pipeline as hp
    monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")
    import data.alpaca_data_plan as plan
    sleeps = []
    monkeypatch.setattr(plan.time, "sleep", lambda s: sleeps.append(s))
    calls = []

    class Err(Exception):
        status_code = 429

    class Client:
        def get_stock_bars(self, request):
            calls.append(request)
            raise Err("rate limited")

    pipe = hp.HistoricalDataPipeline.__new__(hp.HistoricalDataPipeline)
    pipe.alpaca_client = Client()
    pipe.default_lookback_days = 30
    assert pipe.fetch_daily_ohlcv_alpaca("AAPL") is None
    assert len(calls) == 5  # 1 + 4 bounded retries
    assert sleeps


def test_summary_line_format(monkeypatch):
    p.note_call(3)
    line = p.summary_line("strat023")
    assert line.startswith("data_requests label=strat023 plan=")
    assert "calls=3" in line and "peak_per_min=" in line
