"""GFNEWS-SHADOW — offline analyzer: does Alpaca news separate winners?

READ-ONLY. Joins ``<state-dir>/alpaca_news_shadow.jsonl`` (written by
``alpaca_news_shadow.shadow_check``) with the runner's own realised trades
(``<state-dir>/state.json`` -> ``closed`` for real entries) on
``(et_day, symbol)`` and, for names we actually BOUGHT, prints:

    count / avg NET RETURN / win rate   split by n_articles > 0 vs == 0

Net return uses the same model as ``report_pnl``: gross = (exit-entry)*qty,
net = gross - rules.round_trip_cost(entry*qty, cost_bps), and
net_return = net / (entry*qty). A win is net_return > 0.

It reads files only and writes NOTHING (the state store is loaded via
``StateStore.load``; ``save`` is never called).

Usage:
  python3 -m experiments.gapfade_midcap_paper.analyze_alpaca_news_shadow \
      [--state-dir DIR] [--shadow-jsonl FILE] [--cost-bps 27]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from experiments.gapfade_midcap_paper import rules
from experiments.gapfade_midcap_paper import state as state_mod
from experiments.gapfade_midcap_paper.alpaca_news_shadow import LOG_FILENAME

NO_NEWS = "n_articles==0"
HAS_NEWS = "n_articles>0"


def _num(value) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def load_shadow_rows(path) -> list[dict]:
    """Every jsonl row that parses (bad lines are skipped, never fatal)."""
    p = Path(path)
    if not p.exists():
        return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def latest_by_day_symbol(rows: list[dict]) -> dict[tuple, dict]:
    """Keep the last row per (et_day, symbol) — reruns append a fresh one."""
    out: dict[tuple, dict] = {}
    for row in rows:
        key = (str(row.get("et_day") or ""), str(row.get("symbol") or ""))
        out[key] = row
    return out


def trade_net_returns(state, cost_bps: float) -> list[dict]:
    """Real closed trades with net_return computed (same model as report_pnl)."""
    out = []
    for rec in (state.data.get("closed") or []):
        entry = _num(rec.get("entry_price"))
        exit_ = _num(rec.get("exit_price"))
        qty = _num(rec.get("qty")) or 0.0
        if entry is None or exit_ is None or qty <= 0:
            continue
        notional = entry * qty
        gross = (exit_ - entry) * qty
        net = gross - rules.round_trip_cost(notional, cost_bps)
        out.append({
            "et_day": str(rec.get("entry_day") or ""),
            "symbol": str(rec.get("symbol") or ""),
            "net_return": net / notional if notional else 0.0,
        })
    return out


def summarise(pairs: list[tuple[dict, dict]]) -> dict[str, dict]:
    """count / avg net return / win rate split by n_articles > 0 vs == 0."""
    out = {NO_NEWS: [], HAS_NEWS: []}
    for trade, row in pairs:
        n = int(row.get("n_articles") or 0)
        out[HAS_NEWS if n > 0 else NO_NEWS].append(trade["net_return"])
    table = {}
    for bucket, rets in out.items():
        n = len(rets)
        table[bucket] = {
            "count": n,
            "avg_net_return": (sum(rets) / n) if n else None,
            "win_rate": (sum(1 for r in rets if r > 0) / n) if n else None,
        }
    return table


def analyze(state_dir, shadow_jsonl=None, cost_bps: float = None) -> dict:
    """Join + summarise. Pure read; returns the table (also text-printable)."""
    if cost_bps is None:
        cost_bps = rules.DEFAULT_COST_BPS_PER_SIDE
    base = state_mod.resolve_state_dir(state_dir)
    path = Path(shadow_jsonl) if shadow_jsonl else base / LOG_FILENAME
    store = state_mod.StateStore(base)
    store.load()
    latest = latest_by_day_symbol(load_shadow_rows(path))
    trades = trade_net_returns(store, cost_bps)
    pairs = []
    for trade in trades:
        row = latest.get((trade["et_day"], trade["symbol"]))
        if row is None:
            continue
        if not isinstance(row.get("bought"), bool) or not row["bought"]:
            continue
        pairs.append((trade, row))
    return {
        "shadow_jsonl": str(path),
        "cost_bps_per_side": cost_bps,
        "matched_bought_trades": len(pairs),
        "unmatched_real_trades": len(trades) - len(pairs),
        "buckets": summarise(pairs),
    }


def render_text(result: dict) -> str:
    def _fmt(value, pct=False):
        if value is None:
            return "-"
        return f"{value * 100:.2f}%" if pct else f"{value:.4f}"

    lines = [
        f"GFNEWS-SHADOW analyzer — bought names split by Alpaca news "
        f"({result['cost_bps_per_side']:g} bps/side)",
        f"shadow jsonl: {result['shadow_jsonl']}",
        f"matched bought trades: {result['matched_bought_trades']}  "
        f"(real closed trades without a shadow row: "
        f"{result['unmatched_real_trades']})",
        f"{'bucket':<16}{'count':>7}{'avg net ret':>14}{'win rate':>11}",
    ]
    for bucket in (HAS_NEWS, NO_NEWS):
        s = result["buckets"][bucket]
        lines.append(f"{bucket:<16}{s['count']:>7}"
                     f"{_fmt(s['avg_net_return'], pct=True):>14}"
                     f"{_fmt(s['win_rate'], pct=True):>11}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="GFNEWS-SHADOW: read-only analyzer of the Alpaca news "
                    "shadow log vs the gap-fade paper trial's own trades.")
    ap.add_argument("--state-dir", default=None,
                    help="paper-trial state dir (default "
                         "GAPFADE_MIDCAP_STATE_DIR or "
                         "/root/trading-data/gapfade-midcap-paper)")
    ap.add_argument("--shadow-jsonl", default=None,
                    help="shadow log file (default <state-dir>/"
                         f"{LOG_FILENAME})")
    ap.add_argument("--cost-bps", type=float,
                    default=rules.DEFAULT_COST_BPS_PER_SIDE,
                    help="cost in bps PER SIDE (default 27)")
    ap.add_argument("--json", action="store_true", help="machine-readable")
    args = ap.parse_args(argv)
    if args.cost_bps < 0:
        print("analyze_alpaca_news_shadow: --cost-bps must be non-negative",
              file=sys.stderr)
        return 1
    result = analyze(args.state_dir, args.shadow_jsonl, args.cost_bps)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(render_text(result))
    return 0


if __name__ == "__main__":                      # pragma: no cover
    raise SystemExit(main())
