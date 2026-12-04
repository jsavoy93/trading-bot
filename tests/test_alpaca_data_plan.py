"""Tests for the shared ALPACA_DATA_PLAN helper module."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import data.alpaca_data_plan as p  # noqa: E402


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ALPACA_DATA_PLAN", raising=False)
    monkeypatch.delenv("ALPACA_DATA_MAX_CALLS_PER_MIN", raising=False)
    p.reset_limiter()
    p.reset_counter()
    yield
    p.reset_limiter()
    p.reset_counter()


def test_plan_default_is_plus():
    assert p.resolve_plan() == "plus"
    assert p.is_basic() is False


def test_plan_basic(monkeypatch):
    monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")
    assert p.is_basic() is True


@pytest.mark.parametrize("value", ["", " ", "free", "PLUS2", "1"])
def test_plan_invalid_fails_closed(value):
    with pytest.raises(p.AlpacaDataPlanError):
        p.resolve_plan({p.PLAN_ENV: value})


def test_clamp_end_plus_unchanged():
    end = datetime.now()
    assert p.clamp_end(end) is end


def test_clamp_end_basic_aware(monkeypatch):
    monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")
    end = datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)
    now = datetime(2026, 1, 5, 15, 5, tzinfo=timezone.utc)
    out = p.clamp_end(end, now=now)
    assert out == now - timedelta(minutes=16)


def test_clamp_end_basic_naive_keeps_naive(monkeypatch):
    monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")
    end = datetime(2026, 1, 5, 15, 0)
    now = datetime(2026, 1, 5, 15, 5)
    out = p.clamp_end(end, now=now)
    assert out == now - timedelta(minutes=16)
    assert out.tzinfo is None


def test_clamp_end_already_old_unchanged(monkeypatch):
    monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")
    end = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 1, 5, 15, 5, tzinfo=timezone.utc)
    assert p.clamp_end(end, now=now) == end


def test_clamp_end_iso_string(monkeypatch):
    monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")
    now = datetime(2026, 1, 5, 15, 5, tzinfo=timezone.utc)
    out = p.clamp_end("2026-01-05T15:00:00Z", now=now)
    assert out.startswith("2026-01-05T14:49")


def test_feed_kwargs_per_mode(monkeypatch):
    assert p.bars_kwargs() == {} and p.quote_kwargs() == {}
    assert p.bars_params({"a": 1}) == {"a": 1}
    assert p.clamp_end("x") == "x"
    monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")
    assert p.bars_kwargs() == {"feed": "sip"}
    assert p.quote_kwargs() == {"feed": "delayed_sip"}


def test_bars_params_basic_clamps_and_adds_feed(monkeypatch):
    monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")
    end = datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)
    now = datetime(2026, 1, 5, 15, 5, tzinfo=timezone.utc)
    params = {"timeframe": "1Day", "start": "x", "end": end}
    out = p.bars_params(params, now=now)
    assert out is not params and params == {"timeframe": "1Day", "start": "x", "end": end}
    assert out["feed"] == "sip"
    assert out["end"] == now - timedelta(minutes=16)


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_limiter_never_exceeds_window():
    c = _Clock()
    lim = p.RateLimiter(3, clock=c, sleeper=c.sleep)
    for _ in range(10):
        lim.acquire()
    # 10 calls at 3/min => finished no earlier than 3 windows (180s)
    assert c.t >= 180


def test_limiter_noop_in_plus(monkeypatch):
    assert p.requests_per_min_limit() is None
    c = _Clock()
    lim = p.RateLimiter(None, clock=c, sleeper=c.sleep)
    for _ in range(1000):
        lim.acquire()
    assert c.t == 0


def test_limiter_default_basic(monkeypatch):
    monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")
    assert p.requests_per_min_limit() == 180
    monkeypatch.setenv("ALPACA_DATA_MAX_CALLS_PER_MIN", "18")
    assert p.requests_per_min_limit() == 18


def test_counter_and_summary(monkeypatch):
    monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")
    p.note_call(3)
    line = p.summary_line("cycle")
    assert line == "data_requests label=cycle plan=basic calls=3 peak_per_min=3"
    p.reset_counter()


def test_retry_429_then_success():
    sleeps = []
    calls = {"n": 0}

    class R:
        status_code = 429
        headers = {"Retry-After": "2"}

    def fn():
        calls["n"] += 1
        return R() if calls["n"] < 3 else type("OK", (), {"status_code": 200})()

    r = p.call_with_retry(fn, is_rate_limited=lambda x: x.status_code == 429,
                          headers_of=lambda x: x.headers, sleeper=sleeps.append)
    assert r.status_code == 200 and calls["n"] == 3
    assert sleeps == [2, 2]  # Retry-After honoured


def test_retry_429_exhausted_returns_last():
    def fn():
        return type("R", (), {"status_code": 429, "headers": {}})()

    r = p.call_with_retry(fn, is_rate_limited=lambda x: x.status_code == 429,
                          headers_of=lambda x: x.headers,
                          sleeper=lambda s: None, max_retries=2)
    assert r.status_code == 429


def test_retry_429_raises_when_caller_would():
    def fn():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        p.call_with_retry(fn, is_rate_limited=lambda x: False)
