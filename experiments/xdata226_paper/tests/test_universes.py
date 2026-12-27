"""Unit tests for the XDATA-226 S&P 500 / S&P 400 universe providers.

Zero network: an autouse fixture makes socket operations raise, and the
module's own fetch seam (``load_index(..., fetch=...)``) is injected with a
fake that returns canned HTML and records (source, url) per call. The cache
always lives in ``tmp_path``.
"""

import json
import socket
from datetime import date

import pytest

from experiments.xdata226_paper import strategy as S
from experiments.xdata226_paper import universes as U

TODAY = date(2026, 12, 22)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def _blocked(*args, **kwargs):
        raise AssertionError("network access attempted in a unit test")

    monkeypatch.setattr(socket, "socket", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket, "socketpair", _blocked)


def _wiki_html(symbols):
    """Minimal Wikipedia-shaped membership table (Symbol / Security / CIK)."""
    rows = ["<table>",
            "<tr><th>Symbol</th><th>Security</th><th>CIK</th></tr>"]
    for i, sym in enumerate(symbols):
        rows.append(
            f"<tr><td>{sym}</td><td>Company {i}</td><td>{i + 1:010d}</td></tr>")
    rows.append("</table>")
    return "<html><body>" + "".join(rows) + "</body></html>"


def _syms(n, prefix, start=0):
    """n distinct valid tickers, e.g. AAA000.. style-safe (<=7 chars)."""
    out = []
    for i in range(start, start + n):
        out.append(f"{prefix}{i:04d}")
    return out


SP500_SYMS = _syms(500, "S5")      # 500 unique tickers
SP400_SYMS = _syms(400, "S4")      # 400 unique tickers


class _FakeFetch:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def __call__(self, source, url):
        self.calls.append((source, url))
        for (want_source, want_url), text in self.pages.items():
            if source == want_source and url == want_url:
                return text
        raise AssertionError(f"unexpected fetch {source} {url}")


def _pages():
    return {
        ("wikipedia", U.WIKIPEDIA_500_URL): _wiki_html(SP500_SYMS),
        ("wikipedia", U.WIKIPEDIA_400_URL): _wiki_html(SP400_SYMS),
    }


# ---------------------------------------------------------------------------
# Index loads
# ---------------------------------------------------------------------------
def test_sp400_long_universe_loads(tmp_path):
    fetch = _FakeFetch(_pages())
    rows = U.load_index(U.SP400, cache_dir=tmp_path, fetch=fetch, today=TODAY)
    assert len(rows) == 400
    symbols = [sym for sym, _ in rows]
    assert sorted(symbols) == sorted(SP400_SYMS)
    # every row carries a 10-digit CIK
    assert all(cik and len(cik) == 10 for _, cik in rows)
    assert fetch.calls == [("wikipedia", U.WIKIPEDIA_400_URL)]


def test_sp500_universe_loads(tmp_path):
    fetch = _FakeFetch(_pages())
    rows = U.load_index(U.SP500, cache_dir=tmp_path, fetch=fetch, today=TODAY)
    assert len(rows) == 500
    assert sorted(s for s, _ in rows) == sorted(SP500_SYMS)


def test_pooled_universes_load_sp500_and_sp400_together(tmp_path):
    fetch = _FakeFetch(_pages())
    records = U.load_universes(cache_dir=tmp_path, fetch=fetch, today=TODAY)
    by_ticker = {r.ticker: r for r in records}
    assert len(records) == 900          # 500 + 400, no overlap
    assert by_ticker["S50000"].in_index(U.SP500)
    assert not by_ticker["S50000"].in_index(U.SP400)
    assert by_ticker["S40000"].in_index(U.SP400)
    assert not by_ticker["S40000"].in_index(U.SP500)
    assert by_ticker["S40000"].indices == frozenset({U.SP400})
    assert by_ticker["S50000"].cik == "0000000001"
    # symbols appearing in both lists are pooled with both memberships
    overlap_pages = dict(_pages())
    overlap_pages[("wikipedia", U.WIKIPEDIA_400_URL)] = _wiki_html(
        SP400_SYMS[:399] + [SP500_SYMS[0]])
    fetch2 = _FakeFetch(overlap_pages)
    pooled = {r.ticker: r for r in
              U.load_universes(cache_dir=tmp_path / "overlap", fetch=fetch2,
                               today=TODAY)}
    assert pooled[SP500_SYMS[0]].indices == frozenset({U.SP500, U.SP400})
    # with_sic=False (default): SIC4 is None, it is a broker/EDGAR lookup
    assert pooled[SP500_SYMS[0]].sic4 is None


def test_list_outside_member_range_is_refused(tmp_path):
    short = _FakeFetch({("wikipedia", U.WIKIPEDIA_500_URL): _wiki_html(["AAA", "BBB"]),
                        ("wikipedia", U.SLICKCHARTS_500_URL): _wiki_html(["AAA"])})
    with pytest.raises(U.UniverseError):
        U.load_index(U.SP500, cache_dir=tmp_path, fetch=short, today=TODAY)
    assert U.MIN_MEMBERS[U.SP500] == 450 and U.MAX_MEMBERS[U.SP500] == 550
    # nothing was cached for a refused list
    assert not (tmp_path / "sp500_members.json").exists()


# ---------------------------------------------------------------------------
# Cache: first load writes, second load reads with no refetch
# ---------------------------------------------------------------------------
def test_first_load_writes_cache_and_second_load_does_not_refetch(tmp_path):
    fetch = _FakeFetch(_pages())
    first = U.load_index(U.SP400, cache_dir=tmp_path, fetch=fetch, today=TODAY)
    assert len(fetch.calls) == 1
    cache_file = tmp_path / "sp400_members.json"
    assert cache_file.exists()
    payload = json.loads(cache_file.read_text(encoding="utf-8"))
    assert payload["index"] == U.SP400
    assert payload["fetch_date"] == TODAY.isoformat()
    assert len(payload["rows"]) == 400

    second = U.load_index(U.SP400, cache_dir=tmp_path, fetch=fetch, today=TODAY)
    assert second == first
    assert len(fetch.calls) == 1          # served from cache, no refetch
    assert not any(p.name.endswith(".tmp") for p in tmp_path.iterdir())


def test_second_load_with_no_fetch_callable_reads_cache(tmp_path):
    fetch = _FakeFetch(_pages())
    U.load_index(U.SP500, cache_dir=tmp_path, fetch=fetch, today=TODAY)

    def explode(source, url):
        raise AssertionError("cache miss: refetch attempted")

    rows = U.load_index(U.SP500, cache_dir=tmp_path, fetch=explode, today=TODAY)
    assert len(rows) == 500


def test_universes_cache_is_written_for_both_indices(tmp_path):
    fetch = _FakeFetch(_pages())
    U.load_universes(cache_dir=tmp_path, fetch=fetch, today=TODAY)
    assert (tmp_path / "sp500_members.json").exists()
    assert (tmp_path / "sp400_members.json").exists()
    calls_after_first = len(fetch.calls)
    U.load_universes(cache_dir=tmp_path, fetch=fetch, today=TODAY)
    assert len(fetch.calls) == calls_after_first    # no refetch


def test_fallback_source_used_when_primary_fails(tmp_path):
    pages = {
        ("wikipedia", U.WIKIPEDIA_500_URL): "<html>rate limited</html>",
        ("slickcharts", U.SLICKCHARTS_500_URL): _wiki_html(SP500_SYMS),
    }
    fetch = _FakeFetch(pages)
    rows = U.load_index(U.SP500, cache_dir=tmp_path, fetch=fetch, today=TODAY)
    assert len(rows) == 500
    assert [c[0] for c in fetch.calls] == ["wikipedia", "slickcharts"]


def test_corrupt_cache_is_quarantined_and_refetched(tmp_path):
    (tmp_path / "sp400_members.json").write_text("{not json", encoding="utf-8")
    fetch = _FakeFetch(_pages())
    rows = U.load_index(U.SP400, cache_dir=tmp_path, fetch=fetch, today=TODAY)
    assert len(rows) == 400
    assert len(fetch.calls) == 1
    names = [p.name for p in tmp_path.iterdir()]
    assert any(U.CORRUPT_MARKER in n for n in names), names
    assert (tmp_path / "sp400_members.json").exists()


# ---------------------------------------------------------------------------
# SIC4 population + exact 4-digit matching
# ---------------------------------------------------------------------------
class _FakeEdgar:
    """Canned SIC4 per CIK; records the CIKs queried."""

    def __init__(self, sic_by_cik):
        self.sic_by_cik = sic_by_cik
        self.queried = []

    def sic4(self, cik, today=None):
        self.queried.append(cik)
        return self.sic_by_cik.get(cik)


def test_with_sic_pulls_sic4_from_edgar_client(tmp_path):
    fetch = _FakeFetch(_pages())
    edgar = _FakeEdgar({"0000000001": "7372", "0000000002": "0721"})
    records = {r.ticker: r for r in U.load_universes(
        cache_dir=tmp_path, fetch=fetch, today=TODAY,
        edgar_client=edgar, with_sic=True)}
    assert records[SP500_SYMS[0]].sic4 == "7372"
    assert records[SP500_SYMS[1]].sic4 == "0721"
    assert records[SP500_SYMS[2]].sic4 is None      # EDGAR had no SIC


def test_sic4_match_is_exact_four_digits(tmp_path):
    """Only an exact same 4-digit SIC peers with the long candidate."""
    fetch = _FakeFetch(_pages())
    edgar = _FakeEdgar({"0000000001": "7372"})
    records = {r.ticker: r for r in U.load_universes(
        cache_dir=tmp_path, fetch=fetch, today=TODAY,
        edgar_client=edgar, with_sic=True)}

    long_sic = records[SP500_SYMS[0]].sic4
    assert long_sic == "7372"

    def cand(symbol, sic4):
        return S.ShortPeerCandidate(symbol=symbol, sic4=sic4, gap=0.005,
                                    prev_close=50.0,
                                    median_dollar_volume=50_000_000.0)

    # prefix / truncation / zero-stripped variants are NOT matches
    peers = [cand("PREFIX", "737"), cand("LONGER", "73720"),
             cand("OTHER", "7371"), cand("ZEROS", "0721"), cand("EXACT", "7372")]
    chosen = S.select_short_peer(peers, long_symbol="LONG",
                                 long_sic4=long_sic)
    assert chosen is not None and chosen.symbol == "EXACT"
    # with no exact 4-digit match there is no peer at all
    assert S.select_short_peer(peers[:4], long_symbol="LONG",
                               long_sic4=long_sic) is None


def test_sic4_from_cached_universes_is_stable(tmp_path):
    """SIC4 comes from the edgar client, not from the cached membership file."""
    fetch = _FakeFetch(_pages())
    U.load_universes(cache_dir=tmp_path, fetch=fetch, today=TODAY, with_sic=True)
    payload = json.loads((tmp_path / "sp500_members.json").read_text(encoding="utf-8"))
    # cache rows are only [symbol, cik]: no sic4 field is stored
    assert payload["rows"][0] == [SP500_SYMS[0], "0000000001"]


# ---------------------------------------------------------------------------
# SEC ticker -> CIK backfill (Wikipedia S&P 400 table has no CIK column)
# ---------------------------------------------------------------------------
def _wiki_html_no_cik(symbols):
    """Wikipedia S&P 400 shape: Symbol / Security / GICS Sector, no CIK."""
    rows = ["<table>",
            "<tr><th>Symbol</th><th>Security</th><th>GICS Sector</th></tr>"]
    for i, sym in enumerate(symbols):
        rows.append(
            f"<tr><td>{sym}</td><td>Company {i}</td><td>Industrials</td></tr>")
    rows.append("</table>")
    return "<html><body>" + "".join(rows) + "</body></html>"


def _sec_tickers_json(pairs):
    """SEC company_tickers.json shape: {"0": {cik_str, ticker, title}}."""
    return json.dumps({
        str(i): {"cik_str": cik, "ticker": ticker, "title": ticker}
        for i, (ticker, cik) in enumerate(pairs)
    })


SP400_NO_CIK = ["MOG.A", "BRK.B"] + SP400_SYMS[2:]


def _no_cik_pages():
    return {
        ("wikipedia", U.WIKIPEDIA_500_URL): _wiki_html(SP500_SYMS),
        ("wikipedia", U.WIKIPEDIA_400_URL): _wiki_html_no_cik(SP400_NO_CIK),
    }


def _sec_pairs_for_sp400():
    pairs = []
    for i, sym in enumerate(SP400_NO_CIK):
        # SEC writes share classes with a hyphen (MOG-A, BRK-B)
        pairs.append((sym.replace(".", "-"), 700000 + i))
    return pairs


def test_sp400_rows_without_cik_column_get_ciks_from_sec_ticker_map(tmp_path):
    fetch = _FakeFetch(_no_cik_pages())
    calls = []

    def sec_fetch():
        calls.append(U.SEC_COMPANY_TICKERS_URL)
        return _sec_tickers_json(_sec_pairs_for_sp400())

    records = {r.ticker: r for r in U.load_universes(
        cache_dir=tmp_path, fetch=fetch, today=TODAY, sec_fetch=sec_fetch)}
    sp400 = [r for r in records.values() if r.in_index(U.SP400)]
    assert len(sp400) == 400
    assert all(r.cik and len(r.cik) == 10 and r.cik.isdigit() for r in sp400)
    # dot share classes on Wikipedia match hyphen share classes at the SEC
    assert records["MOG.A"].cik == f"{700000:010d}"
    assert records["BRK.B"].cik == f"{700001:010d}"
    assert records[SP400_SYMS[2]].cik == f"{700002:010d}"
    assert len(calls) == 1
    # the SEC list is cached next to the universe lists
    assert (tmp_path / U.SEC_TICKERS_CACHE_FILE).exists()
    # S&P 500 CIKs from Wikipedia are kept as-is
    assert records[SP500_SYMS[0]].cik == "0000000001"


def test_backfilled_cik_is_used_for_sic_lookup(tmp_path):
    fetch = _FakeFetch(_no_cik_pages())
    sec_fetch = lambda: _sec_tickers_json(_sec_pairs_for_sp400())
    edgar = _FakeEdgar({f"{700000:010d}": "3728"})
    records = {r.ticker: r for r in U.load_universes(
        cache_dir=tmp_path, fetch=fetch, today=TODAY, sec_fetch=sec_fetch,
        edgar_client=edgar, with_sic=True)}
    assert records["MOG.A"].cik == f"{700000:010d}"
    assert records["MOG.A"].sic4 == "3728"
    assert f"{700000:010d}" in edgar.queried


class _FakeEdgarWithMap(_FakeEdgar):
    def __init__(self, sic_by_cik, cik_map):
        super().__init__(sic_by_cik)
        self._map = cik_map
        self.map_calls = 0

    def cik_map(self, today=None):
        self.map_calls += 1
        return dict(self._map)


def test_backfill_prefers_edgar_client_ticker_map(tmp_path):
    fetch = _FakeFetch(_no_cik_pages())
    edgar = _FakeEdgarWithMap({}, {"MOG-A": "0000123456", "BRK-B": 1067983})

    def sec_fetch():
        raise AssertionError("direct SEC fetch should not run when EDGAR map works")

    records = {r.ticker: r for r in U.load_universes(
        cache_dir=tmp_path, fetch=fetch, today=TODAY, sec_fetch=sec_fetch,
        edgar_client=edgar)}
    assert edgar.map_calls == 1
    assert records["MOG.A"].cik == "0000123456"
    assert records["BRK.B"].cik == "0001067983"
    # tickers absent from the SEC map stay without a CIK
    assert records[SP400_SYMS[2]].cik is None


def test_backfill_falls_back_to_stale_cached_sec_map_when_offline(tmp_path):
    fetch = _FakeFetch(_no_cik_pages())
    # sibling EDGAR cache written by edgar.py, from an earlier day
    cache_dir = tmp_path / "universes"
    cache_dir.mkdir()
    edgar_dir = tmp_path / "edgar"
    edgar_dir.mkdir()
    (edgar_dir / U.SEC_TICKERS_CACHE_FILE).write_text(json.dumps({
        "fetch_date": "2026-12-01",
        "payload": json.loads(_sec_tickers_json(_sec_pairs_for_sp400())),
    }), encoding="utf-8")

    def offline():
        raise OSError("offline")

    records = {r.ticker: r for r in U.load_universes(
        cache_dir=cache_dir, fetch=fetch, today=TODAY, sec_fetch=offline)}
    assert records["MOG.A"].cik == f"{700000:010d}"
    assert records["BRK.B"].cik == f"{700001:010d}"
    assert sum(1 for r in records.values() if r.in_index(U.SP400) and r.cik) == 400


def test_backfill_offline_with_no_cache_leaves_cik_missing_and_does_not_raise(tmp_path):
    fetch = _FakeFetch(_no_cik_pages())

    def offline():
        raise OSError("offline")

    records = {r.ticker: r for r in U.load_universes(
        cache_dir=tmp_path, fetch=fetch, today=TODAY, sec_fetch=offline)}
    sp400 = [r for r in records.values() if r.in_index(U.SP400)]
    assert len(sp400) == 400
    assert all(r.cik is None for r in sp400)
    assert records[SP500_SYMS[0]].cik == "0000000001"


def test_backfill_never_overwrites_a_cik_from_the_membership_source(tmp_path):
    fetch = _FakeFetch(_pages())

    def sec_fetch():
        raise AssertionError("no backfill needed when every row has a CIK")

    records = {r.ticker: r for r in U.load_universes(
        cache_dir=tmp_path, fetch=fetch, today=TODAY, sec_fetch=sec_fetch)}
    assert records[SP400_SYMS[0]].cik == "0000000001"


def test_normalize_ticker_folds_dots_and_hyphens():
    assert U.normalize_ticker(" brk.b ") == "BRK-B"
    assert U.normalize_ticker("BRK-B") == "BRK-B"
    assert U.normalize_ticker("mog.a") == "MOG-A"
