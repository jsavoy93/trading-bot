"""ALPACA-FREE-DATA-2c: tests for scripts/compare_data_plans.py (no network)."""
import importlib
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, ROOT)

cmp_mod = importlib.import_module("compare_data_plans")


class FakeResp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


def bar(t, c, v):
    return {"t": t, "c": c, "v": v, "o": c, "h": c, "l": c}


# ---------------- diff math ----------------

def test_diff_symbol_counts_and_maths():
    plus = [bar("2026-12-01T00:00:00Z", 10.0, 100.0),
            bar("2026-12-02T00:00:00Z", 11.0, 200.0),
            bar("2026-12-03T00:00:00Z", 12.0, 300.0)]
    basic = [bar("2026-12-02T00:00:00Z", 11.5, 150.0),
             bar("2026-12-03T00:00:00Z", 12.0, 300.0),
             bar("2026-12-04T00:00:00Z", 13.0, 400.0)]
    d = cmp_mod.diff_symbol(plus, basic)
    assert d["plus_bars"] == 3 and d["basic_bars"] == 3
    assert d["plus_only"] == 1 and d["basic_only"] == 1 and d["common"] == 2
    assert d["max_abs_close_diff"] == pytest.approx(0.5)
    assert d["mean_abs_close_diff"] == pytest.approx(0.25)
    assert d["max_vol_pct_diff"] == pytest.approx(25.0)
    assert d["mean_vol_pct_diff"] == pytest.approx(12.5)
    assert d["latest_differs"] is True
    assert d["last3"][-1]["t"] == "2026-12-03T00:00:00Z"


def test_diff_symbol_identical():
    rows = [bar("2026-12-01T00:00:00Z", 10.0, 100.0),
            bar("2026-12-02T00:00:00Z", 11.0, 200.0)]
    d = cmp_mod.diff_symbol(rows, list(rows))
    assert d["plus_only"] == 0 and d["basic_only"] == 0
    assert d["max_abs_close_diff"] == 0.0 and d["max_vol_pct_diff"] == 0.0
    assert d["latest_differs"] is False


def test_diff_symbol_empty_side():
    d = cmp_mod.diff_symbol([], [bar("2026-12-01T00:00:00Z", 1, 1)])
    assert d["plus_bars"] == 0 and d["basic_only"] == 1
    assert d["latest_differs"] is False


# ---------------- load_dotenv allow-list ----------------

def test_load_dotenv_only_fills_key_and_secret(tmp_path):
    p = tmp_path / ".env"
    p.write_text("ALPACA_API_KEY=k\nALPACA_API_SECRET=s\nALPACA_DATA_PLAN=basic\n",
                 encoding="utf-8")
    env = {}
    cmp_mod.load_dotenv(str(p), env)
    assert env == {"ALPACA_API_KEY": "k", "ALPACA_API_SECRET": "s"}
    assert "ALPACA_DATA_PLAN" not in env


# ---------------- pagination ----------------

def test_pagination_follows_next_page_token():
    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append(dict(params))
        if "page_token" not in params:
            return FakeResp({"bars": {"AAPL": [bar("2026-12-01T00:00:00Z", 1, 10)]},
                             "next_page_token": "tok2"})
        return FakeResp({"bars": {"AAPL": [bar("2026-12-02T00:00:00Z", 2, 20)]}})

    rows = cmp_mod._fetch_pages(fake_get, "k", "s",
                                {"symbols": "AAPL", "timeframe": "1Day"}, None)
    assert len(calls) == 2 and calls[1]["page_token"] == "tok2"
    assert len(rows["AAPL"]) == 2
    ids = [r.get("t") for r in rows["AAPL"]]
    assert len(ids) == len(set(ids)), f"duplicate rows: {ids}"


def test_fetch_plus_untouched_params_no_feed(monkeypatch):
    seen = []

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.append(dict(params))
        return FakeResp({"bars": {"AAPL": [bar("2026-12-01T00:00:00Z", 1, 10)]}})

    monkeypatch.setenv("ALPACA_DATA_PLAN", "basic")
    cmp_mod.fetch_plus(fake_get, "k", "s", ["AAPL"],
                       {"symbols": "AAPL", "end": "2026-12-07T00:00:00Z"}, None)
    assert "feed" not in seen[0]
    assert seen[0]["end"] == "2026-12-07T00:00:00Z"


def test_fetch_basic_clamps_and_uses_feed():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)
    seen = []

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.append(dict(params))
        return FakeResp({"bars": {"AAPL": [bar("2026-12-01T00:00:00Z", 1, 10)]}})

    out = cmp_mod.fetch_basic(fake_get, "k", "s", ["AAPL"],
                              {"symbols": "AAPL", "end": "2026-12-07T18:05:00Z"}, now)
    assert "AAPL" in out
    assert seen[0]["feed"] == "sip"
    assert seen[0]["end"] == "2026-12-07T17:44:00Z"  # now - 16 min
    assert os.environ.get("ALPACA_DATA_PLAN") is None  # restored


# ---------------- CLI / credentials ----------------

def _clear_alpaca_env(monkeypatch):
    for k in ("ALPACA_API_KEY", "ALPACA_API_SECRET"):
        monkeypatch.delenv(k, raising=False)


def test_missing_credentials_exit_2_no_network(monkeypatch, tmp_path, capsys):
    _clear_alpaca_env(monkeypatch)
    monkeypatch.setattr(cmp_mod, "load_dotenv", lambda *a, **k: None)
    called = []
    monkeypatch.setattr(cmp_mod.requests, "get",
                        lambda *a, **k: called.append(1) or FakeResp({}))
    rc = cmp_mod.main(["--symbols", "AAPL"])
    assert rc == 2 and called == []
    assert "ALPACA_API_KEY" in capsys.readouterr().err


def test_load_credentials_from_env():
    assert cmp_mod.load_credentials({"ALPACA_API_KEY": "k",
                                     "ALPACA_API_SECRET": "s"}) == ("k", "s")
    with pytest.raises(LookupError):
        cmp_mod.load_credentials({})


def test_report_outside_tmp_rejected(monkeypatch, capsys):
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_API_SECRET", "s")
    monkeypatch.setattr(cmp_mod, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(cmp_mod, "fetch_plus", lambda *a, **k: {})
    monkeypatch.setattr(cmp_mod, "fetch_basic", lambda *a, **k: {})
    rc = cmp_mod.main(["--symbols", "AAPL", "--report", "/etc/x.txt"])
    assert rc == 2


def test_main_prints_report_to_stdout(monkeypatch, capsys):
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_API_SECRET", "s")
    monkeypatch.setattr(cmp_mod, "load_dotenv", lambda *a, **k: None)
    rows = [bar("2026-12-01T00:00:00Z", 10.0, 100.0)]
    monkeypatch.setattr(cmp_mod, "fetch_plus", lambda *a, **k: {"AAPL": rows})
    monkeypatch.setattr(cmp_mod, "fetch_basic", lambda *a, **k: {"AAPL": rows})
    rc = cmp_mod.main(["--symbols", "AAPL"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "verdict: plus vs basic identical" in out
    assert "real Basic key" in out


def test_no_trading_client_imported():
    import subprocess
    subprocess.run([sys.executable, "-c",
                    "import sys; sys.path[:0]=['src','.']; "
                    "import scripts.compare_data_plans; "
                    "assert 'alpaca.trading' not in sys.modules and "
                    "'core.smart_bot' not in sys.modules"],
                   cwd=ROOT, env={**os.environ, "PYTHONPATH": "src:."}, check=True)
    src = open(os.path.join(ROOT, "scripts", "compare_data_plans.py"),
               encoding="utf-8").read()
    assert "alpaca.trading" not in src
    assert "TradingClient" not in src
