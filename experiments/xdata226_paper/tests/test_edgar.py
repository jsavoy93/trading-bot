"""Unit tests for the XDATA-226 SEC EDGAR client.

Zero network: an autouse fixture makes socket operations raise, and the module's
own fetch seam (``EdgarClient(fetch=...)``) is injected with a fake that records
(url, agent) per call. The cache always points at ``tmp_path``.
"""

import json
import socket
from datetime import date

import pytest

from experiments.xdata226_paper import edgar as E

DEFAULT_UA = "xdata226-paper-bot/1.0 (contact: xdata226@openclaw.local)"
T_DAY = date(2026, 12, 22)
T_MINUS_1 = date(2026, 12, 21)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def _blocked(*args, **kwargs):
        raise AssertionError("network access attempted in a unit test")

    monkeypatch.setattr(socket, "socket", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket, "socketpair", _blocked)


class _FakeFetch:
    """Records every (url, agent) and returns canned JSON text."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, url, agent):
        self.calls.append((url, agent))
        if url not in self.responses:
            raise AssertionError(f"unexpected fetch {url}")
        payload = self.responses[url]
        return payload if isinstance(payload, str) else json.dumps(payload)


def _submissions(form, filing_date, sic="7372"):
    return {"cik": "0000320193", "sic": sic,
            "filings": {"recent": {"form": list(form),
                                   "filingDate": list(filing_date)}}}


def _client(tmp_path, responses, **kw):
    fetch = _FakeFetch(responses)
    client = E.EdgarClient(cache_dir=tmp_path, fetch=fetch,
                           sleep=lambda s: None, min_interval=0.0,
                           clock=lambda: 1_700_000_000.0, **kw)
    return client, fetch


def _cik_url(cik):
    return E.SUBMISSIONS_URL.format(cik=int(cik))


# ---------------------------------------------------------------------------
# User-Agent
# ---------------------------------------------------------------------------
def test_default_user_agent_value():
    assert E.DEFAULT_USER_AGENT == DEFAULT_UA
    assert E.user_agent({}) == DEFAULT_UA


def test_user_agent_env_override():
    assert E.user_agent({"EDGAR_USER_AGENT": "my-bot/2.0 (me@example.com)"}) \
        == "my-bot/2.0 (me@example.com)"
    # blank env falls back to the project default
    assert E.user_agent({"EDGAR_USER_AGENT": "   "}) == DEFAULT_UA


def test_every_request_carries_the_user_agent(tmp_path):
    responses = {
        E.CIK_MAP_URL: {"0": {"cik_str": 320193, "ticker": "AAPL"}},
        _cik_url("0000320193"): _submissions(["8-K"], ["2026-12-22"]),
    }
    client, fetch = _client(tmp_path, responses, agent=None)
    assert client.cik_map(today=T_DAY) == {"AAPL": "0000320193"}
    assert client.has_recent_8k("0000320193", T_MINUS_1, T_DAY, today=T_DAY) is True
    assert fetch.calls, "expected at least one fetch"
    for url, agent in fetch.calls:
        assert agent == DEFAULT_UA, (url, agent)


def test_user_agent_is_sent_on_http_get_text(monkeypatch):
    """http_get_text puts the agent in the real urllib request headers."""
    seen = {}

    class _Resp:
        status = 200

        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    import urllib.request

    def fake_urlopen(req, timeout=None):
        seen["headers"] = dict(req.header_items())
        seen["url"] = req.full_url
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert E.http_get_text("https://data.sec.gov/x.json", DEFAULT_UA) == "{}"
    hdrs = {k.lower(): v for k, v in seen["headers"].items()}
    assert hdrs.get("user-agent") == DEFAULT_UA
    assert seen["url"] == "https://data.sec.gov/x.json"


# ---------------------------------------------------------------------------
# 8-K / 8-K/A detection on t-1 and t
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("form", ["8-K", "8-K/A"])
@pytest.mark.parametrize("filed", ["2026-12-21", "2026-12-22"])
def test_8k_and_8ka_detected_on_t_minus_1_and_t(tmp_path, form, filed):
    responses = {_cik_url("0000320193"):
                 _submissions([form], [filed])}
    client, _ = _client(tmp_path, responses)
    assert client.has_recent_8k("0000320193", T_MINUS_1, T_DAY, today=T_DAY) is True


@pytest.mark.parametrize("filed", ["2026-12-18", "2026-12-19", "2026-12-20",
                                   "2026-12-23", "2026-12-24"])
def test_8k_outside_the_window_is_not_an_event(tmp_path, filed):
    responses = {_cik_url("0000320193"): _submissions(["8-K"], [filed])}
    client, _ = _client(tmp_path, responses)
    assert client.has_recent_8k("0000320193", T_MINUS_1, T_DAY, today=T_DAY) is False


def test_no_8k_in_window_is_a_clean_pass(tmp_path):
    responses = {_cik_url("0000320193"):
                 _submissions(["10-Q", "4", "DEF 14A"],
                              ["2026-12-21", "2026-12-22", "2026-12-22"])}
    client, _ = _client(tmp_path, responses)
    assert client.has_recent_8k("0000320193", T_MINUS_1, T_DAY, today=T_DAY) is False


def test_other_forms_on_the_same_day_do_not_count(tmp_path):
    responses = {_cik_url("0000320193"):
                 _submissions(["10-K", "8-K"], ["2026-12-22", "2026-12-18"])}
    client, _ = _client(tmp_path, responses)
    assert client.has_recent_8k("0000320193", T_MINUS_1, T_DAY, today=T_DAY) is False


def test_8k_accepts_date_objects_and_iso_strings_alike(tmp_path):
    responses = {_cik_url("0000320193"): _submissions(["8-K/A"], ["2026-12-22"])}
    client, _ = _client(tmp_path, responses)
    assert client.has_recent_8k("0000320193", "2026-12-21", "2026-12-22",
                                today=T_DAY) is True


def test_8k_checks_filings_recent_shape_errors(tmp_path):
    responses = {_cik_url("0000320193"): {"cik": "0000320193"}}
    client, _ = _client(tmp_path, responses)
    with pytest.raises(E.EdgarError):
        client.has_recent_8k("0000320193", T_MINUS_1, T_DAY, today=T_DAY)


# ---------------------------------------------------------------------------
# Cache: miss writes, hit reads with NO network call
# ---------------------------------------------------------------------------
def test_cache_miss_fetches_and_writes_cache_file(tmp_path):
    responses = {_cik_url("0000320193"): _submissions(["8-K"], ["2026-12-22"])}
    client, fetch = _client(tmp_path, responses)
    assert client.has_recent_8k("0000320193", T_MINUS_1, T_DAY, today=T_DAY) is True
    assert len(fetch.calls) == 1
    cache_file = tmp_path / "CIK0000320193.json"
    assert cache_file.exists()
    payload = json.loads(cache_file.read_text(encoding="utf-8"))
    assert payload["fetch_date"] == T_DAY.isoformat()
    assert payload["payload"]["filings"]["recent"]["form"] == ["8-K"]
    assert not any(p.name.endswith(".tmp") for p in tmp_path.iterdir())


def test_cache_hit_serves_without_any_network_call(tmp_path):
    responses = {_cik_url("0000320193"): _submissions(["8-K"], ["2026-12-22"])}
    first, first_fetch = _client(tmp_path, responses)
    assert first.has_recent_8k("0000320193", T_MINUS_1, T_DAY, today=T_DAY) is True
    assert len(first_fetch.calls) == 1

    # second client over the same cache dir, same fetch day
    second, second_fetch = _client(tmp_path, responses)
    assert second.has_recent_8k("0000320193", T_MINUS_1, T_DAY, today=T_DAY) is True
    assert second_fetch.calls == []           # served from disk, no network
    assert second.submissions("0000320193", today=T_DAY)["sic"] == "7372"


def test_second_call_in_same_client_also_uses_cache(tmp_path):
    responses = {_cik_url("0000320193"): _submissions(["8-K"], ["2026-12-22"])}
    client, fetch = _client(tmp_path, responses)
    assert client.has_recent_8k("0000320193", T_MINUS_1, T_DAY, today=T_DAY) is True
    assert client.has_recent_8k("0000320193", T_MINUS_1, T_DAY, today=T_DAY) is True
    assert len(fetch.calls) == 1


def test_cache_from_a_previous_day_is_refetched(tmp_path):
    responses = {_cik_url("0000320193"): _submissions(["8-K"], ["2026-12-22"])}
    client, fetch = _client(tmp_path, responses)
    client.submissions("0000320193", today=date(2026, 12, 21))
    assert len(fetch.calls) == 1
    client.submissions("0000320193", today=date(2026, 12, 22))
    assert len(fetch.calls) == 2                # stale-by-day cache refreshed


def test_corrupt_cache_is_quarantined_and_refetched(tmp_path):
    responses = {_cik_url("0000320193"): _submissions(["8-K"], ["2026-12-22"])}
    bad = tmp_path / "CIK0000320193.json"
    bad.write_text("{not json at all", encoding="utf-8")
    client, fetch = _client(tmp_path, responses)
    assert client.has_recent_8k("0000320193", T_MINUS_1, T_DAY, today=T_DAY) is True
    assert len(fetch.calls) == 1
    names = [p.name for p in tmp_path.iterdir()]
    assert any(E.CORRUPT_MARKER in n for n in names), names
    assert not any(n.endswith(".tmp") for n in names)


def test_cik_map_caches_to_disk_and_maps_tickers(tmp_path):
    responses = {E.CIK_MAP_URL: {"0": {"cik_str": 320193, "ticker": "AAPL"},
                                 "1": {"cik_str": 12345, "ticker": "BRK.B"}}}
    client, fetch = _client(tmp_path, responses)
    mapping = client.cik_map(today=T_DAY)
    assert mapping["AAPL"] == "0000320193"
    assert mapping["BRK-B"] == "0000012345"      # '.' -> '-' and upper
    assert "BRK.B" not in mapping                # map keys are normalised
    assert len(fetch.calls) == 1
    assert (tmp_path / E.CIK_MAP_CACHE_FILE).exists()

    # the disk entry is keyed by the fetch day that wrote it
    disk = json.loads((tmp_path / E.CIK_MAP_CACHE_FILE).read_text(encoding="utf-8"))
    assert disk["payload"]["1"]["ticker"] == "BRK.B"
    assert disk["fetch_date"] == T_DAY.isoformat()

    # a fresh client on the same fetch day is served from disk: NO network
    client3, fetch3 = _client(tmp_path, responses)
    assert client3.cik_map(today=T_DAY)["AAPL"] == "0000320193"
    assert fetch3.calls == []

    # a different fetch day refetches (cache is day-keyed), still correct
    client4, fetch4 = _client(tmp_path, responses)
    assert client4.cik_map(today=date(2026, 12, 23))["BRK-B"] == "0000012345"
    assert len(fetch4.calls) == 1


def test_sic4_is_zero_padded_four_digit_string(tmp_path):
    responses = {_cik_url("0000320193"): _submissions(["8-K"], ["2026-12-22"],
                                                      sic="0721")}
    client, _ = _client(tmp_path, responses)
    assert client.sic4("0000320193", today=T_DAY) == "0721"
    assert len(client.sic4("0000320193", today=T_DAY)) == 4


def test_fetch_error_surfaces_as_edgar_error(tmp_path):
    def explode(url, agent):
        raise OSError("boom")

    client = E.EdgarClient(cache_dir=tmp_path, fetch=explode,
                           sleep=lambda s: None, min_interval=0.0)
    with pytest.raises(E.EdgarError):
        client.submissions("0000320193", today=T_DAY)


def test_invalid_json_surfaces_as_edgar_error(tmp_path):
    client, _ = _client(tmp_path, {_cik_url("0000320193"): "not json"})
    with pytest.raises(E.EdgarError):
        client.submissions("0000320193", today=T_DAY)


def test_invalid_cik_raises(tmp_path):
    client, _ = _client(tmp_path, {})
    with pytest.raises(E.EdgarError):
        client.submissions("not-a-cik", today=T_DAY)
