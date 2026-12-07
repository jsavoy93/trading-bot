#!/usr/bin/env python3
"""ALPACA-FREE-DATA-2c: read-only compare of historical bars, plus vs basic.

Issues market-DATA GETs only (``GET /v2/stocks/bars``). It never imports a
trading client, never places orders and never writes to any DB/state; the
only file it may write is an optional report under /tmp (``--report``).
Default output goes to stdout.

Usage::

    python scripts/compare_data_plans.py --symbols AAPL,MSFT,SPY --days 60

Credentials come from ``ALPACA_API_KEY`` / ``ALPACA_API_SECRET`` (a local
``.env`` is loaded quietly if present, values are never printed). Missing
credentials exit 2 before any network call.

NOTE: on a key with real-time SIP entitlement the two sides can be
identical; the free-plan 15-min delay can only be observed with a real
Basic key.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _p in (os.path.join(_ROOT, "src"), _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import requests  # noqa: E402

from data import alpaca_data_plan  # noqa: E402

DATA_URL = "https://data.alpaca.markets/v2/stocks/bars"
DEFAULT_SYMBOLS = ("AAPL", "MSFT", "SPY")
DEFAULT_DAYS = 60
DEFAULT_TIMEFRAME = "1Day"
VERDICT_NOTE = ("On a key with real-time SIP entitlement the two sides can be "
                "identical; the free-plan 15-min delay can only be observed "
                "with a real Basic key.")


def load_credentials(env: Optional[Dict[str, str]] = None) -> Tuple[str, str]:
    """Return (key, secret) from the environment; raises LookupError if absent."""
    src = os.environ if env is None else env
    key = (src.get("ALPACA_API_KEY") or "").strip()
    secret = (src.get("ALPACA_API_SECRET") or "").strip()
    if not key or not secret:
        raise LookupError(
            "missing ALPACA_API_KEY / ALPACA_API_SECRET in the environment; "
            "nothing was requested (exit 2)")
    return key, secret


_DOTENV_ALLOW = ("ALPACA_API_KEY", "ALPACA_API_SECRET")


def load_dotenv(path: Optional[str] = None, env: Optional[Dict[str, str]] = None) -> None:
    """Fill ONLY missing ALPACA_API_KEY/ALPACA_API_SECRET from local .env (values not logged)."""
    src = os.environ if env is None else env
    env_path = path or os.path.join(_ROOT, ".env")
    try:
        with open(env_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k in _DOTENV_ALLOW and k not in src:
                    src[k] = v
    except OSError:
        pass


def _fetch_pages(get, key: str, secret: str, params: Dict[str, Any],
                 now: datetime) -> Dict[str, List[Dict[str, Any]]]:
    """Paged GET via ``get`` (injectable); returns {symbol: [bars]}."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    token = None
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    for _ in range(50):
        p = dict(params)
        p["limit"] = 10000
        if token:
            p["page_token"] = token
        resp = get(DATA_URL, params=p, headers=headers, timeout=30)
        if getattr(resp, "status_code", None) != 200:
            raise RuntimeError(f"bars request failed: HTTP {getattr(resp, 'status_code', '?')}")
        payload = resp.json() if hasattr(resp, "json") else json.loads(resp.text)
        for sym, rows in (payload.get("bars") or {}).items():
            out.setdefault(sym, []).extend(rows)
        token = payload.get("next_page_token")
        if not token:
            break
    return out


def fetch_plus(get, key: str, secret: str, symbols: List[str], params: Dict[str, Any],
               now: datetime) -> Dict[str, List[Dict[str, Any]]]:
    """Plus style: one direct multi-symbol request per page, params untouched."""
    base = dict(params)
    base["symbols"] = ",".join(symbols)
    # Plus side is forced to Plus: params untouched, no feed, no end clamp,
    # regardless of ALPACA_DATA_PLAN in the process env / .env.
    return _fetch_pages(get, key, secret, base, now)


def fetch_basic(get, key: str, secret: str, symbols: List[str], params: Dict[str, Any],
                now: datetime) -> Dict[str, List[Dict[str, Any]]]:
    """Basic style: bars_params under ALPACA_DATA_PLAN=basic inside this process."""
    from unittest.mock import patch

    with patch.dict(os.environ, {"ALPACA_DATA_PLAN": "basic"}):
        base = dict(params)
        result = alpaca_data_plan.fetch_multi_bars(
            get, DATA_URL, {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
            symbols, base, chunk_size=100, retry=True, now=now)
    return result.get("bars", {})


def _close(row: Dict[str, Any]) -> Optional[float]:
    v = row.get("c")
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _volume(row: Dict[str, Any]) -> Optional[float]:
    v = row.get("v")
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def diff_symbol(plus_rows: List[Dict[str, Any]],
                basic_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Pure diff math for one symbol (no I/O)."""
    plus_map = {r.get("t"): r for r in plus_rows or []}
    basic_map = {r.get("t"): r for r in basic_rows or []}
    common = sorted(set(plus_map) & set(basic_map))
    close_diffs: List[float] = []
    vol_pct_diffs: List[float] = []
    last_rows: List[Dict[str, Any]] = []
    for t in common:
        pc, bc = _close(plus_map[t]), _close(basic_map[t])
        if pc is not None and bc is not None:
            close_diffs.append(abs(pc - bc))
        pv, bv = _volume(plus_map[t]), _volume(basic_map[t])
        if pv is not None and bv is not None:
            vol_pct_diffs.append(abs(pv - bv) / pv * 100.0 if pv else 0.0)
        last_rows.append({"t": t, "close_plus": pc, "close_basic": bc,
                          "vol_plus": pv, "vol_basic": bv})
    latest = None
    if plus_map and basic_map:
        pt = max(plus_map)
        bt = max(basic_map)
        latest = (pt != bt) or (close_diffs and abs((_close(plus_map[pt]) or 0)
                                                    - (_close(basic_map[bt]) or 0)) > 0)
    return {
        "plus_bars": len(plus_map),
        "basic_bars": len(basic_map),
        "plus_only": len(set(plus_map) - set(basic_map)),
        "basic_only": len(set(basic_map) - set(plus_map)),
        "common": len(common),
        "max_abs_close_diff": max(close_diffs) if close_diffs else 0.0,
        "mean_abs_close_diff": (sum(close_diffs) / len(close_diffs)) if close_diffs else 0.0,
        "max_vol_pct_diff": max(vol_pct_diffs) if vol_pct_diffs else 0.0,
        "mean_vol_pct_diff": (sum(vol_pct_diffs) / len(vol_pct_diffs)) if vol_pct_diffs else 0.0,
        "last3": last_rows[-3:],
        "latest_differs": bool(latest),
    }


def build_params(symbols: List[str], days: int, timeframe: str,
                 now: datetime) -> Dict[str, Any]:
    start = (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"symbols": ",".join(symbols), "timeframe": timeframe,
            "start": start, "end": end, "adjustment": "raw"}


def render_report(symbols: Iterable[str], diffs: Dict[str, Dict[str, Any]],
                  timeframe: str, days: int) -> str:
    lines: List[str] = [f"compare_data_plans: timeframe={timeframe} days={days}"]
    identical = 0
    for sym in symbols:
        d = diffs[sym]
        if d["plus_bars"] == d["basic_bars"] and not d["plus_only"] and not d["basic_only"] \
                and d["max_abs_close_diff"] == 0.0 and d["max_vol_pct_diff"] == 0.0:
            identical += 1
        lines.append(
            f"{sym}: bars plus={d['plus_bars']} basic={d['basic_bars']} "
            f"plus_only={d['plus_only']} basic_only={d['basic_only']} "
            f"close|d| max={d['max_abs_close_diff']:.6f} mean={d['mean_abs_close_diff']:.6f} "
            f"vol%|d| max={d['max_vol_pct_diff']:.4f} mean={d['mean_vol_pct_diff']:.4f} "
            f"latest_differs={d['latest_differs']}")
        for row in d["last3"]:
            lines.append(
                f"  {row['t']} close_plus={row['close_plus']} close_basic={row['close_basic']} "
                f"vol_plus={row['vol_plus']} vol_basic={row['vol_basic']}")
    total = len(list(symbols)) if not isinstance(symbols, list) else len(symbols)
    verdict = "identical" if identical == total else f"{total - identical}/{total} differ"
    lines.append(f"verdict: plus vs basic {verdict}")
    lines.append(f"note: {VERDICT_NOTE}")
    return "\n".join(lines)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS),
                    help="comma-separated symbols (default AAPL,MSFT,SPY)")
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS)
    ap.add_argument("--timeframe", default=DEFAULT_TIMEFRAME)
    ap.add_argument("--report", default=None,
                    help="optional report path (must be under /tmp); default stdout")
    return ap.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    load_dotenv()
    try:
        key, secret = load_credentials()
    except LookupError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    if not symbols:
        print("no symbols given", file=sys.stderr)
        return 2
    now = datetime.now(timezone.utc)
    params = build_params(symbols, args.days, args.timeframe, now)
    plus = fetch_plus(requests.get, key, secret, symbols, params, now)
    basic = fetch_basic(requests.get, key, secret, symbols, params, now)
    diffs = {sym: diff_symbol(plus.get(sym, []), basic.get(sym, [])) for sym in symbols}
    report = render_report(symbols, diffs, args.timeframe, args.days)
    if args.report:
        if not os.path.abspath(args.report).startswith("/tmp/"):
            print("--report must be under /tmp", file=sys.stderr)
            return 2
        with open(args.report, "w", encoding="utf-8") as fh:
            fh.write(report + "\n")
    else:
        print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
