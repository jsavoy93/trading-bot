"""XDATA-226 universe providers: S&P 500 + S&P 400 current membership.

PRIMARY source is Wikipedia (``List_of_S%26P_500_companies`` /
``List_of_S%26P_400_companies``); FALLBACK is Slickcharts
(``slickcharts.com/sp500`` / ``sp400``). Symbol and CIK columns are parsed
from the HTML tables, sanity-checked by unique-symbol count (~500 / ~400, a
source outside its range is skipped) and cached on disk.

Cache: default /root/trading-data/xdata226-paper/cache/universes/ (constant
only; tests always pass ``tmp_path``). Freshly cached lists are reused the
same day; a cached list older than the staleness threshold (>10 days) is
REFUSED (``UniverseError``). A corrupt cache entry is quarantined (renamed
``<name>.corrupt-<timestamp>``) and refetched; corruption never crashes.

Output is pooled ``UniverseRecord`` rows: ticker, the set of index memberships
(``SP400`` / ``SP500``), CIK and SIC4 (from :mod:`edgar`, None before
refresh). ``shortable`` / ``easy_to_borrow`` are NOT part of the universe --
they come from the broker at trade time
(:meth:`experiments.xdata226_paper.alpaca_client.AlpacaPaperClient.asset_flags`).
"""

from __future__ import annotations

import io
import json
import re
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from experiments.xdata226_paper import edgar as edgar_mod

SP500 = "SP500"
SP400 = "SP400"
INDEX_LABELS = (SP500, SP400)

WIKIPEDIA_500_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
WIKIPEDIA_400_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_400_companies"
SLICKCHARTS_500_URL = "https://www.slickcharts.com/sp500"
SLICKCHARTS_400_URL = "https://www.slickcharts.com/sp400"

# (index, source-name, url) in resolution order: primary first, fallback second
SOURCES = {
    SP500: (("wikipedia", WIKIPEDIA_500_URL), ("slickcharts", SLICKCHARTS_500_URL)),
    SP400: (("wikipedia", WIKIPEDIA_400_URL), ("slickcharts", SLICKCHARTS_400_URL)),
}

# sanity thresholds (unique symbols per index list)
MIN_MEMBERS = {SP500: 450, SP400: 350}
MAX_MEMBERS = {SP500: 550, SP400: 450}

DEFAULT_CACHE_DIR = "/root/trading-data/xdata226-paper/cache/universes/"
MAX_AGE_DAYS = 10
CORRUPT_MARKER = ".corrupt-"

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0 Safari/537.36")
_SYM_RE = re.compile(r"[A-Z][A-Z0-9.\-]{0,6}")


class UniverseError(RuntimeError):
    """Raised when an index membership list is unavailable or stale."""


@dataclass(frozen=True)
class UniverseRecord:
    """One pooled universe row (SP500 and/or SP400 member)."""

    ticker: str
    indices: frozenset = field(default_factory=frozenset)  # {SP500, SP400}
    cik: Optional[str] = None
    sic4: Optional[str] = None

    def in_index(self, label: str) -> bool:
        return label in self.indices


def _clean_symbol(cell: str) -> Optional[str]:
    sym = cell.replace("\u00a0", " ").strip().upper()
    sym = re.sub(r"\s+", "", sym)
    if not sym or not _SYM_RE.fullmatch(sym):
        return None
    return sym


def _clean_cik(cell: Any) -> Optional[str]:
    digits = "".join(ch for ch in str(cell if cell is not None else "") if ch.isdigit())
    return digits.zfill(10) if digits else None


class _TableParser(HTMLParser):
    """Collect every table's rows of cells so a header row can be located."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._table: Optional[list[list[str]]] = None
        self._row: Optional[list[str]] = None
        self._cell: Optional[list[str]] = None
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None and self._table is not None:
            if any(c.strip() for c in self._row):
                self._table.append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            if self._table:
                self.tables.append(self._table)
            self._table = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def _rows_from_html(text: str, sym_header: str, cik_header: str
                    ) -> list[tuple[str, Optional[str]]]:
    """Extract (symbol, cik) pairs from the table holding both headers."""
    parser = _TableParser()
    parser.feed(text)
    parser.close()
    best: list[tuple[str, Optional[str]]] = []
    for rows in parser.tables:
        if not rows:
            continue
        head = [c.strip().lower() for c in rows[0]]
        sym_idx = head.index(sym_header) if sym_header in head else None
        cik_idx = head.index(cik_header) if cik_header in head else None
        if sym_idx is None:
            continue
        out: list[tuple[str, Optional[str]]] = []
        seen: set[str] = set()
        for row in rows[1:]:
            if sym_idx >= len(row):
                continue
            sym = _clean_symbol(row[sym_idx])
            if not sym or sym in seen:
                continue
            seen.add(sym)
            cik = _clean_cik(row[cik_idx]) if cik_idx is not None and cik_idx < len(row) else None
            out.append((sym, cik))
        if len(out) > len(best):
            best = out
    if not best:
        raise UniverseError(
            f"no table with {sym_header!r}/{cik_header!r} columns found")
    return sorted(best, key=lambda pair: pair[0])


def parse_wikipedia(text: str) -> list[tuple[str, Optional[str]]]:
    """Wikipedia list page -> (symbol, CIK) pairs."""
    return _rows_from_html(text, "symbol", "cik")


def parse_slickcharts(text: str) -> list[tuple[str, Optional[str]]]:
    """Slickcharts table -> (symbol, CIK) pairs when a CIK column exists."""
    return _rows_from_html(text, "symbol", "cik")


def parse_source(text: str, source: str) -> list[tuple[str, Optional[str]]]:
    if source == "wikipedia":
        return parse_wikipedia(text)
    if source == "slickcharts":
        return parse_slickcharts(text)
    if source == "cache":
        return _parse_cache_payload(text)
    raise UniverseError(f"unknown universe source {source!r}")


def _parse_cache_payload(text: str) -> list[tuple[str, Optional[str]]]:
    payload = json.loads(text)
    rows = payload.get("rows") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise UniverseError("cached universe list is empty")
    out: list[tuple[str, Optional[str]]] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or not row:
            continue
        sym = _clean_symbol(str(row[0]))
        if sym:
            cik = _clean_cik(row[1]) if len(row) > 1 and row[1] else None
            out.append((sym, cik))
    if not out:
        raise UniverseError("cached universe list has no usable rows")
    return out


def validate(rows: Iterable[tuple[str, Optional[str]]], index: str,
             source: str = "") -> list[tuple[str, Optional[str]]]:
    rows = list(rows)
    unique = {sym for sym, _ in rows}
    lo, hi = MIN_MEMBERS[index], MAX_MEMBERS[index]
    if not (lo <= len(unique) <= hi):
        raise UniverseError(
            f"{source or index} list has {len(unique)} unique symbols, "
            f"outside {lo}-{hi}; refusing it")
    return rows


def _download(_source: str, url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
        return resp.read().decode("utf-8", "replace")


def _utc_today(clock: Callable[[], float]) -> date:
    return datetime.fromtimestamp(clock(), tz=timezone.utc).date()


def _quarantine(path: Path) -> Optional[Path]:
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        target = path.with_name(f"{path.name}{CORRUPT_MARKER}{stamp}")
        path.replace(target)
        return target
    except OSError:
        return None


def _cache_path(cache_dir: Path, index: str) -> Path:
    return cache_dir / f"{index.lower()}_members.json"


def _read_cache(path: Path, index: str, max_age_days: float) -> Optional[list]:
    """Validated, fresh-enough cached rows, or None. Quarantines corruption."""
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _quarantine(path)
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
        _quarantine(path)
        return None
    try:
        rows = validate(_parse_cache_payload(path.read_text(encoding="utf-8")),
                        index, "cache")
    except UniverseError:
        _quarantine(path)
        return None
    fetched = str(payload.get("fetch_date") or "")
    try:
        fetched_day = date.fromisoformat(fetched)
    except ValueError:
        _quarantine(path)
        return None
    age_days = (datetime.now(timezone.utc).date() - fetched_day).total_seconds() / 86400.0 \
        if False else (datetime.now(timezone.utc).date() - fetched_day).days
    if age_days > max_age_days:
        raise UniverseError(
            f"{index} membership cache is {age_days} days old "
            f"(> {max_age_days}); refusing the stale copy in {path}")
    return rows


def _write_cache(path: Path, index: str, rows: list, today: date) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({
            "index": index,
            "fetch_date": today.isoformat(),
            "rows": [[sym, cik] for sym, cik in rows],
        }, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def load_index(index: str, cache_dir: str | Path = DEFAULT_CACHE_DIR,
               fetch: Optional[Callable[[str, str], str]] = None,
               today: Optional[date] = None,
               max_age_days: float = MAX_AGE_DAYS
               ) -> list[tuple[str, Optional[str]]]:
    """Current members of one index as validated (symbol, CIK) rows.

    Order: same-day cache, primary source, fallback source, fail closed.
    A stale cached copy (> max_age_days) is refused with UniverseError.
    """
    if index not in SOURCES:
        raise UniverseError(f"unknown index {index!r}")
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = _cache_path(cache_dir, index)
    today = today or _utc_today(time.time)
    fetcher = fetch or _download
    errors: list[str] = []

    cached = _read_cache(path, index, max_age_days)
    if cached is not None:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if str(payload.get("fetch_date")) == today.isoformat():
            return cached
        # cached but from an earlier day: refresh from source if possible,
        # otherwise let it fall through to the source loop below.
    for name, url in SOURCES[index]:
        try:
            text = fetcher(name, url)
            rows = validate(parse_source(text, name), index, name)
        except Exception as exc:                # network/parse/range -> next
            errors.append(f"{name}: {exc}")
            continue
        _write_cache(path, index, rows, today)
        return rows

    if cached is not None:
        return cached
    raise UniverseError(
        f"{index} membership unavailable from every source "
        f"({'; '.join(errors)}) and no usable cached copy in {cache_dir}")



SEC_COMPANY_TICKERS_URL = edgar_mod.CIK_MAP_URL
SEC_TICKERS_CACHE_FILE = "company_tickers.json"


def normalize_ticker(ticker: str) -> str:
    """Upper-case a ticker and fold share-class dots to hyphens (BRK.B -> BRK-B)."""
    return str(ticker or "").strip().upper().replace(".", "-")


def _mapping_from_sec_payload(raw: Any) -> dict[str, str]:
    """SEC company_tickers.json (or our cached wrapper) -> normalized ticker -> CIK."""
    if isinstance(raw, dict) and isinstance(raw.get("payload"), dict):
        raw = raw["payload"]
    if not isinstance(raw, dict):
        return {}
    mapping: dict[str, str] = {}
    for row in raw.values():
        if not isinstance(row, dict):
            continue
        ticker = normalize_ticker(str(row.get("ticker") or ""))
        cik = _clean_cik(row.get("cik_str"))
        if ticker and cik:
            mapping[ticker] = cik
    return mapping


def _read_sec_ticker_cache(path: Path) -> dict[str, str]:
    """Previously cached SEC ticker map, fresh or stale. Empty on any problem."""
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return _mapping_from_sec_payload(raw)


def _write_sec_ticker_cache(path: Path, raw: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps({
            "fetch_date": datetime.now(timezone.utc).date().isoformat(),
            "payload": raw.get("payload") if isinstance(raw, dict) and isinstance(raw.get("payload"), dict) else raw,
        }, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _download_sec_tickers() -> str:
    """Fetch SEC company_tickers.json with the same polite User-Agent as edgar.py."""
    return edgar_mod.http_get_text(
        SEC_COMPANY_TICKERS_URL, edgar_mod.user_agent(), timeout=60)


def load_sec_ticker_cik_map(cache_dir: str | Path,
                           edgar_client: Optional[Any] = None,
                           sec_fetch: Optional[Callable[[], str]] = None,
                           today: Optional[date] = None) -> dict[str, str]:
    """Normalized ticker -> 10-digit CIK from the free SEC ticker list.

    Order: the EDGAR client's own ticker map (same-day cache or polite
    fetch), a direct SEC fetch cached under ``cache_dir``, then any
    previously cached copy (local universes cache, or the sibling EDGAR
    cache) even if it is from an earlier day. Never raises: an empty map
    means constituents keep whatever CIK the membership source provided.
    """
    cache_dir = Path(cache_dir)
    local_cache = cache_dir / SEC_TICKERS_CACHE_FILE
    edgar_cache = cache_dir.parent / "edgar" / SEC_TICKERS_CACHE_FILE

    if edgar_client is not None and callable(getattr(edgar_client, "cik_map", None)):
        try:
            raw_map = edgar_client.cik_map(today=today)
        except Exception:
            raw_map = None
        if isinstance(raw_map, dict) and raw_map:
            mapping = {}
            for key, value in raw_map.items():
                ticker = normalize_ticker(str(key))
                cik = _clean_cik(value)
                if ticker and cik:
                    mapping[ticker] = cik
            if mapping:
                return mapping

    fetcher = sec_fetch or _download_sec_tickers
    try:
        raw = json.loads(fetcher())
        mapping = _mapping_from_sec_payload(raw)
        if mapping:
            _write_sec_ticker_cache(local_cache, raw)
            return mapping
    except Exception:
        pass

    for path in (local_cache, edgar_cache):
        mapping = _read_sec_ticker_cache(path)
        if mapping:
            return mapping
    return {}


def load_universes(cache_dir: str | Path = DEFAULT_CACHE_DIR,
                   fetch: Optional[Callable[[str, str], str]] = None,
                   today: Optional[date] = None,
                   max_age_days: float = MAX_AGE_DAYS,
                   edgar_client: Optional[Any] = None,
                   with_sic: bool = False,
                   sec_fetch: Optional[Callable[[], str]] = None
                   ) -> list[UniverseRecord]:
    """Pooled S&P 500 + S&P 400 rows (ticker, index set, CIK, SIC4).

    ``with_sic=True`` fills SIC4 via :mod:`edgar` (network/cached); when
    False (default) SIC4 stays None. shortable/easy_to_borrow are NOT here.

    Constituents whose membership source has no CIK (the Wikipedia S&P 400
    table has no CIK column) are backfilled from the SEC ticker list before
    the SIC lookup, so SIC4 and the 8-K check can run for them. A CIK that
    the membership source did provide is never overwritten.
    """
    sp500 = load_index(SP500, cache_dir, fetch, today, max_age_days)
    sp400 = load_index(SP400, cache_dir, fetch, today, max_age_days)
    pooled: dict[str, dict] = {}
    for label, rows in ((SP500, sp500), (SP400, sp400)):
        for sym, cik in rows:
            entry = pooled.setdefault(sym, {"indices": set(), "cik": None})
            entry["indices"].add(label)
            if cik and not entry["cik"]:
                entry["cik"] = cik
    if any(not entry["cik"] for entry in pooled.values()):
        sec_map = load_sec_ticker_cik_map(
            cache_dir, edgar_client=edgar_client, sec_fetch=sec_fetch, today=today)
        if sec_map:
            for sym, entry in pooled.items():
                if not entry["cik"]:
                    entry["cik"] = sec_map.get(normalize_ticker(sym))
    out: list[UniverseRecord] = []
    for sym in sorted(pooled):
        entry = pooled[sym]
        sic4 = None
        if with_sic and entry["cik"] and edgar_client is not None:
            try:
                sic4 = edgar_client.sic4(entry["cik"], today=today)
            except Exception:
                sic4 = None
        out.append(UniverseRecord(ticker=sym, indices=frozenset(entry["indices"]),
                                  cik=entry["cik"], sic4=sic4))
    return out
