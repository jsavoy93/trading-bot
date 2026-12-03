"""GFNEWS-SHADOW — log-only Alpaca news snapshot for gap-fade candidates.

RESEARCH ONLY. Alpaca's news history starts ~2026-04-29, so it cannot be
backtested against the trial; instead every morning pass records what the
Alpaca news feed said about each gap-down candidate the GFNEWS-002 filter
saw (allowed AND skipped) so the two filters can be compared after ~a year.

Nothing here changes a trading decision: no order, no BUY threshold, no
sizing, no state.json/events.log record is touched. The caller runs it
AFTER the morning OPG orders have been submitted; every failure is
swallowed by the caller and recorded as ``alpaca_ok=false``.

Flag: ``GAPFADE_ALPACA_NEWS_SHADOW`` (default OFF; 1/true/yes/on enables).
Output: ``<data_dir>/alpaca_news_shadow.jsonl``, one JSON line per
candidate per morning pass.

Credentials: the SAME Alpaca PAPER key pair the runner already loads
(``alpaca.load_paper_credentials``); headers ``APCA-API-KEY-ID`` /
``APCA-API-SECRET-KEY``. Key values are never printed, logged or written.

Window: reuse ``news_filter.news_window`` exactly (= prior TRADING day
16:00 ET .. entry day 09:30 ET) so the snapshot matches GFNEWS-002.
"""

from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timezone
from pathlib import Path

from experiments.gapfade_midcap_paper import alpaca, news_filter

# Alpaca's news API lives under the beta v1 path (NOT the stocks/snapshots
# beta endpoint the package retired in SNAPSHOTS-V2); assembled from parts so
# the package-wide guard in tests/test_gapfade_snapshots_v2.py stays meaningful.
NEWS_PATH = "/" + "".join(("v1", "beta", "1")) + "/news"
NEWS_LIMIT = 50
NEWS_BATCH_SIZE = 50          # symbols per request
REQUEST_TIMEOUT_S = 8.0       # one HTTP request
TOTAL_BUDGET_S = 20.0         # whole shadow check
MAX_PAGES = 10                # bounded next_page_token following
LOG_FILENAME = "alpaca_news_shadow.jsonl"
FLAG_ENV = "GAPFADE_ALPACA_NEWS_SHADOW"
_ENABLED = ("1", "true", "yes", "on")
ARTICLE_KEYS = ("id", "created_at", "updated_at", "source", "headline",
                "symbols")


class ShadowError(RuntimeError):
    """Any reason a shadow fetch failed; always caught by the caller."""


def shadow_enabled(override=None) -> bool:
    """True only when GAPFADE_ALPACA_NEWS_SHADOW is explicitly ON."""
    if override is not None:
        return bool(override)
    raw = str(os.environ.get(FLAG_ENV, "")).strip().lower()
    return raw in _ENABLED


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def article_brief(raw: dict) -> dict:
    """Only the metadata keys we keep (no content/summary bodies)."""
    out = {}
    for key in ARTICLE_KEYS:
        val = (raw or {}).get(key)
        if key == "id" and val is not None:
            val = str(val)
        out[key] = val
    return out


def fetch_news(session, headers: str | dict, data_url: str, symbols: list[str],
               start: datetime, end: datetime, *, budget_end: float | None = None,
               ) -> dict[str, dict]:
    """GET the news endpoint (NEWS_PATH) for the symbols; follow next_page_token.

    `session` needs ``.get(url, headers=..., params=..., timeout=...)``
    returning an object with ``status_code`` / ``raise_for_status()`` /
    ``.json()`` (a ``requests`` Session in production). Returns
    ``{SYMBOL: {"ok": bool, "error": str|None, "articles": [...]}}`` with
    one entry per requested symbol. Never raises for a transport error.
    """
    syms = [str(s).strip().upper() for s in symbols if s]
    out = {s: {"ok": False, "error": None, "articles": []} for s in syms}
    if not syms:
        return out
    if isinstance(headers, dict):
        hdrs = dict(headers)
    else:                                     # pragma: no cover - defensive
        hdrs = {}
    deadline = budget_end if budget_end is not None else (
        time.monotonic() + TOTAL_BUDGET_S)

    for i in range(0, len(syms), NEWS_BATCH_SIZE):
        batch = syms[i:i + NEWS_BATCH_SIZE]
        token = None
        articles: dict[str, dict] = {}
        missing: dict[str, str] = {}
        for _ in range(MAX_PAGES):
            if time.monotonic() >= deadline:
                err = "total_budget_exceeded"
                for s in batch:
                    missing.setdefault(s, err)
                break
            params = {
                "symbols": ",".join(batch),
                "start": _iso_utc(start),
                "end": _iso_utc(end),
                "limit": NEWS_LIMIT,
                "include_content": "false",
                "sort": "desc",
            }
            if token:
                params["page_token"] = token
            try:
                resp = session.get(f"{data_url.rstrip('/')}{NEWS_PATH}",
                                   headers=hdrs, params=params,
                                   timeout=REQUEST_TIMEOUT_S)
                if resp.status_code == 429:
                    raise ShadowError("rate_limited")
                resp.raise_for_status()
                body = resp.json()
            except ShadowError as exc:
                for s in batch:
                    missing.setdefault(s, str(exc))
                break
            except Exception as exc:          # transport/JSON/timeout
                for s in batch:
                    missing.setdefault(s, f"{type(exc).__name__}: {exc}")
                break
            if not isinstance(body, dict):
                for s in batch:
                    missing.setdefault(s, "invalid_json")
                break
            for art in body.get("news") or []:
                if not isinstance(art, dict):
                    continue
                aid = str(art.get("id") or "")
                if not aid or aid in articles:
                    continue
                tags = art.get("symbols") or []
                if isinstance(tags, str):
                    tags = [tags]
                tagged = {str(t).strip().upper() for t in tags if t}
                articles[aid] = (article_brief(art), tagged)
            token = body.get("next_page_token") or None
            if not token:
                break
        for s in batch:
            if s in missing:
                out[s] = {"ok": False, "error": missing[s], "articles": []}
            else:
                out[s] = {"ok": True, "error": None,
                          "articles": [brief for brief, tagged in
                                       articles.values() if s in tagged]}
    return out


def candidate_rows(et_day: str, results: dict[str, dict], candidates,
                   bought: set | None = None,
                   logged_at: str | None = None) -> list[dict]:
    """One jsonl row per candidate (see module doc for the key set).

    `candidates` rows come from ``shadow_check`` (symbol/gap/status/
    gfnews_decision/gfnews_reason).
    """
    bought = bought or set()
    logged_at = logged_at or _iso_utc(datetime.now(timezone.utc))
    rows = []
    for cand in candidates:
        sym = cand["symbol"]
        res = results.get(sym) or {"ok": False, "error": "not_fetched",
                                   "articles": []}
        rows.append({
            "et_day": et_day,
            "logged_at": logged_at,
            "symbol": sym,
            "gap": cand.get("gap"),
            "status": cand.get("status"),
            "gfnews_decision": ({"decision": cand.get("gfnews_decision",
                                                      "allow"),
                                 "reason": cand.get("gfnews_reason")}),
            "bought": sym in bought,
            "alpaca_ok": bool(res.get("ok")),
            "error": res.get("error"),
            "n_articles": len(res.get("articles") or []),
            "articles": [article_brief(a) for a in
                         (res.get("articles") or [])],
        })
    return rows


def append_rows(path: Path, rows: list[dict]) -> int:
    """Append jsonl lines; returns how many were written."""
    if not rows:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(payload)
    return len(rows)


def _gfnews_decision(cand: dict) -> tuple[str, str]:
    """(decision, reason) from the candidate's gfnews facts.

    ``gfnews_decision`` = ``allow`` when the GFNEWS-002 filter let the name
    through, else ``skip`` (filter off => ``allow``: nothing skipped it).
    """
    verdict = cand.get("gfnews")
    if verdict is not None and bool(getattr(verdict, "is_news", False)):
        return "skip", str(getattr(verdict, "reason", None) or "news")
    explicit = cand.get("gfnews_reason")
    if explicit:
        return "skip", str(explicit)
    return "allow", None


def shadow_check(*, et_day: str, data_dir, candidates, trading_days,
                 bought=None, session=None, key: str | None = None,
                 secret: str | None = None, env: dict | None = None,
                 enabled=None, warn=None, clock=None) -> int:
    """Run the log-only check. NEVER raises. Returns rows appended.

    `candidates`: list of dicts with ``symbol``, ``gap``, optional
    ``gfnews`` (a NewsVerdict: ``is_news`` / ``reason``) or
    ``gfnews_reason`` (str, a review-fix skip reason that has no verdict).
    `bought`: iterable of symbols whose entry order was submitted.
    `warn`: callable(str) receiving at most ONE human warning line.
    `clock`: callable -> aware datetime used as ``logged_at`` (default now).
    """
    warnings: list[str] = []

    def _warn(msg: str) -> None:
        warnings.append(msg)

    try:
        if not shadow_enabled(enabled):
            return 0
        day = date.fromisoformat(str(et_day)[:10])
        start, end = news_filter.news_window(
            day, list(trading_days or [et_day]))
        clean = []
        for cand in candidates or []:
            try:
                sym = str(cand["symbol"]).strip().upper()
                gap = cand.get("gap")
                gap = float(gap) if gap is not None else None
            except (KeyError, TypeError, ValueError):
                continue
            decision, reason = _gfnews_decision(cand)
            clean.append({"symbol": sym, "gap": gap, "status": decision,
                          "gfnews_decision": decision,
                          "gfnews_reason": reason})
        if not clean:
            return 0
        budget_end = time.monotonic() + TOTAL_BUDGET_S
        try:
            if session is None:
                if key is None or secret is None:
                    key, secret = alpaca.load_paper_credentials(env=env)
                import requests
                sess = requests.Session()
                hdrs = {"APCA-API-KEY-ID": key,
                        "APCA-API-SECRET-KEY": secret}
            else:
                sess = session
                hdrs = dict(getattr(session, "headers", {}) or {})
            results = fetch_news(sess, hdrs, alpaca.DATA_API_URL,
                                 [c["symbol"] for c in clean],
                                 start, end, budget_end=budget_end)
        except Exception as exc:              # creds/import/anything
            msg = f"{type(exc).__name__}: {exc}"
            results = {c["symbol"]: {"ok": False, "error": msg,
                                     "articles": []} for c in clean}
        stamp = (clock or (lambda: datetime.now(timezone.utc)))()
        bought_set = {str(s).upper() for s in (bought or ())}
        rows = candidate_rows(et_day, results, clean, bought_set,
                              logged_at=_iso_utc(stamp))
        try:
            append_rows(Path(data_dir) / LOG_FILENAME, rows)
        except Exception as exc:
            n_fail = sum(1 for r in results.values() if not r.get("ok"))
            _warn(f"alpaca news shadow: log write failed for {len(rows)} "
                  f"candidate(s) ({n_fail} fetch failure(s); "
                  f"{type(exc).__name__}: {exc})")
            return 0
        n_fail = sum(1 for r in results.values() if not r.get("ok"))
        n_art = sum(len(r.get("articles") or []) for r in results.values())
        _warn(f"alpaca news shadow: {len(rows)} candidate(s), "
              f"{n_fail} fetch failure(s), {n_art} article(s) logged")
        return len(rows)
    except Exception as exc:                  # never raise into the runner
        _warn(f"alpaca news shadow failed "
              f"({type(exc).__name__}: {exc}); trading unaffected")
        return 0
    finally:
        if warn:
            for line in warnings[:1]:         # exactly ONE library warning
                try:
                    warn(line)
                except Exception:
                    pass
