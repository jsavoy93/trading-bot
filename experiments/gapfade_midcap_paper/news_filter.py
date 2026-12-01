"""GFNEWS-002 — no-overnight-news entry filter for the GAPFADE paper trial.

A gap-down candidate for entry session day ``e`` is NEWS (skip it) when
either happened inside the freeze window

    [16:00 ET on the prior TRADING day e-1 , 09:30 ET on e]   (both ends in)

    (A) SEC EDGAR: any issuer filing in ``filings.recent`` whose
        ``acceptanceDateTime`` falls in the window, EXCEPT the routine
        forms in ``EXCLUDED_FORMS`` (3/4/5/144 and variants, 13F*).
    (B) Yahoo analyst action with ``Action.lower() == "down"`` or
        ``priceTargetAction.lower() == "lowers"`` whose ``GradeDate``
        (naive => UTC) is in the window, OR whose ET calendar date is e.

Fail-closed policy (a TIGHTER filter; never relaxes any BUY threshold):

* a source that cannot be READ for a candidate (HTTP/transport error,
  timeout, non-200, invalid JSON, yfinance exception) -> SKIP the name
  (``news_source_unreadable_sec`` / ``news_source_unreadable_analyst``);
* a CIK map that cannot be read -> every candidate that needs it is
  skipped (``news_source_unreadable_cik_map``);
* a source that WAS read and simply has no row for the name (no CIK
  mapping with a successful map fetch, or a successful but empty
  ``upgrades_downgrades``) -> NO-NEWS (frozen research rule): allow.

Live sources (usable ~09:20 ET, morning pass window 09:20-09:28 ET):
  * https://www.sec.gov/files/company_tickers.json (cached, short TTL)
  * https://data.sec.gov/submissions/CIK{cik:010d}.json (filings.recent only)
  * yfinance Ticker(sym).upgrades_downgrades
SEC fair-access rules require a descriptive User-Agent with a contact
email and polite pacing; both live in this module's constants.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from experiments.gapfade_midcap_paper import rules

ET = ZoneInfo("America/New_York")

CIK_MAP_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
# SEC fair-access policy: identify the bot and give a contact address.
USER_AGENT = "gapfade-midcap-paper-bot/1.0 (contact: jpsavoy93@gmail.com)"
SEC_MIN_INTERVAL_S = 0.12        # polite: ~8 req/s max, below SEC's 10/s
CIK_CACHE_FILE = "sec_cik_map.json"
CIK_CACHE_TTL_S = 12 * 3600

EXCLUDED_FORMS = frozenset({
    "3", "4", "5", "144", "3/A", "4/A", "5/A",
    "13F-HR", "13F-HR/A", "13F-NT",
})

OPEN_ET = dtime(9, 30)           # session day e open (window end)
NEWS_START_ET = dtime(16, 0)     # prior trading day close (window start)

# GFNEWS-002 review fix: the whole morning news check must finish BEFORE the
# 09:28 ET OPG submission deadline. Once the clock reaches this time every
# still-unchecked candidate is unreadable -> skipped (fail closed).
NEWS_CHECK_DEADLINE_ET = dtime(9, 26)
REASON_UNREADABLE_DEADLINE = "news_source_unreadable_deadline"
# One yfinance call must never hang the morning pass: bounded per-call time.
YF_CALL_TIMEOUT_S = 20.0

REASON_SEC = "overnight_news_sec"
REASON_ANALYST = "overnight_news_analyst"
REASON_BOTH = "overnight_news_sec_and_analyst"
REASON_UNREADABLE_SEC = "news_source_unreadable_sec"
REASON_UNREADABLE_ANALYST = "news_source_unreadable_analyst"
REASON_UNREADABLE_CIK = "news_source_unreadable_cik_map"


class _AnalystFetchTimeout(Exception):
    """The analyst fetch exceeded its bounded per-call time."""


class NewsSourceUnreadable(Exception):
    """A news source could not be read for this candidate (fail closed)."""


# --- window --------------------------------------------------------------
def prior_trading_day(day: date, trading_days: list[date]) -> date:
    """The trading day before `day` in `trading_days` (Monday -> Friday).

    Falls back to the previous calendar weekday when the list has no
    earlier day (a bare/minimal calendar), never to "yesterday" blindly.
    """
    try:
        day = rules.parse_date(day)
    except Exception:
        pass
    days = sorted({rules.parse_date(d) for d in (trading_days or [])
                   if d is not None})
    if day in days:
        i = days.index(day)
        if i > 0:
            return days[i - 1]
    prev = day - timedelta(days=1)
    while prev.weekday() >= 5:        # skip Sat/Sun
        prev -= timedelta(days=1)
    return prev


def news_window(day: date, trading_days: list[date]) -> tuple[datetime, datetime]:
    """[16:00 ET prior trading day, 09:30 ET session day] inclusive."""
    day = rules.parse_date(day)
    start_day = prior_trading_day(day, trading_days)
    start = datetime.combine(start_day, NEWS_START_ET, tzinfo=ET)
    end = datetime.combine(day, OPEN_ET, tzinfo=ET)
    return start, end


def _parse_utc(value) -> datetime | None:
    """Parse an ISO acceptance timestamp (UTC, may end in Z). None if bad."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# --- (A) SEC filings -----------------------------------------------------
def sec_filing_is_news(filings_recent: dict, day: date,
                       trading_days: list[date]) -> tuple[bool, dict | None]:
    """Any non-excluded filing accepted inside the window.

    Returns (is_news, evidence) where evidence is
    {"form", "acceptanceDateTime"} of the first matching filing.
    A filing row with a missing/unparseable acceptance time is ignored.
    """
    start, end = news_window(day, trading_days)
    forms = (filings_recent or {}).get("form") or []
    stamps = (filings_recent or {}).get("acceptanceDateTime") or []
    for i, form in enumerate(forms):
        ts = _parse_utc(stamps[i] if i < len(stamps) else None)
        if ts is None:
            continue
        if str(form).strip() in EXCLUDED_FORMS:
            continue
        when_et = ts.astimezone(ET)
        if start <= when_et <= end:
            return True, {"form": str(form).strip(),
                          "acceptanceDateTime": str(stamps[i])}
    return False, None


# --- (B) analyst actions -------------------------------------------------
def analyst_rows_are_news(rows, day: date,
                          trading_days: list[date]) -> tuple[bool, dict | None]:
    """`rows`: iterable of dicts with GradeDate / Action / priceTargetAction.

    A downgrade ("down") or a price-target cut ("lowers", any case) is
    news when its ET timestamp is in the window OR its ET calendar date
    is the session day. Naive GradeDate is treated as UTC.
    """
    start, end = news_window(day, trading_days)
    session = rules.parse_date(day)
    for row in rows or ():
        try:
            action = str(row.get("Action") or "").strip().lower()
            pt_action = str(row.get("priceTargetAction") or "").strip().lower()
        except AttributeError:
            continue
        if not (action == "down" or pt_action == "lowers"):
            continue
        raw = row.get("GradeDate")
        ts = _parse_utc(raw if raw is not None else row.get("gradeDate"))
        if ts is None:            # unparseable row: ignore it (bad row only)
            continue
        when_et = ts.astimezone(ET)
        if start <= when_et <= end or when_et.date() == session:
            return True, {"grade_date": str(raw), "action": action or pt_action}
    return False, None


# --- live fetchers (injectable for tests: no network in unit tests) ------
def _http_get_json(url: str, timeout: float = 15.0):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:   # nosec B310
        if getattr(resp, "status", 200) != 200:
            raise NewsSourceUnreadable(f"HTTP {getattr(resp, 'status', '?')}")
        body = resp.read()
    return json.loads(body)


class SecClient:
    """CIK map (cached) + per-CIK submissions, with polite pacing."""

    def __init__(self, cache_dir: str | Path | None = None,
                 fetch_json=None, clock=None, min_interval: float = SEC_MIN_INTERVAL_S):
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.fetch_json = fetch_json or _http_get_json
        self.clock = clock or time.time
        self.min_interval = min_interval
        self._last = 0.0
        self._cik_by_ticker: dict[str, int] | None = None

    def _pace(self):
        wait = self.min_interval - (self.clock() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = self.clock()

    # CIK map -------------------------------------------------------------
    def cik_map(self) -> dict[str, int]:
        """ticker ('.'->'-') -> CIK int. Raises NewsSourceUnreadable."""
        if self._cik_by_ticker is not None:
            return self._cik_by_ticker
        path = self.cache_dir / CIK_CACHE_FILE if self.cache_dir else None
        now = self.clock()
        if path is not None:
            try:
                cached = json.loads(path.read_text(encoding="utf-8"))
                if (isinstance(cached, dict)
                        and now - float(cached.get("fetched_at", 0)) < CIK_CACHE_TTL_S
                        and isinstance(cached.get("map"), dict)):
                    self._cik_by_ticker = {k: int(v)
                                           for k, v in cached["map"].items()}
                    return self._cik_by_ticker
            except (OSError, ValueError, TypeError):
                pass
        self._pace()
        try:
            raw = self.fetch_json(CIK_MAP_URL)
        except NewsSourceUnreadable:
            raise
        except Exception as exc:                  # transport/JSON/timeout
            raise NewsSourceUnreadable(f"CIK map: {exc}") from exc
        if not isinstance(raw, dict) or not raw:
            raise NewsSourceUnreadable("CIK map: empty or invalid JSON")
        mapping: dict[str, int] = {}
        try:
            for row in raw.values():
                ticker = str(row["ticker"]).replace(".", "-").upper()
                mapping[ticker] = int(row["cik_str"])
        except (KeyError, TypeError, ValueError) as exc:
            raise NewsSourceUnreadable(f"CIK map: bad row ({exc})") from exc
        if not mapping:
            raise NewsSourceUnreadable("CIK map: no usable rows")
        self._cik_by_ticker = mapping
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(
                    {"fetched_at": now, "map": mapping}, sort_keys=True),
                    encoding="utf-8")
            except OSError:
                pass
        return mapping

    # submissions ---------------------------------------------------------
    def filings_recent(self, cik: int) -> dict:
        self._pace()
        try:
            raw = self.fetch_json(SUBMISSIONS_URL.format(cik=cik))
        except NewsSourceUnreadable:
            raise
        except Exception as exc:
            raise NewsSourceUnreadable(f"submissions CIK{cik:010d}: "
                                       f"{exc}") from exc
        recent = (raw or {}).get("filings", {}).get("recent") \
            if isinstance(raw, dict) else None
        if not isinstance(recent, dict):
            raise NewsSourceUnreadable("submissions: no filings.recent")
        return recent


def yf_analyst_rows(symbol: str) -> list[dict]:
    """Live analyst rows via yfinance (import local: tests need no package)."""
    import yfinance
    ticker = yfinance.Ticker(symbol)
    df = ticker.upgrades_downgrades
    if df is None:
        return []
    rows = []
    for idx, row in df.iterrows():
        rows.append({
            "GradeDate": idx.to_pydatetime() if hasattr(idx, "to_pydatetime")
            else idx,
            "Action": row.get("Action"),
            "priceTargetAction": row.get("priceTargetAction"),
        })
    return rows


# --- orchestration -------------------------------------------------------
@dataclass
class NewsVerdict:
    is_news: bool
    reason: str | None = None
    evidence: dict | None = None


def _fetch_with_timeout(fetch, symbol: str,
                        timeout_s: float = YF_CALL_TIMEOUT_S):
    """Run one analyst fetch in a daemon thread; a hang => unreadable.

    The worker thread is abandoned (daemon) so a stuck network call can
    never block the morning pass past the deadline.
    """
    import threading
    box: dict = {}

    def _run():
        try:
            box["rows"] = fetch(symbol)
        except BaseException as exc:          # surfaced to the caller
            box["exc"] = exc

    th = threading.Thread(target=_run, name=f"gfnews-yf-{symbol}",
                          daemon=True)
    th.start()
    th.join(timeout_s)
    if th.is_alive():
        raise _AnalystFetchTimeout(
            f"{symbol}: analyst fetch exceeded {timeout_s:g}s")
    if "exc" in box:
        raise box["exc"]
    return box.get("rows")


def evaluate_symbol(symbol: str, day: date, trading_days: list[date],
                    sec: SecClient, analyst_fetch=None,
                    cik_map_failed: bool = False,
                    try_analyst: bool = True,
                    analyst_timeout_s: float = YF_CALL_TIMEOUT_S,
                    ) -> NewsVerdict:
    """Run both legs for one candidate. Fail closed on unreadable sources.

    `cik_map_failed=True` means the shared CIK map fetch already failed
    this pass: the SEC leg is unreadable for this name.
    """
    sym = str(symbol).strip().upper()
    sec_reason = None
    sec_evidence = None
    analyst_reason = None
    analyst_evidence = None

    # (A) SEC — only possible when the CIK map was readable
    unreadable = []
    if cik_map_failed:
        unreadable.append(REASON_UNREADABLE_CIK)
    else:
        try:
            cik = sec.cik_map().get(sym.replace(".", "-"))
            if cik is not None:
                recent = sec.filings_recent(cik)
                hit, ev = sec_filing_is_news(recent, day, trading_days)
                if hit:
                    sec_reason = REASON_SEC
                    sec_evidence = ev
        except NewsSourceUnreadable as exc:
            print(f"news_filter: {sym}: SEC unreadable ({exc}); skipping",
                  file=__import__("sys").stderr)
            unreadable.append(REASON_UNREADABLE_SEC)

    # (B) analyst
    if try_analyst:
        fetch = analyst_fetch or yf_analyst_rows
        try:
            rows = _fetch_with_timeout(fetch, sym.replace(".", "-"),
                                       timeout_s=analyst_timeout_s)
            if rows is None:
                raise NewsSourceUnreadable("empty/None result")
            hit, ev = analyst_rows_are_news(list(rows), day, trading_days)
            if hit:
                analyst_reason = REASON_ANALYST
                analyst_evidence = ev
        except Exception as exc:
            print(f"news_filter: {sym}: analyst source unreadable ({exc}); "
                  "skipping", file=__import__("sys").stderr)
            unreadable.append(REASON_UNREADABLE_ANALYST)

    if unreadable:
        # fail closed takes precedence over a confirmed news hit
        return NewsVerdict(True, unreadable[0],
                           {"sec": sec_evidence, "analyst": analyst_evidence})
    if sec_reason and analyst_reason:
        return NewsVerdict(True, REASON_BOTH,
                           {"sec": sec_evidence, "analyst": analyst_evidence})
    if sec_reason:
        return NewsVerdict(True, REASON_SEC, sec_evidence)
    if analyst_reason:
        return NewsVerdict(True, REASON_ANALYST, analyst_evidence)
    return NewsVerdict(False, None, None)


def filter_candidates(candidates: list[str], day: date,
                      trading_days: list[date], sec: SecClient,
                      analyst_fetch=None, try_analyst: bool = True,
                      clock=None,
                      deadline: dtime = NEWS_CHECK_DEADLINE_ET,
                      analyst_timeout_s: float = YF_CALL_TIMEOUT_S,
                      ) -> tuple[list[str], dict[str, NewsVerdict]]:
    """Split candidates into (allowed, {skipped_symbol: verdict}).

    Shares one CIK map load; a map failure marks every name that needs it
    unreadable (fail closed) without N redundant fetches.

    `clock` (optional, callable -> aware datetime in ET) bounds the whole
    check: once the clock reaches `deadline` (default 09:26 ET) every
    still-unchecked candidate is skipped as
    ``news_source_unreadable_deadline`` (fail closed).
    """
    cik_map_failed = False
    try:
        sec.cik_map()
    except NewsSourceUnreadable as exc:
        print(f"news_filter: CIK map unreadable ({exc}); skipping all "
              "remaining candidates (fail closed)",
              file=__import__("sys").stderr)
        cik_map_failed = True
    skipped: dict[str, NewsVerdict] = {}
    allowed: list[str] = []
    for sym in candidates:
        if clock is not None:
            try:
                now_et = clock()
                reached = (now_et.hour, now_et.minute) >= \
                    (deadline.hour, deadline.minute)
            except Exception:                # unreadable clock: fail closed
                reached = True
            if reached:
                print(f"news_filter: {sym}: news-check deadline reached; "
                      "skipping remaining unchecked candidates "
                      "(fail closed)", file=__import__("sys").stderr)
                skipped[sym] = NewsVerdict(True, REASON_UNREADABLE_DEADLINE,
                                           None)
                continue
        v = evaluate_symbol(sym, day, trading_days, sec,
                            analyst_fetch=analyst_fetch,
                            cik_map_failed=cik_map_failed,
                            try_analyst=try_analyst,
                            analyst_timeout_s=analyst_timeout_s)
        if v.is_news:
            skipped[sym] = v
        else:
            allowed.append(sym)
    return allowed, skipped
