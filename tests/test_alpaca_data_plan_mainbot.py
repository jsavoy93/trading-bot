"""ALPACA-DATA-PLAN basic mode in the main bot: SDK prefetch batching.

Proves: prefetch_bars_sdk chunking/fail-closed/429 retries; SmartTradingBot
prefetch makes 1 daily + 1 hourly request for 30 symbols and the consumers
then return DataFrames identical to the plus per-symbol path with zero
further requests; failed chunks fall back per-symbol; plus mode makes zero
prefetch requests and one request per symbol (unchanged).
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import data.alpaca_data_plan as plan  # noqa: E402
import data.alpaca_sdk_prefetch as pf  # noqa: E402
from core.smart_bot import SmartTradingBot  # noqa: E402

NOW = datetime.now(timezone.utc)


class _429(Exception):
    status_code = 429


def _bar(ts, px):
    return SimpleNamespace(timestamp=ts, open=px, high=px + 1, low=px - 1,
                          close=px, volume=1000)


def _bars_for(n, hours=False):
    step = timedelta(hours=1) if hours else timedelta(days=1)
    return [_bar(NOW - step * (n - i), 10 + i * 0.1) for i in range(n)]


class FakeDataClient:
    """get_stock_bars stand-in that records every call."""

    def __init__(self, daily, hourly, fail_symbols=(), fail_first=0):
        self.daily, self.hourly = daily, hourly
        self.fail_symbols = set(fail_symbols)
        self.fail_first = fail_first
        self.calls = []

    def get_stock_bars(self, request):
        syms = list(request.symbol_or_symbols)
        self.calls.append(syms)
        if self.fail_first and len(self.calls) <= self.fail_first:
            raise _429("slow down")
        # fail_symbols models a failing (chunked) request: any chunk whose
        # batch contains one of those symbols fails, like the SDK does.
        if self.fail_symbols and len(syms) > 1 and any(
                s in self.fail_symbols for s in syms):
            raise RuntimeError("boom")
        tf = str(getattr(request, "timeframe", ""))
        src = self.hourly if "hour" in tf.lower() else self.daily
        return SimpleNamespace(data={s: src.get(s, []) for s in syms})


def _bot(client):
    bot = SmartTradingBot.__new__(SmartTradingBot)
    bot.data_client = client
    bot.db = None
    bot._prefetched_daily = {}
    bot._prefetched_hourly = {}
    bot._prefetch_ttl = 120.0
    bot._market_data_cache = {}
    bot._market_data_cache_ttl = 30
    bot._cycle_start_time = None
    bot._last_market_data_outcome = None
    bot._last_market_data_cache_decision = None
    return bot


SYMS = [f"S{i:02d}" for i in range(30)]
DAILY = {s: _bars_for(5) for s in SYMS + ["SPY"]}
HOURLY = {s: _bars_for(30, hours=True) for s in SYMS + ["SPY"]}


def _req(chunk):
    return SimpleNamespace(symbol_or_symbols=list(chunk), timeframe="day")


def test_prefetch_chunking_fail_closed_and_absent():
    syms = [f"X{i}" for i in range(250)]
    fake = FakeDataClient({s: _bars_for(2) for s in syms}, {},
                          fail_symbols={"X100"})
    res = pf.prefetch_bars_sdk(fake.get_stock_bars, _req, syms)
    assert len(fake.calls) == 3
    assert res["errors"] == {f"X{i}" for i in range(100, 200)}
    assert all(c not in res["bars"] for c in res["errors"])
    assert len(res["bars"]) == 150
    # absent symbol in an OK chunk => []
    res2 = pf.prefetch_bars_sdk(
        FakeDataClient({}, {}).get_stock_bars, _req, ["A", "B"])
    assert res2 == {"bars": {"A": [], "B": []}, "errors": set()}


def test_prefetch_429_retried_and_paced(monkeypatch):
    sleeps = []
    import time as _t
    monkeypatch.setattr(_t, "sleep", lambda s: sleeps.append(s))
    fake = FakeDataClient({}, {}, fail_first=2)
    res = pf.prefetch_bars_sdk(fake.get_stock_bars, _req, ["A", "B"])
    assert len(fake.calls) == 3
    assert res["errors"] == set()
    assert sleeps, "429 retries must sleep (paced)"


def _plus_per_symbol_frames(monkeypatch):
    monkeypatch.delenv(plan.PLAN_ENV, raising=False)
    bot = _bot(FakeDataClient(DAILY, HOURLY))
    return ([bot.get_market_data(s) for s in SYMS],
            [bot.get_hourly_market_data(s, 120) for s in SYMS])


def test_basic_prefetch_consumers_identical(monkeypatch):
    ref_daily, ref_hourly = _plus_per_symbol_frames(monkeypatch)

    monkeypatch.setenv(plan.PLAN_ENV, "basic")
    fake = FakeDataClient(DAILY, HOURLY)
    bot = _bot(fake)
    bot._prefetch_cycle_bars(SYMS)
    assert len(fake.calls) == 2
    fake.calls.clear()
    daily = [bot.get_market_data(s) for s in SYMS]
    hourly = [bot.get_hourly_market_data(s, 120) for s in SYMS]
    assert fake.calls == [], "consumers must not hit the API after prefetch"
    for got, ref in zip(daily, ref_daily):
        pd.testing.assert_frame_equal(got, ref)
    for got, ref in zip(hourly, ref_hourly):
        pd.testing.assert_frame_equal(got, ref)


def test_basic_failed_chunk_falls_back(monkeypatch):
    monkeypatch.setenv(plan.PLAN_ENV, "basic")
    fake = FakeDataClient(DAILY, HOURLY, fail_symbols={"S05"})
    bot = _bot(fake)
    bot._prefetch_cycle_bars(SYMS)
    assert len(fake.calls) == 2  # single chunk (31 syms) fails for both frames
    fake.calls.clear()
    assert bot.get_hourly_market_data("S05", 120) is not None
    assert len(fake.calls) == 1
    fake.calls.clear()
    bot._cycle_start_time = None
    bot._market_data_cache.clear()
    assert bot.get_market_data("S05") is not None
    assert len(fake.calls) == 1
    fake.calls.clear()
    # S07 was in the failed chunk, so it is absent from the prefetch store
    # and correctly falls back to one request per consumer.
    assert bot.get_market_data("S07") is not None
    assert bot.get_hourly_market_data("S07", 120) is not None
    assert len(fake.calls) == 2


def test_plus_mode_unchanged(monkeypatch):
    monkeypatch.delenv(plan.PLAN_ENV, raising=False)
    fake = FakeDataClient(DAILY, HOURLY)
    bot = _bot(fake)
    bot._prefetch_cycle_bars(SYMS)
    assert fake.calls == []
    for s in SYMS[:3]:
        assert bot.get_market_data(s) is not None
    assert fake.calls == [[s] for s in SYMS[:3]]
