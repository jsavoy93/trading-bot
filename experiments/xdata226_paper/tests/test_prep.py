"""Tests for the XDATA-226 pre-market prep cache and the fast open-entries path.

Zero network (same autouse socket guard as test_runner).  All broker IO goes
through the in-memory ``Broker`` from test_runner, extended here with the
routes the prep pass uses (``/v2/assets`` list and multi-symbol bars).
"""

from __future__ import annotations

import datetime as dt

import pytest

from experiments.xdata226_paper import prep, runner, state, universes
from experiments.xdata226_paper.tests import test_runner as TR

TODAY = dt.date(2026, 12, 18)          # Friday; t-1 = 2026-12-17 (Thursday)
T1 = "2026-12-17"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import socket

    def _blocked(*args, **kwargs):
        raise AssertionError("network access attempted in a unit test")

    monkeypatch.setattr(socket, "socket", _blocked)
    monkeypatch.setattr(socket, "connect", _blocked, raising=False)


class PrepBroker(TR.Broker):
    """Broker + the two batched routes prep uses (assets list, multi bars)."""

    def __init__(self, **kw):
        listed = bool(kw.pop("assets_listed", True))
        super().__init__(**kw)
        self.assets_listed = listed
        self.snapshot_calls = 0
        self.bar_calls = 0
        self.page_limit = kw.get("page_limit")

    def _handle(self, method, url, params, body):
        path = url.split("paper-api.alpaca.markets")[-1]
        if url.startswith("https://data.alpaca.markets"):
            path = url.split("data.alpaca.markets")[-1]
        if method == "GET" and path == "/v2/assets":
            if not self.assets_listed:
                return 500, {"message": "boom"}
            rows = []
            for sym, a in self.assets_value.items():
                rows.append({"symbol": sym, "class": "us_equity",
                             "shortable": bool(a.get("shortable", False)),
                             "easy_to_borrow": bool(a.get("easy_to_borrow", False)),
                             "tradable": bool(a.get("tradable", True))})
            return 200, rows
        if path == "/v2/stocks/snapshots":
            self.snapshot_calls += 1
        if method == "GET" and path == "/v2/stocks/bars":
            self.bar_calls += 1
            return self._alpaca_bars(params)
        return super()._handle(method, url, params, body)

    def _alpaca_bars(self, params):
        """Emulate real /v2/stocks/bars semantics.

        * ``start`` omitted -> beginning of TODAY (real Alpaca default), so the
          bars dated before today are NOT returned;
        * ``end`` defaults to today;
        * ``limit`` is a TOTAL across all symbols in the request;
        * ``next_page_token`` returns the next slice (page size
          ``self.page_limit`` if set, else ``limit``).
        """
        wanted = [s for s in str(params.get("symbols", "")).upper().split(",") if s]
        start = str(params.get("start") or TODAY.isoformat())[:10]
        end = str(params.get("end") or TODAY.isoformat())[:10]
        limit = int(params.get("limit") or 1000)
        page_cap = int(self.page_limit or limit)
        token = params.get("page_token")
        offset = int(token.split(":")[1]) if token else 0
        rows = []
        for sym in wanted:
            for b in self.bars_value.get(sym, []):
                day = str(b.get("t", ""))[:10]
                if start <= day <= end:
                    rows.append((sym, day, b))
        rows.sort(key=lambda r: (r[1], wanted.index(r[0])))
        size = min(limit, page_cap)
        page = rows[offset:offset + size]
        out = {}
        for sym, _day, b in page:
            out.setdefault(sym, []).append(b)
        res = {"bars": out}
        nxt = offset + size
        if nxt < len(rows):
            res["next_page_token"] = f"p:{nxt}"
        return 200, res


class MapEdgar:
    """EDGAR stand-in: 8-K answers keyed by (cik, t0) — t-1 vs t can differ."""

    def __init__(self, *, t1=(), t=(), errors=(), has_8k=False):
        self.t1 = set(t1)
        self.t = set(t)
        self.errors = set(errors)
        self.has_8k = bool(has_8k)
        self.asked = []
        self.kwargs = []

    def has_recent_8k(self, cik, d1, d2, **kw):
        self.asked.append((cik, str(d1), str(d2)))
        self.kwargs.append(dict(kw))
        if cik in self.errors:
            raise RuntimeError("EDGAR down")
        if str(d1) == str(d2):
            if str(d1) == TODAY.isoformat():
                return cik in self.t
            return cik in self.t1
        return self.has_8k or cik in self.t1 or cik in self.t

    def sic4(self, cik, today=None):
        return "7372"


def _cik(sym):
    return f"000{sym}"


def _universe():
    return [
        TR._uni("DRO", [universes.SP400], sic4="7372", cik=_cik("DRO")),
        TR._uni("PEER", [universes.SP500], sic4="7372", cik=_cik("PEER")),
        TR._uni("PEER2", [universes.SP500], sic4="7372", cik=_cik("PEER2")),
        TR._uni("OTHER", [universes.SP400], sic4="9999", cik=_cik("OTHER")),
    ]


def _scene(*, peer_gap=0.004, peer2_gap=0.02, long_gap=-0.035,
           edgar=None, broker_cls=PrepBroker, assets_listed=True):
    """DRO (long) + PEER (S&P 500 only, gap ~0.4%) + PEER2 (S&P 500 only, 2%)."""
    snaps = {
        "DRO": TR._snap(50.0 * (1 + long_gap), 50.0),
        "PEER": TR._snap(40.0 * (1 + peer_gap), 40.0),
        "PEER2": TR._snap(30.0 * (1 + peer2_gap), 30.0),
        "OTHER": TR._snap(20.0, 20.0),
    }
    bars = {s: TR._bars(p) for s, p in
            (("DRO", 50.0), ("PEER", 40.0), ("PEER2", 30.0), ("OTHER", 20.0))}
    assets = {
        "DRO": {"shortable": False, "easy_to_borrow": False, "tradable": True},
        "PEER": {"shortable": True, "easy_to_borrow": True, "tradable": True},
        "PEER2": {"shortable": True, "easy_to_borrow": True, "tradable": True},
        "OTHER": {"shortable": True, "easy_to_borrow": True, "tradable": True},
    }
    broker = broker_cls(snapshots=snaps, bars=bars, assets=assets,
                        assets_listed=assets_listed)
    return broker, _universe(), (edgar if edgar is not None else MapEdgar())


def _build_prep(tmp_path, broker, uni, edgar):
    args = TR._args("prep", tmp_path)
    res = runner.run_prep(args, client=broker.client(),
                          store=state.PairStore(str(tmp_path)), today=TODAY,
                          edgar=edgar, universe_rows=uni)
    return res


# ---------------------------------------------------------------------------
# prep: cache format, atomic write, no orders
# ---------------------------------------------------------------------------
def test_prep_writes_cache_atomically_and_places_no_orders(tmp_path):
    broker, uni, edgar = _scene()
    res = _build_prep(tmp_path, broker, uni, edgar)
    path = prep.prep_path(tmp_path, TODAY)
    assert path.name == "prep-2026-12-18.json"
    assert path.exists() and res["orders"] == 0
    assert broker.order_posts() == []
    assert list(path.parent.glob("*.tmp-*")) == []
    import json
    payload = json.loads(path.read_text())
    assert payload["schema"] == prep.SCHEMA
    assert payload["trading_date"] == "2026-12-18"
    assert payload["t_minus_1"] == T1
    assert payload["built_at"]
    assert payload["symbols"] == ["DRO", "OTHER", "PEER", "PEER2"]
    for key in ("prev_close", "median_dollar_volume", "closes", "has_8k_t1",
                "has_8k_t", "flags"):
        assert set(payload[key]) == set(payload["symbols"]), key
    assert payload["prev_close_date"]["DRO"] == "2026-12-17"
    assert payload["peers"]["7372"] == ["DRO", "PEER", "PEER2"]
    assert payload["flags"]["PEER"] == {"shortable": True, "easy_to_borrow": True,
                                        "tradable": True}
    row = [r for r in payload["universe"] if r["ticker"] == "DRO"][0]
    assert row["cik"] == _cik("DRO") and row["sic4"] == "7372"
    # batched: ONE multi-bars call for the whole universe; no snapshot calls
    # (prev_close comes from the completed daily bars, not the snapshot)
    assert broker.bar_calls == 1 and broker.snapshot_calls == 0


def test_prep_records_8k_t1_and_t_flags(tmp_path):
    edgar = MapEdgar(t1={_cik("OTHER")}, t={_cik("PEER")})
    broker, uni, _ = _scene(edgar=edgar)
    _build_prep(tmp_path, broker, uni, edgar)
    payload = prep.load_prep(tmp_path, TODAY)
    assert payload["has_8k_t1"]["OTHER"] is True
    assert payload["has_8k_t1"]["DRO"] is False
    assert payload["has_8k_t"]["PEER"] is True
    assert payload["has_8k_t"]["PEER2"] is False


# ---------------------------------------------------------------------------
# load_prep: missing / stale / corrupt / wrong schema
# ---------------------------------------------------------------------------
def test_load_prep_missing_stale_corrupt_wrong_schema(tmp_path):
    with pytest.raises(prep.PrepCacheError):
        prep.load_prep(tmp_path, TODAY)
    broker, uni, edgar = _scene()
    _build_prep(tmp_path, broker, uni, edgar)
    assert prep.load_prep(tmp_path, TODAY)["trading_date"] == "2026-12-18"
    with pytest.raises(prep.PrepCacheError):
        prep.load_prep(tmp_path, dt.date(2026, 12, 21))       # stale
    prep.prep_path(tmp_path, TODAY).write_text("{not json")
    with pytest.raises(prep.PrepCacheError):
        prep.load_prep(tmp_path, TODAY)                        # corrupt


def test_load_prep_rejects_wrong_schema(tmp_path):
    broker, uni, edgar = _scene()
    _build_prep(tmp_path, broker, uni, edgar)
    payload = prep.load_prep(tmp_path, TODAY)
    payload["schema"] = prep.SCHEMA + 1
    prep.write_prep(tmp_path, payload)
    with pytest.raises(prep.PrepCacheError):
        prep.load_prep(tmp_path, TODAY)


# ---------------------------------------------------------------------------
# fallback: missing / stale / corrupt cache => WARNING, skip, no slow scan
# ---------------------------------------------------------------------------
def _no_slow_path(monkeypatch):
    def _boom(*a, **k):
        raise AssertionError("slow universe/SIC path must never run at the open")
    monkeypatch.setattr(universes, "load_universes", _boom)
    monkeypatch.setattr(runner, "_universes", _boom)
    monkeypatch.setattr(runner, "_scan_long_candidates", _boom)


def _run_fast(tmp_path, broker, edgar, *, dry_run=False):
    args = TR._args("open-entries", tmp_path, dry_run=dry_run)
    return runner.run_open_entries_fast(args, client=broker.client(),
                                        store=state.PairStore(str(tmp_path)),
                                        today=TODAY, edgar=edgar)


def test_missing_cache_skips_entries_with_warning(tmp_path, monkeypatch, caplog):
    _no_slow_path(monkeypatch)
    broker, uni, edgar = _scene()
    with caplog.at_level("WARNING", logger="xdata226.runner"):
        res = _run_fast(tmp_path, broker, edgar)
    assert res["candidates"] == 0 and res["opened"] == []
    assert res["prep"]["skipped"] is True
    assert any("prep cache missing/stale" in r.getMessage() for r in caplog.records)
    assert broker.order_posts() == []
    assert broker.snapshot_calls == 0


def test_stale_cache_skips_entries_with_warning(tmp_path, monkeypatch, caplog):
    _no_slow_path(monkeypatch)
    broker, uni, edgar = _scene()
    _build_prep(tmp_path, broker, uni, edgar)
    # Move today's cache to yesterday -> stale for TODAY.
    src = prep.prep_path(tmp_path, TODAY)
    dst = prep.prep_path(tmp_path, dt.date(2026, 12, 17))
    dst.write_text(src.read_text())
    src.unlink()
    before = len(broker.order_posts())
    with caplog.at_level("WARNING", logger="xdata226.runner"):
        res = _run_fast(tmp_path, broker, edgar)
    assert res["candidates"] == 0 and res["opened"] == []
    assert any("prep cache missing/stale" in r.getMessage() for r in caplog.records)
    assert len(broker.order_posts()) == before == 0


def test_corrupt_cache_skips_entries_with_warning(tmp_path, monkeypatch, caplog):
    _no_slow_path(monkeypatch)
    broker, uni, edgar = _scene()
    path = prep.prep_path(tmp_path, TODAY)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{truncated")
    with caplog.at_level("WARNING", logger="xdata226.runner"):
        res = _run_fast(tmp_path, broker, edgar)
    assert res["candidates"] == 0 and res["opened"] == []
    assert any("prep cache missing/stale" in r.getMessage() for r in caplog.records)
    assert broker.order_posts() == []


# ---------------------------------------------------------------------------
# equivalence: old path vs prep + fast path
# ---------------------------------------------------------------------------
def _decisions(res, broker):
    return {
        "opened": [o["pair_id"] for o in res["opened"]],
        "common": res["candidates"],
        "orders": [(p["body"]["symbol"], p["body"]["side"], p["body"]["qty"],
                    p["body"]["client_order_id"]) for p in broker.order_posts()],
    }


def test_fast_path_matches_old_path_with_sp500_only_peer(tmp_path, monkeypatch):
    # old path on a fresh state dir
    old_dir, new_dir = tmp_path / "old", tmp_path / "new"
    old_dir.mkdir(); new_dir.mkdir()
    broker_old, uni_old, edgar_old = _scene()
    res_old = runner.run_open_entries(
        TR._args("open-entries", old_dir), client=broker_old.client(),
        store=state.PairStore(str(old_dir)), today=TODAY, edgar=edgar_old,
        universe_rows=uni_old)
    # prep + fast path
    broker_new, uni_new, edgar_new = _scene()
    _build_prep(new_dir, broker_new, uni_new, edgar_new)
    res_new = _run_fast(new_dir, broker_new, edgar_new)
    d_old, d_new = _decisions(res_old, broker_old), _decisions(res_new, broker_new)
    assert d_old["opened"] == d_new["opened"] == ["x226-20261218-DRO-PEER"]
    assert d_old["common"] == d_new["common"] == 1
    assert d_old["orders"] == d_new["orders"] and len(d_new["orders"]) == 2
    assert d_new["orders"][1][0] == "PEER"        # S&P 500-only peer was selectable


def test_fast_path_matches_old_path_when_best_peer_has_8k_today(tmp_path):
    old_dir, new_dir = tmp_path / "old", tmp_path / "new"
    old_dir.mkdir(); new_dir.mkdir()
    edgar_old = MapEdgar(t={_cik("PEER")})
    broker_old, uni_old, _ = _scene(edgar=edgar_old)
    res_old = runner.run_open_entries(
        TR._args("open-entries", old_dir), client=broker_old.client(),
        store=state.PairStore(str(old_dir)), today=TODAY, edgar=edgar_old,
        universe_rows=uni_old)
    edgar_new = MapEdgar(t={_cik("PEER")})
    broker_new, uni_new, _ = _scene(edgar=edgar_new)
    _build_prep(new_dir, broker_new, uni_new, edgar_new)
    res_new = _run_fast(new_dir, broker_new, edgar_new)
    assert _decisions(res_old, broker_old) == _decisions(res_new, broker_new)
    assert res_new["opened"][0]["pair_id"] == "x226-20261218-DRO-PEER2"


# ---------------------------------------------------------------------------
# peer 8-K exclusion (t-1 and t), next eligible peer chosen
# ---------------------------------------------------------------------------
def test_peer_with_8k_on_t_minus_1_is_excluded_next_peer_chosen(tmp_path):
    edgar = MapEdgar(t1={_cik("PEER")})
    broker, uni, _ = _scene(edgar=edgar)
    _build_prep(tmp_path, broker, uni, edgar)
    res = _run_fast(tmp_path, broker, edgar)
    assert res["opened"], res
    assert res["opened"][0]["pair_id"] == "x226-20261218-DRO-PEER2"
    assert [p["body"]["symbol"] for p in broker.order_posts()] == ["DRO", "PEER2"]


def test_peer_with_8k_on_t_is_excluded_next_peer_chosen(tmp_path):
    edgar = MapEdgar(t={_cik("PEER")})
    broker, uni, _ = _scene(edgar=edgar)
    _build_prep(tmp_path, broker, uni, edgar)
    res = _run_fast(tmp_path, broker, edgar)
    assert res["opened"], res
    assert res["opened"][0]["pair_id"] == "x226-20261218-DRO-PEER2"


def test_peer_8k_check_error_excludes_peer_fail_closed(tmp_path):
    edgar = MapEdgar(errors={_cik("PEER")})
    broker, uni, _ = _scene(edgar=edgar)
    _build_prep(tmp_path, broker, uni, edgar)
    res = _run_fast(tmp_path, broker, edgar)
    assert res["opened"], res
    assert res["opened"][0]["pair_id"] == "x226-20261218-DRO-PEER2"


def test_old_path_peer_pool_excludes_8k_peer_too(tmp_path):
    edgar = MapEdgar(t1={_cik("PEER")})
    broker, uni, _ = _scene(edgar=edgar)
    store = state.PairStore(str(tmp_path))
    res = runner.run_open_entries(TR._args("open-entries", tmp_path),
                                  client=broker.client(), store=store, today=TODAY,
                                  edgar=edgar, universe_rows=uni)
    assert res["opened"], res
    assert res["opened"][0]["pair_id"] == "x226-20261218-DRO-PEER2"


# ---------------------------------------------------------------------------
# fast path mechanics: batched snapshots for the full pooled universe
# ---------------------------------------------------------------------------
def test_fast_path_snapshots_cover_sp500_and_sp400_in_batches(tmp_path, monkeypatch):
    monkeypatch.setattr(prep, "SNAPSHOT_CHUNK", 2)
    edgar = MapEdgar()
    broker, uni, _ = _scene(edgar=edgar)
    _build_prep(tmp_path, broker, uni, edgar)
    broker.snapshot_calls = 0
    res = _run_fast(tmp_path, broker, edgar)
    assert res["opened"], res
    # 4 pooled symbols / chunk 2 = 2 batched calls, never one per symbol
    assert broker.snapshot_calls == 2
    snap_calls = [c for c in broker.transport.calls
                  if c["url"].endswith("/v2/stocks/snapshots")]
    asked = {s for c in snap_calls for s in c["params"]["symbols"].split(",")}
    assert asked == {"DRO", "OTHER", "PEER", "PEER2"}


def test_fast_path_dry_run_places_no_orders(tmp_path):
    broker, uni, edgar = _scene()
    _build_prep(tmp_path, broker, uni, edgar)
    res = _run_fast(tmp_path, broker, edgar, dry_run=True)
    assert res["opened"] and res["opened"][0].get("dry_run") is True
    assert broker.order_posts() == []


# ---------------------------------------------------------------------------
# Alpaca-realistic bars: pagination, start window, >= 20 bars per symbol
# ---------------------------------------------------------------------------
def test_bars_mock_ignores_default_start_but_explicit_window_returns_bars(tmp_path):
    """The old mock hid the bug: no start -> Alpaca starts at today."""
    broker, uni, edgar = _scene()
    _build_prep(tmp_path, broker, uni, edgar)
    payload = prep.load_prep(tmp_path, TODAY)
    for sym in payload["symbols"]:
        assert len(payload["closes"][sym]) >= 20, (sym, len(payload["closes"][sym]))
        assert payload["prev_close"][sym] is not None
    calls = [c for c in broker.transport.calls if c["url"].endswith("/v2/stocks/bars")]
    assert calls and all(c["params"].get("start") for c in calls)


def test_prep_follows_bars_pagination(tmp_path):
    broker, uni, edgar = _scene()
    broker.page_limit = 10          # 4 symbols x 30 bars = 120 rows -> 12 pages
    _build_prep(tmp_path, broker, uni, edgar)
    assert broker.bar_calls > 1
    payload = prep.load_prep(tmp_path, TODAY)
    # 30 bars available in the fixture -> every one of them is returned
    for sym in payload["symbols"]:
        assert len(payload["closes"][sym]) == 30
    tokens = [c["params"].get("page_token") for c in broker.transport.calls
              if c["url"].endswith("/v2/stocks/bars")]
    assert tokens[0] is None and any(tokens)


# ---------------------------------------------------------------------------
# prev_close date sanity (brief R0): stale bar is NOT used
# ---------------------------------------------------------------------------
def test_stale_prev_close_bar_is_refused_and_snapshot_fallback_used(tmp_path, caplog):
    edgar = MapEdgar()
    broker, uni, _ = _scene(edgar=edgar)
    # Bars for DRO stop at 2026-12-16 (t-2) -> stale prev_close.
    broker.bars_value["DRO"] = TR._bars(50.0, last="2026-12-16")
    # Snapshot carries a t-1 dailyBar -> checked fallback value 49.0.
    broker.snapshots_value["DRO"] = TR._snap(
        48.25, 47.0, prev_date="2026-12-16", daily_date=T1, daily_close=49.0)
    with caplog.at_level("INFO", logger="xdata226.runner"):
        _build_prep(tmp_path, broker, uni, edgar)
    payload = prep.load_prep(tmp_path, TODAY)
    assert payload["prev_close"]["DRO"] == 49.0
    assert payload["prev_close_date"]["DRO"] == T1
    assert any("dated 2026-12-16" in r.getMessage() for r in caplog.records)


def test_stale_prev_close_bar_without_snapshot_t1_skips_symbol(tmp_path, caplog):
    edgar = MapEdgar()
    broker, uni, _ = _scene(edgar=edgar)
    broker.bars_value["DRO"] = TR._bars(50.0, last="2026-12-16")
    broker.snapshots_value["DRO"] = TR._snap(48.25, 47.0, prev_date="2026-12-16")
    with caplog.at_level("INFO", logger="xdata226.runner"):
        _build_prep(tmp_path, broker, uni, edgar)
    payload = prep.load_prep(tmp_path, TODAY)
    assert payload["prev_close"]["DRO"] is None
    assert payload["prev_close_date"]["DRO"] is None
    assert any("unavailable" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# snapshot shapes: pre-open (prevDailyBar=t-2, dailyBar=t-1) vs post-open
# ---------------------------------------------------------------------------
def test_preopen_snapshot_shape_prev_close_from_t1_daily_bar(tmp_path):
    edgar = MapEdgar()
    broker, uni, _ = _scene(edgar=edgar)
    broker.bars_value["DRO"] = []          # no bars at all -> snapshot path
    broker.snapshots_value["DRO"] = TR._snap(
        48.25, 47.0, prev_date="2026-12-16", daily_date=T1, daily_close=49.0)
    _build_prep(tmp_path, broker, uni, edgar)
    payload = prep.load_prep(tmp_path, TODAY)
    assert payload["prev_close"]["DRO"] == 49.0
    assert payload["prev_close_date"]["DRO"] == T1


def test_postopen_snapshot_shape_prev_close_from_prev_daily_bar(tmp_path):
    edgar = MapEdgar()
    broker, uni, _ = _scene(edgar=edgar)
    broker.bars_value["DRO"] = []
    broker.snapshots_value["DRO"] = TR._snap(48.25, 49.0, prev_date=T1)
    _build_prep(tmp_path, broker, uni, edgar)
    payload = prep.load_prep(tmp_path, TODAY)
    assert payload["prev_close"]["DRO"] == 49.0
    assert payload["prev_close_date"]["DRO"] == T1


# ---------------------------------------------------------------------------
# _8k_flags_for fail-closed
# ---------------------------------------------------------------------------
def test_8k_flags_for_fail_closed_cases():
    assert prep._8k_flags_for(None, _cik("DRO"), T1, "2026-12-18") == (True, True)
    assert prep._8k_flags_for(MapEdgar(), None, T1, "2026-12-18") == (True, True)
    assert prep._8k_flags_for(MapEdgar(errors={_cik("DRO")}), _cik("DRO"),
                              T1, "2026-12-18") == (True, True)
    assert prep._8k_flags_for(MapEdgar(), _cik("DRO"), T1, "2026-12-18") == (False, False)


# ---------------------------------------------------------------------------
# runner prev_close preference + 8-K recheck (brief R1)
# ---------------------------------------------------------------------------
def test_runner_prefers_snapshot_prev_daily_bar_over_prep(tmp_path):
    broker, uni, edgar = _scene()
    _build_prep(tmp_path, broker, uni, edgar)
    payload = prep.load_prep(tmp_path, TODAY)
    # After the open prevDailyBar is t-1 (49.0); prep cached 50.0.
    snaps = {"DRO": TR._snap(48.25, 49.0, prev_date=T1)}   # 48.25/49 -> -1.5%, closed
    out = runner._fast_long_candidates(None, payload, snaps, today=TODAY, edgar=edgar)
    assert out == []                      # live bar preferred: no stale-band entry
    assert runner._live_prev_close(snaps["DRO"], prep.prep_inputs(payload, "DRO"),
                                   TODAY) == 49.0
    # a truly post-open snapshot (prevDailyBar t-1 = 50.0) -> in band
    snaps2 = {"DRO": TR._snap(48.25, 50.0, prev_date=T1)}
    out2 = runner._fast_long_candidates(None, payload, snaps2, today=TODAY, edgar=edgar)
    assert out2 and out2[0].prev_close == 50.0


def test_runner_preopen_snapshot_prev_daily_bar_is_t_minus_2(tmp_path):
    """Pre-open: prevDailyBar is t-2, so the gap can be closed -> no candidate."""
    broker, uni, edgar = _scene()
    _build_prep(tmp_path, broker, uni, edgar)
    payload = prep.load_prep(tmp_path, TODAY)
    snaps = {"DRO": TR._snap(48.25, 47.0, prev_date="2026-12-16",
                             daily_date=T1, daily_close=50.0),
             "PEER": TR._snap(40.0 * 1.004, 40.0, prev_date="2026-12-16",
                              daily_date=T1, daily_close=40.0),
             "PEER2": TR._snap(30.0 * 1.02, 30.0, prev_date="2026-12-16",
                               daily_date=T1, daily_close=30.0)}
    out = runner._fast_long_candidates(None, payload, snaps, today=TODAY, edgar=edgar)
    # live t-2 bar (47.0) gives -2.66% -> outside the -4..-3% band: no entry
    assert out == []
    assert runner._live_prev_close(snaps["DRO"], prep.prep_inputs(payload, "DRO"),
                                   TODAY) == 47.0
    # and a missing prevDailyBar falls back to the dated prep value (50.0)
    assert runner._live_prev_close({}, prep.prep_inputs(payload, "DRO"), TODAY) == 50.0


def _payload(symbols, *, prev_close, prev_close_date, has_8k_t1=None,
             has_8k_t=None, sic4="7372"):
    universe = [{"ticker": s, "indices": [], "cik": _cik(s), "sic4": sic4}
                for s in symbols]
    return prep.build_payload(
        trading_date="2026-12-18", t_minus_1=T1, universe=universe,
        prev_close=prev_close, prev_close_date=prev_close_date,
        median_dollar_volume={s: 5e9 for s in symbols},
        closes={s: [prev_close[s]] for s in symbols},
        has_8k_t1=has_8k_t1 or {s: False for s in symbols},
        has_8k_t=has_8k_t or {s: False for s in symbols},
        flags={s: {"shortable": True, "easy_to_borrow": True, "tradable": True}
               for s in symbols})


def test_runner_refuses_stale_prep_prev_close_when_snapshot_missing():
    payload = _payload(["DRO", "PEER"],
                       prev_close={"DRO": 50.0, "PEER": 40.0},
                       prev_close_date={"DRO": "2026-12-16", "PEER": "2026-12-16"})
    snaps = {"DRO": {"latestTrade": {"p": 48.25}},       # no prevDailyBar
             "PEER": {"latestTrade": {"p": 40.2}}}
    assert runner._fast_long_candidates(None, payload, snaps, today=TODAY,
                                        edgar=MapEdgar()) == []
    assert runner._fast_peer_pool(payload, snaps, "DRO", "7372", today=TODAY,
                                  edgar=MapEdgar()) == []


def test_runner_falls_back_to_dated_prep_prev_close_when_snapshot_missing():
    payload = _payload(["DRO"], prev_close={"DRO": 49.0},
                       prev_close_date={"DRO": T1})
    snaps = {"DRO": {"latestTrade": {"p": 48.25}}}


def test_8k_recheck_forced_fresh_and_window_t_minus_1_to_t():
    edgar = MapEdgar()
    assert runner._fast_8k_recheck(edgar, "DRO", _cik("DRO"), TODAY) is False
    assert edgar.asked[-1] == (_cik("DRO"), T1, "2026-12-18")
    assert edgar.kwargs[-1] == {"force_refresh": True}


def test_8k_recheck_fail_closed():
    assert runner._fast_8k_recheck(None, "DRO", _cik("DRO"), TODAY) is True
    assert runner._fast_8k_recheck(MapEdgar(), "DRO", None, TODAY) is True
    assert runner._fast_8k_recheck(MapEdgar(errors={_cik("DRO")}), "DRO",
                                   _cik("DRO"), TODAY) is True


def test_peer_pool_excludes_peer_with_8k_t_from_prep():
    payload = _payload(["DRO", "PEER", "PEER2"],
                       prev_close={"DRO": 50.0, "PEER": 40.0, "PEER2": 30.0},
                       prev_close_date={"DRO": T1, "PEER": T1, "PEER2": T1},
                       has_8k_t={"PEER": True})
    snaps = {"DRO": TR._snap(48.25, 50.0, prev_date=T1),
             "PEER": TR._snap(40.2, 40.0, prev_date=T1),
             "PEER2": TR._snap(30.6, 30.0, prev_date=T1)}
    peers = runner._fast_peer_pool(payload, snaps, "DRO", "7372", today=TODAY,
                                   edgar=MapEdgar())
    by_sym = {p.symbol: p for p in peers}
    assert by_sym["PEER"].has_recent_8k is True
    assert by_sym["PEER2"].has_recent_8k is False
