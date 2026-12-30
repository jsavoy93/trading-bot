"""XDATA-226 SEC EDGAR client: 8-K/8-K-A check, SIC4, ticker->CIK.

Standalone (no imports from ``src/`` or other experiments). Reads

  * https://www.sec.gov/files/company_tickers.json          (ticker -> CIK)
  * https://data.sec.gov/submissions/CIK{cik:010d}.json     (filings.recent)

Politeness: a User-Agent header on EVERY request (``EDGAR_USER_AGENT`` env,
project default otherwise), a minimum interval between requests (default
0.5 s), and a disk cache for every response (default
/root/trading-data/xdata226-paper/cache/edgar/, constant only) keyed by CIK +
fetch date with a 1-day TTL. A corrupt cache entry is quarantined (renamed
to ``<name>.corrupt-<timestamp>``) and the source is refetched; corruption
never crashes the caller.

x226 rule: ``has_recent_8k(cik, t_minus_1_date, t_date)`` is True iff
``filings.recent`` contains form 8-K or 8-K/A with ``filingDate`` equal to
t-1 OR t (the pair's entry day and the day before -- NOT the GFNEWS overnight
window).
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

CIK_MAP_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"

DEFAULT_USER_AGENT = "xdata226-paper-bot/1.0 (contact: xdata226@openclaw.local)"
USER_AGENT_ENV = "EDGAR_USER_AGENT"
DEFAULT_MIN_INTERVAL_S = 0.5
DEFAULT_CACHE_DIR = "/root/trading-data/xdata226-paper/cache/edgar/"

FORM_8K = ("8-K", "8-K/A")
CACHE_TTL_S = 24 * 3600          # one day
CIK_MAP_CACHE_FILE = "company_tickers.json"
CORRUPT_MARKER = ".corrupt-"

_ISO_FMT = "%Y-%m-%d"


class EdgarError(RuntimeError):
    """Raised when an EDGAR source is unavailable or unusable."""


def user_agent(env: Optional[Mapping[str, str]] = None) -> str:
    """User-Agent header value (env-overridable, project default otherwise)."""
    src = os.environ if env is None else env
    value = str(src.get(USER_AGENT_ENV, "") or "").strip()
    return value or DEFAULT_USER_AGENT


# ---------------------------------------------------------------------------
# HTTP (stdlib only; tests inject a fake fetch, never the network)
# ---------------------------------------------------------------------------
def http_get_text(url: str, agent: str, timeout: float = 15.0) -> str:
    """GET a URL's text body with the required User-Agent header."""
    req = urllib.request.Request(url, headers={
        "User-Agent": agent,
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        status = int(getattr(resp, "status", 200) or 200)
        if status != 200:
            raise EdgarError(f"HTTP {status}")
        return resp.read().decode("utf-8", "replace")


def _utc_today(clock: Callable[[], float]) -> date:
    return datetime.fromtimestamp(clock(), tz=timezone.utc).date()


def _quarantine(path: Path) -> Optional[Path]:
    """Rename a corrupt cache file; never raise."""
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        target = path.with_name(f"{path.name}{CORRUPT_MARKER}{stamp}")
        os.replace(path, target)
        return target
    except OSError:
        return None


def _coerce_cik(value: Any) -> Optional[str]:
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    try:
        return f"{int(text):010d}"
    except ValueError:
        digits = "".join(ch for ch in text if ch.isdigit())
        return f"{int(digits):010d}" if digits else None


class EdgarClient:
    """EDGAR submissions client with polite pacing and a disk cache."""

    def __init__(self, cache_dir: str | Path = DEFAULT_CACHE_DIR,
                 fetch: Optional[Callable[[str, str], str]] = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 min_interval: float = DEFAULT_MIN_INTERVAL_S,
                 agent: Optional[str] = None):
        self.cache_dir = Path(cache_dir)
        self._fetch = fetch or http_get_text
        self._clock = clock
        self._sleep = sleep
        self.min_interval = float(min_interval)
        self._agent = agent or user_agent()
        self._last_request = 0.0
        self._cik_map: Optional[dict[str, str]] = None

    # -- plumbing ----------------------------------------------------------
    def _pace(self) -> None:
        if self.min_interval <= 0:
            return
        now = self._clock()
        wait = self.min_interval - (now - self._last_request)
        if wait > 0:
            self._sleep(wait)
        self._last_request = self._clock()

    def _cache_path(self, name: str) -> Path:
        return self.cache_dir / name

    def _read_cache(self, path: Path, today: date) -> Optional[Any]:
        """Return a fresh, parseable cache payload or None (quarantines bad)."""
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _quarantine(path)
            return None
        if not isinstance(payload, dict):
            _quarantine(path)
            return None
        fetched = str(payload.get("fetch_date") or "")
        if fetched != today.isoformat():
            return None
        body = payload.get("payload")
        if body is None:
            return None
        return body

    def _write_cache(self, path: Path, payload: Any, today: date) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps({
                "fetch_date": today.isoformat(),
                "fetched_at": self._clock(),
                "payload": payload,
            }, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass

    def _get_json(self, url: str, cache_path: Path,
                  today: Optional[date] = None, *,
                  force_refresh: bool = False) -> Any:
        today = today or _utc_today(self._clock)
        if not force_refresh:
            cached = self._read_cache(cache_path, today)
            if cached is not None:
                return cached
        self._pace()
        try:
            text = self._fetch(url, self._agent)
        except Exception as exc:
            raise EdgarError(f"fetch {url}: {exc}") from exc
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise EdgarError(f"invalid JSON from {url}: {exc}") from exc
        self._write_cache(cache_path, payload, today)
        return payload

    # -- ticker -> CIK -----------------------------------------------------
    def cik_map(self, today: Optional[date] = None) -> dict[str, str]:
        """ticker ('.'->'-', upper) -> zero-padded 10-digit CIK string."""
        if self._cik_map is not None:
            return self._cik_map
        raw = self._get_json(CIK_MAP_URL,
                             self._cache_path(CIK_MAP_CACHE_FILE), today)
        if not isinstance(raw, dict) or not raw:
            raise EdgarError("company_tickers.json: empty or invalid")
        mapping: dict[str, str] = {}
        for row in raw.values():
            if not isinstance(row, dict):
                continue
            ticker = str(row.get("ticker") or "").replace(".", "-").upper()
            cik = _coerce_cik(row.get("cik_str"))
            if ticker and cik:
                mapping[ticker] = cik
        if not mapping:
            raise EdgarError("company_tickers.json: no usable rows")
        self._cik_map = mapping
        return mapping

    def cik_for_ticker(self, ticker: str) -> Optional[str]:
        return self.cik_map().get(str(ticker).strip().upper().replace(".", "-"))

    # -- submissions -------------------------------------------------------
    def submissions(self, cik: str | int,
                    today: Optional[date] = None, *,
                    force_refresh: bool = False) -> dict:
        """Full submissions JSON for a CIK (cached by CIK + fetch date).

        ``force_refresh=True`` skips the cache and always re-fetches (used
        only by the 9:31 ET 8-K re-check, which must not read the 08:30 ET
        copy); the fresh payload is still written back to the cache.
        """
        cik_str = _coerce_cik(cik)
        if cik_str is None:
            raise EdgarError(f"invalid CIK {cik!r}")
        url = SUBMISSIONS_URL.format(cik=int(cik_str))
        raw = self._get_json(url, self._cache_path(f"CIK{cik_str}.json"), today,
                             force_refresh=force_refresh)
        if not isinstance(raw, dict):
            raise EdgarError(f"submissions CIK{cik_str}: invalid JSON")
        return raw

    def filings_recent(self, cik: str | int,
                       today: Optional[date] = None, *,
                       force_refresh: bool = False) -> dict:
        recent = (self.submissions(cik, today,
                                   force_refresh=force_refresh)
                  .get("filings") or {}).get("recent")
        if not isinstance(recent, dict):
            raise EdgarError("submissions: no filings.recent")
        return recent

    def sic4(self, cik: str | int, today: Optional[date] = None) -> Optional[str]:
        """4-digit SIC code string from the submissions ``sic`` field."""
        raw = self.submissions(cik, today).get("sic")
        text = str(raw if raw is not None else "").strip()
        if not text:
            return None
        digits = "".join(ch for ch in text if ch.isdigit())
        if not digits:
            return None
        return digits.zfill(4)[-4:]

    def has_recent_8k(self, cik: str | int, t_minus_1_date: str | date,
                      t_date: str | date, today: Optional[date] = None, *,
                      force_refresh: bool = False) -> bool:
        """True iff an 8-K or 8-K/A was filed on t-1 or t (dates as ISO/date)."""
        wanted = {_as_iso(t_minus_1_date), _as_iso(t_date)}
        wanted.discard(None)
        if not wanted:
            return False
        recent = self.filings_recent(cik, today, force_refresh=force_refresh)
        forms = recent.get("form") or []
        dates = recent.get("filingDate") or []
        for i, form in enumerate(forms):
            if str(form).strip().upper() not in FORM_8K:
                continue
            filed = str(dates[i]).strip() if i < len(dates) else ""
            if filed in wanted:
                return True
        return False


def _as_iso(value: str | date | None) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], _ISO_FMT).date().isoformat()
    except ValueError:
        return None
