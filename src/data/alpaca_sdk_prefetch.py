"""ALPACA-DATA-PLAN basic mode: per-cycle multi-symbol bar prefetch.

One SDK request per chunk of <=100 symbols instead of one per symbol.
Fail-closed per chunk: a chunk that still fails after retries contributes
NO rows at all, and its symbols are reported in ``errors`` so the caller
can fall back to the existing per-symbol path. Never raises.

Plus mode callers must not use this module (``is_basic()`` gate lives in
``SmartTradingBot._prefetch_cycle_bars``).
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Set

import data.alpaca_data_plan as _data_plan

FETCH_STATS: Dict[str, int] = {"requests": 0}


def prefetch_bars_sdk(get_stock_bars: Callable[..., Any],
                      make_request: Callable[[List[str]], Any],
                      symbols: Any, chunk_size: int = 100,
                      on_request: Callable[[], None] = None,
                      ) -> Dict[str, Any]:
    """Fetch bars for ``symbols`` in chunks of ``chunk_size``.

    Each chunk is ONE ``get_stock_bars(make_request(chunk))`` call wrapped
    in ``call_limited_with_retry`` (429 => retried, paced and counted).
    Returns ``{"bars": {sym: [bar, ...]}, "errors": set(failed_symbols)}``.
    """
    out: Dict[str, List[Any]] = {}
    errors: Set[str] = set()

    def _is_429(exc: Any) -> bool:
        return getattr(exc, "status_code", None) == 429

    for chunk in _data_plan.chunked(symbols, chunk_size):
        try:
            def _call(c=chunk):
                if on_request is not None:
                    on_request()
                return get_stock_bars(make_request(c))
            barset = _data_plan.call_limited_with_retry(
                _call, is_rate_limited=_is_429)
            data = getattr(barset, "data", None) or {}
        except Exception as exc:  # fail closed: whole chunk
            logging.debug(f"prefetch chunk failed ({len(chunk)} syms): {exc}")
            errors.update(chunk)
            continue
        for sym in chunk:
            out[sym] = list(data.get(sym) or [])
    return {"bars": out, "errors": errors}
