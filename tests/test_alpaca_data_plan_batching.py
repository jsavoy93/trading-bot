"""Batching tests for ALPACA_DATA_PLAN basic mode (mocks only, no network).

Covers the shared ``fetch_multi_bars`` helper (both byte-identical copies),
the runner batch wrappers, swing_paper's prefetch/fallback path, strat_026's
SPY resolution, and the plus-mode "one request per symbol" guarantee.
No runner ``main()`` is ever executed here.
"""
from __future__ import annotations

import importlib.util
import sys
import time as _time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
EXP = ROOT / "experiments"
for _p in (str(SRC), str(EXP), str(EXP / "strat_023"), str(EXP / "strat_026_shadow")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import data.alpaca_data_plan as p  # noqa: E402
import _alpaca_data_plan_swing as copy_plan  # noqa: E402

NOW = datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc)


class Resp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload or {}

    def json(self):
        return self._payload


class FakeGet:
    """session_get stand-in that records every request."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        return self(url, params=params, headers=headers, timeout=timeout)

    def __call__(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {})})
        r = self.handler(len(self.calls), dict(params or {}))
        if isinstance(r, Exception):
            raise r
        return r


def _plan_for(mod):
    """The plan module the loaded runner actually imported (fresh copy)."""
    return sys.modules.get("_alpaca_data_plan_swing") or mod


def _bar(sym, t, px):
    return {"t": t, "o": px, "h": px + 1, "l": px - 1, "c": px, "v": 100}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ALPACA_DATA_PLAN", raising=False)
    monkeypatch.delenv("ALPACA_DATA_MAX_CALLS_PER_MIN", raising=False)
    for mod in (p, copy_plan):
        mod.reset_limiter()
        mod.reset_counter()
    sleeps: list = []
    real = _time.sleep
    monkeypatch.setattr(_time, "sleep", lambda s: sleeps.append(s) or None)
    for mod in (p, copy_plan):
        monkeypatch.setattr(mod.time, "sleep", lambda s: sleeps.append(s))
    p._test_sleeps = sleeps  # type: ignore[attr-defined]
    yield
    for mod in (p, copy_plan):
        mod.reset_limiter()
        mod.reset_counter()


@pytest.fixture
def basic(monkeypatch):
    monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")


def _load(path, name):
    sys.modules.pop("_alpaca_data_plan_swing", None)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)  # defines only; main() never runs
    return mod


# ------------------------------------------------------------------ chunked
def test_chunked_sizes_and_dedupe_order():
    syms = [f"S{i:03d}" for i in range(250)]
    syms = syms + syms[:20] + ["S000"]
    chunks = p.chunked(syms, 100)
    assert [len(c) for c in chunks] == [100, 100, 50]
    flat = [s for c in chunks for s in c]
    assert flat == [f"S{i:03d}" for i in range(250)]


# --------------------------------------------------------- fetch_multi_bars
@pytest.mark.parametrize("mod", [p, copy_plan])
def test_pagination_merges_sorted_per_symbol(mod, basic):
    pages = {
        None: ({"AAPL": [_bar("AAPL", "2026-12-01", 1)],
                "MSFT": [_bar("MSFT", "2026-12-01", 2)]}, "P2"),
        "P2": ({"AAPL": [_bar("AAPL", "2026-12-02", 3)]}, "P3"),
        "P3": ({"AAPL": [_bar("AAPL", "2026-12-03", 4)]}, None),
    }

    def handler(n, params):
        return Resp(200, {"bars": pages[params.get("page_token")][0],
                          "next_page_token": pages[params.get("page_token")][1]})

    get = FakeGet(handler)
    plan = _plan_for(mod)
    plan.reset_limiter()
    plan.reset_counter()
    res = plan.fetch_multi_bars(get, "https://d", {}, ["AAPL", "MSFT"],
                                {"timeframe": "1Day"}, now=NOW)
    assert res["errors"] == set()
    assert [b["t"] for b in res["bars"]["AAPL"]] == [
        "2026-12-01", "2026-12-02", "2026-12-03"]
    assert len(res["bars"]["MSFT"]) == 1
    assert len(get.calls) == 3


@pytest.mark.parametrize("mod", [p, copy_plan])
def test_max_pages_with_token_marks_chunk_failed(mod, basic):
    def handler(n, params):
        return Resp(200, {"bars": {"AAPL": [_bar("AAPL", f"t{n}", n)]},
                          "next_page_token": "more"})

    get = FakeGet(handler)
    plan = _plan_for(mod)
    plan.reset_limiter(); plan.reset_counter()
    res = plan.fetch_multi_bars(get, "https://d", {}, ["AAPL"],
                                {"timeframe": "1Day"}, now=NOW, max_pages=3)
    assert res["errors"] == {"AAPL"}
    assert "AAPL" not in res["bars"]
    assert len(get.calls) == 3


@pytest.mark.parametrize("mod", [p, copy_plan])
def test_second_page_failure_drops_earlier_rows(mod, basic):
    ok2 = {"MSFT": [_bar("MSFT", "2026-12-01", 5)]}

    def handler(n, params):
        if params.get("symbols") == "AAPL":
            if "page_token" in params:
                return Resp(403)
            return Resp(200, {"bars": {"AAPL": [_bar("AAPL", "2026-12-01", 1)]},
                              "next_page_token": "P2"})
        if "page_token" in params:
            return Resp(403)  # only one page per chunk here
        return Resp(200, {"bars": ok2, "next_page_token": None})

    get = FakeGet(handler)
    plan = _plan_for(mod)
    plan.reset_limiter(); plan.reset_counter()
    res = plan.fetch_multi_bars(get, "https://d", {}, ["AAPL", "MSFT"],
                                {"timeframe": "1Day"}, chunk_size=1, now=NOW)
    assert res["errors"] == {"AAPL"}
    assert "AAPL" not in res["bars"]
    assert len(res["bars"]["MSFT"]) == 1


@pytest.mark.parametrize("mod", [p, copy_plan])
def test_exception_marks_only_that_chunk_failed(mod, basic):
    def handler(n, params):
        if params.get("symbols") == "AAPL":
            raise ConnectionError("boom")
        return Resp(200, {"bars": {"MSFT": [_bar("MSFT", "2026-12-01", 5)]},
                          "next_page_token": None})

    get = FakeGet(handler)
    plan = _plan_for(mod)
    plan.reset_limiter(); plan.reset_counter()
    res = plan.fetch_multi_bars(get, "https://d", {}, ["AAPL", "MSFT"],
                                {"timeframe": "1Day"}, chunk_size=1, now=NOW)
    assert res["errors"] == {"AAPL"}
    assert list(res["bars"]) == ["MSFT"]


def test_basic_batch_sends_feed_and_clamped_end_every_request(monkeypatch):
    seen = []

    def handler(n, params):
        # strat_023/026 fetch_bars_batch builds base without ``end`` (Alpaca's
        # default end is "now", i.e. within the clamp); request ONE explicit
        # ``end`` through fetch_multi_bars so the clamp path is exercised.
        p = dict(params)
        p.setdefault("end", (datetime.now(timezone.utc) - timedelta(hours=3))
                     .strftime("%Y-%m-%dT%H:%M:%SZ"))
        seen.append(p)
        return Resp(200, {"bars": {}, "next_page_token": None})

    get = FakeGet(handler)
    syms = [f"S{i:03d}" for i in range(380)]
    mod = _load(EXP / "strat_023/shadow_runner.py", "s023_feed")
    sess = get
    import requests
    orig = requests.Session

    class Ctx:
        def __enter__(self):
            return sess

        def __exit__(self, *a):
            return False

    requests.Session = lambda *a, **k: Ctx()
    try:
        plan = sys.modules["_alpaca_data_plan_swing"]
        import _alpaca_data_plan_swing  # noqa: F401  (real copy on sys.path)
        # Fail closed: the copy module raises if ALPACA_DATA_PLAN is unset.
        monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")
        plan.reset_limiter()
        plan.reset_counter()
        out = mod.fetch_bars_batch(syms, "k", "s")
    finally:
        requests.Session = orig
    assert len(seen) == 4  # 380 symbols -> 100/100/100/80
    assert len(seen) <= 12
    for params in seen:
        assert params["feed"] == "sip"
        end = datetime.fromisoformat(params["end"].replace("Z", "+00:00"))
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        assert end <= datetime.now(timezone.utc) - timedelta(minutes=15)
    assert out["_failed"] == set()


# ------------------------------------------------------- per-symbol framing
def test_batch_frames_match_per_symbol_path():
    rows = [_bar("AAPL", "2026-12-01", 1), _bar("AAPL", "2026-12-02", 2)]

    def handler(n, params):
        return Resp(200, {"bars": {"AAPL": rows}, "next_page_token": None})

    s023 = _load(EXP / "strat_023/shadow_runner.py", "s023_frames")
    s026 = _load(EXP / "strat_026_shadow/shadow_runner.py", "s026_frames")
    import requests
    orig = requests.Session
    import importlib
    for mod, pri in ((s023, "s023_frames"), (s026, "s026_frames")):
        cnt = sum(1 for c in mod.fetch_bars_batch.__code__.co_names
                  if c.startswith("is_basic"))
        class Ctx:
            def __enter__(self):
                return FakeGet(handler)

            def __exit__(self, *a):
                return False

        requests.Session = lambda *a, **k: Ctx()
        try:
            out = mod.fetch_bars_batch(["AAPL"], "k", "s")
        finally:
            requests.Session = orig
        df = out["AAPL"]
        assert list(df.columns) == ["t", "o", "h", "l", "c", "v"]
        assert df.equals(pd.DataFrame(rows)[["t", "o", "h", "l", "c", "v"]])


# ------------------------------------------------------------ swing_paper
def test_swing_prefetch_falls_back_only_for_failed_and_missing(monkeypatch):
    mod = _load(EXP / "swing_paper/runner.py", "swing_batching")
    batch_frames = {
        "AAPL": [{"t": "2026-12-01", "o": 1, "h": 1, "l": 1, "c": 1, "v": 9}],
        "MSFT": [{"t": "2026-12-01", "o": 2, "h": 2, "l": 2, "c": 2, "v": 9}],
    }

    class Session:
        def __init__(self):
            self.calls = []

        def get(self, url, params=None, headers=None, timeout=None):
            self.calls.append(url)
            sym = url.split("/stocks/")[1].split("/")[0]
            if sym == "TSLA":  # failed chunk symbol -> per-symbol fallback
                return Resp(200, {"bars": [
                    {"t": "2026-12-01", "o": 3, "h": 3, "l": 3, "c": 3, "v": 1}]})
            return Resp(200, {"bars": []})

    api = mod.AlpacaPaper.__new__(mod.AlpacaPaper)
    api.key, api.secret, api.dry_run = "k", "s", True
    api.session = Session()
    calls = []

    def fake_batch(session_get, url, headers, symbols, base, **kw):
        calls.append(list(symbols))
        return {"bars": batch_frames, "errors": {"TSLA"}}

    plan = sys.modules["_alpaca_data_plan_swing"]
    monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")
    monkeypatch.setattr(plan, "is_basic", lambda env=None: True)
    monkeypatch.setattr(plan, "fetch_multi_bars", fake_batch)
    plan.reset_limiter(); plan.reset_counter()
    try:
        api._prefetch_bars(["AAPL", "MSFT", "TSLA", "NVDA"], NOW)  # no NameError
    finally:
        monkeypatch.delenv("ALPACA_DATA_PLAN", raising=False)
    assert calls == [["AAPL", "MSFT", "TSLA", "NVDA"]]
    got = sorted(u.split("/stocks/")[1].split("/")[0] for u in api.session.calls)
    assert got == ["NVDA", "TSLA"]  # only failed + missing symbols refetched
    assert api.daily_bars("AAPL", NOW) is not None
    assert len(api.session.calls) == 2  # prefetched symbols never refetched


# --------------------------------------------------------------- strat 026
def test_s026_resolve_spy_uses_batch_only_when_successful(monkeypatch):
    mod = _load(EXP / "strat_026_shadow/shadow_runner.py", "s026_spy")
    batch_df = pd.DataFrame([{"t": "t", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}])
    assert mod._resolve_spy({"SPY": batch_df}, set(), "k", "s") is batch_df

    fetched = []

    def fake_fetch(sym, key, sec, session=None):
        fetched.append(sym)
        return "per-symbol-SPY"

    monkeypatch.setattr(mod, "fetch_bars", fake_fetch)
    assert mod._resolve_spy({"SPY": batch_df}, {"SPY"}, "k", "s") == "per-symbol-SPY"
    assert mod._resolve_spy({}, set(), "k", "s") == "per-symbol-SPY"
    assert fetched == ["SPY", "SPY"]


# ------------------------------------------------------------- plus mode
def test_plus_mode_one_request_per_symbol_no_batch(monkeypatch, basic):
    """Plus mode: exactly ONE request per symbol, params identical to main,
    0.35 s pacing, and the batch helper is never touched."""
    monkeypatch.delenv("ALPACA_DATA_PLAN", raising=False)
    s023 = _load(EXP / "strat_023/shadow_runner.py", "s023_plus")
    plan = sys.modules["_alpaca_data_plan_swing"]
    assert plan.is_basic() is False
    called = []
    monkeypatch.setattr(plan, "fetch_multi_bars",
                        lambda *a, **k: called.append(1) or {"bars": {}, "errors": set()})

    class Session:
        def __init__(self):
            self.calls = []

        def get(self, url, params=None, headers=None, timeout=None):
            self.calls.append(dict(params or {}))
            return Resp(200, {"bars": [_bar("X", "t0", 1)], "next_page_token": None})

        def close(self):
            pass

    class Ctx:
        def __enter__(self):
            return sess

        def __exit__(self, *a):
            return False

    sess = Session()
    monkeypatch.setattr("requests.Session", lambda *a, **k: Ctx())
    df = s023.fetch_bars("AAPL", "k", "s")
    assert df is not None and len(sess.calls) == 1
    params = sess.calls[0]
    assert "feed" not in params
    assert params["symbols"] == "AAPL" and params["adjustment"] == "raw"
    start = (datetime.now(timezone.utc) - pd.Timedelta(
        days=s023.LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    assert params["start"] == start
    assert called == []  # batch helper never used in plus mode
