"""
Enhanced trading bot with simple REST API database integration.
Works around package conflicts by using direct HTTP requests.
"""
import os
import json
import shutil
import importlib
import time
import math
import types
import logging
import random
import asyncio
import requests
from datetime import datetime, timedelta, timezone, date
from typing import List, Dict, Optional, Any, Tuple
import pandas as pd
from dotenv import load_dotenv
from alpaca.trading.client import TradingClient
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.requests import MarketOrderRequest, GetOrdersRequest
from alpaca.trading.enums import OrderSide, TimeInForce, OrderStatus
import yfinance as yf

# Import our simple REST API manager and AI agent
import sys
from pathlib import Path

# ── OBS-001 Phase A constants ──────────────────────────────────────────
# Phase A is observability-only. These constants define the deployed
# schema version and the canonical outcome enum. NEVER mutate at runtime;
# any change to schema or outcomes is a deliberate, Josh-approved bump
# with its own migration, renderer pathway, and test suite.
OBS_001_SCHEMA_VERSION = 1

# Canonical outcome enum. CURRENTLY_REACHABLE values are the ones the
# current synchronous bot path can produce. RESERVED values exist in the
# enum but are NEVER produced by current code; they are reserved for
# future fill-confirmation or pre-rank-actionability implementations
# and must never appear in snapshots unless the producing feature
# exists.
OBS_001_OUTCOMES_CURRENTLY_REACHABLE = frozenset({
    "BUY_ORDER_SUBMITTED",          # L6: submit_order returned an order object
    "BUY_ORDER_FAILED",             # L6: submit_order raised/returned None
    "BUY_ELIGIBLE_NOT_SELECTED",    # L4: ranked beyond slots_remaining slice
    "BUY_BLOCKED_DYNAMIC",          # L5: execute_trade returned False
    "HOLD_INELIGIBLE",              # L1: strategy_eligible=False
    "SELL_ORDER_SUBMITTED",
    "SELL_ORDER_FAILED",
    "SELL_BLOCKED_NO_POSITION",     # L5 (pre-existing): no position to sell
    "SELL_BLOCKED_DYNAMIC",         # L5: execute_trade returned False for SELL
    "SKIPPED_INVALID_DATA",         # fail-closed: missing MACD/ATR/etc.
})

OBS_001_OUTCOMES_RESERVED = frozenset({
    "BUY_FILLED",                   # RESERVED for future fill-polling only
    "SELL_FILLED",                  # RESERVED for future fill-polling only
    "BUY_BLOCKED_PRE_RANK",         # RESERVED for PIPELINE-001 (future)
    "SELL_BLOCKED_PRE_RANK",        # RESERVED for PIPELINE-001 (future)
    "BUY_PRE_RANK_EXCLUDED",        # RESERVED for PIPELINE-001 (future)
})

OBS_001_ALL_OUTCOMES = (
    OBS_001_OUTCOMES_CURRENTLY_REACHABLE | OBS_001_OUTCOMES_RESERVED
)

# Slot-consumption semantics. v1 = consumed when submit_order returns.
# A future fill-polling implementation would bump this to v2.
OBS_001_SLOT_SEMANTICS_VERSION = 1

# Execution-check evaluation order (must match current execute_trade).
OBS_001_EXECUTION_CHECK_ORDER = (
    "margin_check",
    "pending_order_check",
    "cooldown_check",
    "position_concentration_check",
    "swing_symbol_check",
    "allocation_budget_check",
    "sector_concentration_check",
    "correlation_check",
    "beta_check",
    "buying_power_check",
    "quantity_post_sizing_check",
)

# SELL-only check executed before sizing in current execute_trade() code.
# Documented for snapshot fidelity; it only applies when signal == 'SELL'
# AND the code reaches the SELL branch.
OBS_001_SELL_ONLY_CHECK = "position_existence_check"

# REBAL-40-50-10 — SELL-only ownership check. The broker reports ONE
# position per symbol across sleeves, so a position that cannot be
# proven to belong to THIS bot (owned by an external swing runner, or
# without a FILLED row in this bot's own ledger) must never be sold by
# the main bot. Like OBS_001_SELL_ONLY_CHECK it is recorded in the
# trace but is NOT part of the BUY check order.
OBS_001_SELL_OWNERSHIP_CHECK = "position_ownership_check"

# Module-level side-channel trace collector for OBS-001 Phase A.
# `_obs_001_active_trace` is a list of check records populated by the
# REAL execute_trade path. It is NOT a parallel execution of the
# checks; it is populated at the EXACT point where each check is
# performed by the real code, recording the actual values used.
#
# The architecture is intentionally minimal:
#   - _obs_001_begin_attempt(symbol, signal) is called by run_analysis
#     right before each execute_trade call. It opens a new trace list.
#   - execute_trade calls _obs_001_trace_record(name, ...) at the
#     EXACT location of each existing check, recording the actual
#     observed_value / threshold_value / passed used by the real code.
#   - On return, _obs_001_finalize_attempt(returned) closes the trace
#     and back-fills any checks that the real code did not run (due to
#     short-circuit) with applied=False and reason="NOT RUN: real
#     execute_trade short-circuited before this check".
#   - The first_blocking_check is the FIRST check with passed=False
#     in the recorded trace — i.e. the EXACT check that caused the
#     real code to return.
#
# Concurrent attempts are NOT supported. The bot runs single-threaded.
_obs_001_active_trace: Optional[List[Dict]] = None
_obs_001_active_attempt_symbol: Optional[str] = None
_obs_001_active_attempt_signal: Optional[str] = None
_obs_001_active_attempt_returned: Optional[bool] = None


def _obs_001_trace_record(
    name: str,
    *,
    applied: bool,
    passed: Optional[bool],
    observed_value: Any = None,
    threshold_value: Any = None,
    reason: Optional[str] = None,
    gap_note: Optional[str] = None,
) -> None:
    """Record a check at the EXACT point where the real execute_trade
    code performed it. This function is called by execute_trade; it
    does NOT perform any check itself — it only records the actual
    values the real code observed and decided on."""
    global _obs_001_active_trace
    if _obs_001_active_trace is None:
        return  # No active trace; called outside an OBS-001 attempt
    _obs_001_active_trace.append({
        "name": name,
        "applied": applied,
        "passed": passed,
        "observed_value": observed_value,
        "threshold_value": threshold_value,
        "reason": reason,
        "_gap_note": gap_note,
    })


def _obs_001_begin_attempt(symbol: str, signal: str) -> None:
    """Open a fresh OBS-001 trace for one execute_trade call."""
    global _obs_001_active_trace, _obs_001_active_attempt_symbol
    global _obs_001_active_attempt_signal, _obs_001_active_attempt_returned
    _obs_001_active_trace = []
    _obs_001_active_attempt_symbol = symbol
    _obs_001_active_attempt_signal = signal
    _obs_001_active_attempt_returned = None


def _obs_001_finalize_attempt(returned: bool) -> List[Dict]:
    """Close the active OBS-001 trace. Back-fills NOT RUN entries for
    checks that the real execute_trade code did not reach. The first
    recorded check with passed=False is the first_blocking_check.

    Returns the finalized trace list (which may be empty if no trace
    was active or no checks were recorded).
    """
    global _obs_001_active_trace, _obs_001_active_attempt_returned
    global _obs_001_active_attempt_signal
    trace = _obs_001_active_trace if _obs_001_active_trace is not None else []
    _obs_001_active_attempt_returned = returned
    # Capture signal as a local so we can still reference it after
    # we clear the global below.
    attempt_signal = _obs_001_active_attempt_signal

    # Find which checks were actually applied (recorded with applied=True)
    applied_names = {c["name"] for c in trace if c.get("applied") is True}
    ordered = list(OBS_001_EXECUTION_CHECK_ORDER)
    # For SELL signals, position_existence_check also runs and is
    # recorded by the real code. We do NOT add it to OBS_001_EXECUTION_
    # CHECK_ORDER so the BUY order is unchanged; we just preserve the
    # recorded entry if present.
    for check_name in ordered:
        if check_name not in applied_names:
            # Real code did not reach this check in this attempt.
            # Reason depends on whether the signal would even apply.
            if check_name == "cooldown_check" and attempt_signal == "SELL":
                reason = "NOT RUN: cooldown_check applies to BUY only (signal=SELL)"
            elif check_name in (
                "position_concentration_check",
                "swing_symbol_check",
                "allocation_budget_check",
                "sector_concentration_check",
                "correlation_check",
                "beta_check",
            ) and attempt_signal == "SELL":
                reason = (
                    f"NOT RUN: {check_name} applies to BUY only "
                    f"(signal=SELL)"
                )
            else:
                reason = (
                    "NOT RUN: real execute_trade short-circuited "
                    "before reaching this check"
                )
            trace.append({
                "name": check_name,
                "applied": False,
                "passed": None,
                "observed_value": None,
                "threshold_value": None,
                "reason": reason,
                "_gap_note": None,
            })

    _obs_001_active_trace = None
    _obs_001_active_attempt_symbol = None
    _obs_001_active_attempt_signal = None
    _obs_001_active_attempt_returned = None
    return trace


# Add the parent directory to path to access database module
sys.path.append(str(Path(__file__).parent.parent))
from database.simple_rest import simple_rest
from analysis.ai_agent import ai_agent
from core import settings_service
from core import order_lifecycle
from core import allocation_policy
from core import market_calendar
import data.alpaca_data_plan as _data_plan


# ---------------------------------------------------------------------------
# EXEC-003 SHOULD-FIX #1 — order-lifecycle helpers
#
# These are MODULE-LEVEL functions on purpose: the fill poller and the
# entry-tranche executor are frequently exercised with lightweight
# stand-in objects in tests, and a `self.<helper>` call would couple the
# bookkeeping contract to the concrete SmartTradingBot instance.
# ---------------------------------------------------------------------------

#: Deterministic outcome classes for an UNRESOLVED poll. The class is
#: stored verbatim in ``order_events.event_note`` so the next poll can
#: compare against it and decide whether the outcome CHANGED. The class
#: must stay deterministic: it must not embed error text (which varies
#: between polls) or a timestamp.
OUTCOME_BROKER_UNREACHABLE = "broker-unreachable"
OUTCOME_RECONCILE_EXCEPTION = "reconcile-exception"
OUTCOME_UNRECOGNIZED_STATUS_PREFIX = "unrecognized-status:"


def _unresolved_outcome_class(
    broker_event: Optional[Dict],
    fetch_failed: bool,
) -> str:
    """Classify an unresolved poll outcome deterministically.

    ``broker-unreachable``      — the broker could not be reached (fetch
                                  raised, or it returned nothing usable).
    ``unrecognized-status:<x>`` — the broker answered with a raw status
                                  this bot does not recognize (the raw
                                  token is embedded so the outcome is
                                  still distinguishable).
    ``reconcile-exception``     — reconciliation itself failed.
    """
    if fetch_failed or broker_event is None:
        return OUTCOME_BROKER_UNREACHABLE
    if broker_event.get("canonical_status") == order_lifecycle.CANONICAL_UNRESOLVED:
        raw = broker_event.get("raw_status") or "none"
        return f"{OUTCOME_UNRECOGNIZED_STATUS_PREFIX}{raw}"
    return OUTCOME_BROKER_UNREACHABLE


def _record_unresolved_event(
    db,
    row: Dict,
    broker_order_id: Optional[str],
    raw_status: Optional[str],
    outcome_class: str,
) -> bool:
    """Append an unresolved audit event ONLY when the outcome changed.

    An unresolved poll repeats on every analysis loop (~10-17 s).
    Writing one ``order_events`` row per poll floods the audit table, so
    a row is written only when the outcome class differs from the
    order's MOST RECENT ``order_events`` row. The comparison is a DB
    lookup (newest first), so it survives a process restart — there is
    no in-memory-only state.

    ``event_note`` carries the outcome class verbatim (that is the
    comparison key). ``raw_status`` keeps the broker's raw status token
    when the broker answered.

    Resolved transitions are unaffected: they are still written by
    ``update_trade_lifecycle`` exactly as before.

    Never raises.
    """
    recorder = getattr(db, "record_order_event", None)
    if not callable(recorder):
        logging.warning(
            "EXEC-003 fill poll: db has no record_order_event(); "
            "unresolved audit event dropped"
        )
        return False
    try:
        last_lookup = getattr(db, "get_last_order_event", None)
        if callable(last_lookup):
            last = last_lookup(row.get("id"))
            if last is not None and (last.get("event_note") or "") == outcome_class:
                # Same outcome as the previous poll — no new audit row.
                return False
        return bool(
            recorder(
                trade_id=row.get("id"),
                broker_order_id=broker_order_id,
                raw_status=raw_status,
                note=outcome_class,
                unresolved=True,
            )
        )
    except Exception as e:
        logging.warning(
            f"EXEC-003 fill poll: could not record unresolved audit "
            f"event for trade_id={row.get('id')}: {e}"
        )
        return False


def _persist_tranche_submission(
    db,
    session_id,
    symbol: str,
    qty: float,
    price: float,
    rsi: float,
    tranche: Dict,
    broker_order_id: Optional[str],
) -> bool:
    """Persist an entry-tranche submission as a SUBMITTED trades row.

    EXEC-003 SHOULD-FIX #1 (2026-10-20 review fix): tranche 2/3 orders
    used to bypass the ledger entirely — the broker order id was never
    persisted, so the fill poller could never reconcile them, and the
    tranche was mislabelled 'filled' the moment it was submitted. This
    writes the same SUBMITTED lifecycle row that ``execute_trade``
    writes for tranche 1, so EVERY outstanding paper order is pollable.

    SUBMITTED != FILLED: ``pnl`` stays NULL until the broker confirms
    the fill. Never raises — a persistence failure must never mask an
    already-submitted broker order.
    """
    if db is None:
        return False
    try:
        if not db.is_available():
            return False
    except Exception:
        return False
    if not session_id:
        return False
    tranche_num = tranche.get("tranche_num")
    trigger = tranche.get("trigger")
    try:
        trade_data = {
            "session_id": session_id,
            "symbol": symbol,
            "side": "BUY",
            "qty": qty,
            "price": price,
            "pnl": None,  # NULL until the broker confirms the fill.
            "signal": "BUY",
            "rsi": rsi,
            "order_time": datetime.now(timezone.utc).isoformat(),
            "status": "SUBMITTED",
            "broker_order_id": broker_order_id,
            "notes": (
                f"EXEC-003 entry tranche {tranche_num} (trigger={trigger})"
            ),
            # SLEEVE-P1: every ledger write path tags its sleeve.
            # The current SmartBot is Sleeve S (short-term technical).
            "sleeve": "S",
        }
        persisted = db.log_trade(session_id, trade_data)
    except Exception as e:
        logging.error(
            f"PERSISTENCE FAILURE: broker accepted tranche {tranche_num} "
            f"for {symbol} (broker_order_id={broker_order_id}) but the "
            f"trades row was NOT persisted: {e}. The broker-side order "
            f"remains authoritative; do NOT re-submit."
        )
        return False
    if not persisted:
        logging.error(
            f"PERSISTENCE FAILURE: broker accepted tranche {tranche_num} "
            f"for {symbol} (broker_order_id={broker_order_id}) but the "
            f"trades row was NOT persisted. The broker-side order "
            f"remains authoritative; do NOT re-submit."
        )
        return False
    return True


def _ledger_log_submitted(
    db,
    trade_data: Dict,
    context: str,
) -> bool:
    """Persist a SUBMITTED trades row for a broker order that was just
    accepted outside ``execute_trade`` (stop-loss, portfolio management).

    EXEC-004: every broker order must leave a ledger row with its
    ``broker_order_id`` so the fill poller can reconcile it. Never
    raises — a persistence failure must never mask an already-submitted
    broker order (same contract as ``_persist_tranche_submission``).
    """
    if db is None:
        return False
    try:
        if not db.is_available():
            return False
        # SLEEVE-P1: every ledger write path tags its sleeve. This
        # helper is the single persistence sink for stop-loss and
        # portfolio-management orders, so the tag is applied centrally
        # here (current SmartBot = Sleeve S). If the caller already
        # supplied a valid sleeve it is preserved; log_trade validates
        # the final value against {'L','S',None}.
        if trade_data.get("sleeve") not in ("L", "S"):
            trade_data = dict(trade_data)
            trade_data["sleeve"] = "S"
        persisted = db.log_trade(trade_data.get("session_id"), trade_data)
    except Exception as e:
        logging.error(
            f"PERSISTENCE FAILURE: broker accepted a {context} order "
            f"({trade_data.get('symbol')}, broker_order_id="
            f"{trade_data.get('broker_order_id')}) but the trades row was "
            f"NOT persisted: {e}. The broker-side order remains "
            f"authoritative; do NOT re-submit."
        )
        return False
    if not persisted:
        logging.error(
            f"PERSISTENCE FAILURE: broker accepted a {context} order "
            f"({trade_data.get('symbol')}, broker_order_id="
            f"{trade_data.get('broker_order_id')}) but the trades row was "
            f"NOT persisted. The broker-side order remains authoritative; "
            f"do NOT re-submit."
        )
        return False
    return True


# Load environment variables
load_dotenv()

# Configure logging

def _resolve_log_path() -> Path:
    """Return a portable log destination without writing logs during tests."""
    configured_path = os.getenv("TRADING_BOT_LOG_PATH")

    if configured_path:
        return Path(configured_path).expanduser()

    if os.getenv("TESTING") == "1" or os.getenv("UNIT_TESTING") == "1":
        return Path(os.devnull)

    return Path(__file__).resolve().parents[2] / "trading_bot.log"


log_path = _resolve_log_path()

# Create and configure logger
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Remove any existing handlers
for h in logger.handlers[:]:
    logger.removeHandler(h)

# Custom formatter that converts UTC to Central Time
class CSTFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        import datetime
        # Convert UTC to Central Time
        utc_dt = datetime.datetime.fromtimestamp(record.created, datetime.timezone.utc)
        # CST is UTC-6 (or UTC-5 during DST, but we'll use standard)
        cst_dt = utc_dt.astimezone(datetime.timezone(datetime.timedelta(hours=-6)))
        if datefmt:
            return cst_dt.strftime(datefmt)
        return cst_dt.strftime('%Y-%m-%d %H:%M:%S')

# File handler
file_handler = logging.FileHandler(log_path, mode='a')
file_handler.setLevel(logging.INFO)
file_handler.setFormatter(CSTFormatter('%(asctime)s - %(levelname)s - %(message)s'))

# Stream handler
stream_handler = logging.StreamHandler(sys.stdout)
stream_handler.setLevel(logging.INFO)
stream_handler.setFormatter(CSTFormatter('%(asctime)s - %(levelname)s - %(message)s'))

logger.addHandler(file_handler)
logger.addHandler(stream_handler)

# Also set root logger
logging.getLogger().setLevel(logging.INFO)

# BOT-002 paper-only fail-closed guard (runner-level).
# This module-level function is called by SmartTradingBot.__init__ BEFORE
# the trading client is constructed. It MUST raise a RuntimeError (with
# a clear non-zero exit code) if the environment is not provably
# paper-only. The TradingClient below has a defense-in-depth paper=True
# flag, but this guard is the explicit runner-level boundary that the
# BOT-002 systemd unit relies on.
#
# Required for SmartTradingBot() construction:
#   1. Environment variable TRADING_BOT_PAPER_ONLY == "1"
#   2. ALPACA_BASE_URL resolves to the approved paper endpoint
#      (paper-api.alpaca.markets, case-insensitive, trailing slash optional)
#   3. ALPACA_API_KEY starts with the paper-key prefix "PK" (paper keys
#      start with PK; live keys start with AK).
#
# If any condition fails, raise RuntimeError. Do NOT log the secret
# values, only the failing condition.
_ALLOWED_PAPER_BASE_URL_SUFFIXES = (
    "paper-api.alpaca.markets",
    "paper-api.alpaca.markets/v2",
)
_LIVE_ALPACA_BASE_URL_DENYLIST = (
    "api.alpaca.markets",
    "api.alpaca.markets/v2",
)


def trading_bot_paper_only_guard() -> None:
    """Fail-closed paper-only check. Must run BEFORE TradingClient init.

    Reads TRADING_BOT_PAPER_ONLY and ALPACA_BASE_URL / ALPACA_API_KEY
    from the environment. Raises RuntimeError (with a non-zero exit
    signal suitable for systemd failure) if any condition is not met.

    Logs only the failing condition name; never logs secret values.
    """
    paper_only = os.getenv("TRADING_BOT_PAPER_ONLY")
    if paper_only != "1":
        raise RuntimeError(
            "PAPER-ONLY GUARD FAILED: TRADING_BOT_PAPER_ONLY environment "
            f"variable is not set to '1' (got: {paper_only!r}). "
            "The BOT-002 runner refuses to start without an explicit "
            "paper-only declaration. Set TRADING_BOT_PAPER_ONLY=1 in "
            "the systemd unit Environment= block."
        )

    base_url = (os.getenv("ALPACA_BASE_URL") or "").rstrip("/").lower()
    if not base_url:
        raise RuntimeError(
            "PAPER-ONLY GUARD FAILED: ALPACA_BASE_URL is not set. "
            "Refusing to construct TradingClient with an ambiguous "
            "endpoint. The BOT-002 runner requires ALPACA_BASE_URL "
            "to be set explicitly to the paper endpoint."
        )

    normalized = base_url.replace("https://", "").replace("http://", "")
    if normalized in (s.lower().rstrip("/") for s in _LIVE_ALPACA_BASE_URL_DENYLIST):
        raise RuntimeError(
            "PAPER-ONLY GUARD FAILED: ALPACA_BASE_URL points to a "
            f"live Alpaca endpoint ({normalized!r}). Refusing to "
            "construct TradingClient against a live endpoint. The "
            "BOT-002 runner requires the paper endpoint only."
        )

    allowed = tuple(s.lower().rstrip("/") for s in _ALLOWED_PAPER_BASE_URL_SUFFIXES)
    if normalized not in allowed:
        raise RuntimeError(
            "PAPER-ONLY GUARD FAILED: ALPACA_BASE_URL does not match "
            f"the approved paper endpoint (got: {normalized!r}, "
            f"expected one of: {allowed}). Refusing to construct "
            "TradingClient with an unrecognized endpoint."
        )

    api_key = os.getenv("ALPACA_API_KEY") or ""
    if not api_key:
        raise RuntimeError(
            "PAPER-ONLY GUARD FAILED: ALPACA_API_KEY is not set. "
            "Refusing to construct TradingClient without credentials."
        )
    if not api_key.startswith("PK"):
        raise RuntimeError(
            "PAPER-ONLY GUARD FAILED: ALPACA_API_KEY does not start "
            "with the paper-key prefix 'PK' (got prefix: "
            f"{api_key[:4]!r}). Live Alpaca keys start with 'AK'. "
            "Refusing to construct TradingClient with a non-paper key."
        )


def _format_hold_log_line(symbol, analysis):
    """
    NOBUY-FIX-001 FIX 3: HOLD/WEAK log line built from real analysis values.

    Before the fix the callers hardcoded ``bb_pos = 50`` and defaulted the
    missing keys to 0/'mid', so almost every line printed
    "MACD:+0.00 | BB:50% | VWAP:+0.0% | Vol:mid(0.0%)". Missing or
    non-finite values now render as 'n/a'; 50 is used for BB only when the
    bands are missing/degenerate.
    """
    def _num(key):
        return SmartTradingBot._safe_float(analysis.get(key, None))

    def _fmt(value, spec):
        return spec.format(value) if value is not None else "n/a"

    price = _num('price')
    rsi = _num('rsi')
    score = _num('total_score')
    macd = _num('macd')
    bb_pos = _num('bb_pos')
    if bb_pos is None:
        bb_pos = SmartTradingBot._bollinger_position_pct(
            analysis.get('price'),
            analysis.get('bb_upper'),
            analysis.get('bb_lower'),
        )
    if bb_pos is None:
        bb_pos = 50.0
    vwap_dist = _num('vwap_distance')
    atr = _num('atr_pct')
    vol_tier = analysis.get('volatility_tier') or 'mid'
    cat_score = _num('catalyst_score')

    return (
        f"   \U0001F4CA {symbol}: ${_fmt(price, '{:.2f}')} | "
        f"RSI:{_fmt(rsi, '{:.0f}')} | "
        f"MACD:{_fmt(macd, '{:+.2f}')} | "
        f"BB:{_fmt(bb_pos, '{:.0f}')}% | "
        f"VWAP:{_fmt(vwap_dist, '{:+.1f}')}% | "
        f"Score:{_fmt(score, '{:.0f}')}/100 | "
        f"Vol:{vol_tier}({_fmt(atr, '{:.1f}')}%) "
        f"Cat:+{_fmt(cat_score, '{:.0f}')}"
    )


class SmartTradingBot:
    def __init__(self):
        """Initialize the smart trading bot"""
        # ALPACA-DATA-PLAN: a typo'd plan must fail loudly at startup,
        # outside any try/except, before any client is built.
        _data_plan.resolve_plan()

        # BOT-002 paper-only fail-closed guard (must run BEFORE
        # TradingClient construction). Raises RuntimeError on any
        # ambiguity or live-mode indicator; the systemd unit will
        # treat RuntimeError as a startup failure (RestartPreventExitStatus).
        trading_bot_paper_only_guard()

        # Alpaca API setup
        self.api_key = os.getenv("ALPACA_API_KEY")
        self.api_secret = os.getenv("ALPACA_API_SECRET")  # Fixed variable name
        self.base_url = os.getenv("ALPACA_BASE_URL", "https://paper-api.alpaca.markets")

        if not self.api_key or not self.api_secret:
            raise ValueError("Missing Alpaca API credentials")

        # Initialize Alpaca clients
        self.trading_client = TradingClient(
            api_key=self.api_key,
            secret_key=self.api_secret,
            paper=True  # Always use paper trading for safety (defense-in-depth)
        )

        self.data_client = StockHistoricalDataClient(
            api_key=self.api_key,
            secret_key=self.api_secret
        )

        # SCORE-002 observability: per-call scratch field set by the
        # analysis helpers when they fail closed. Cleared at the start
        # of each analyze_*() call so a stale value from one symbol
        # cannot leak into the next symbol's SKIPPED_INVALID_DATA
        # persistence record.
        self._last_score_error_reason: Optional[str] = None

        # Trading parameters
        self.trade_amount = 1000  # $1000 per trade
        self.sma_fast = 10
        self.sma_slow = 30
        self.rsi_period = 14
        self.rsi_buy_threshold = 30
        self.rsi_sell_threshold = 70
        # SCORE-002: min_score_buy is deprecated. BUY eligibility is no
        # longer determined by total_score; non-score strategy gates
        # (RSI / SMA / MACD / Volume) determine eligibility, and
        # total_score ranks otherwise eligible candidates. The
        # attribute is preserved here (and in the schema) for backward
        # compatibility with existing persisted settings, dashboards,
        # and tests, but it is NOT consulted by BUY/SELL/HOLD logic.
        self.min_score_buy = 50

        # Database integration
        self.db = simple_rest
        self.session_id = None
        self.trades_executed = 0
        self.symbols_processed = 0
        self.errors_count = 0

        # DB-GROWTH-FIX — database growth controls. OBSERVABILITY-ONLY:
        # these settings change how much append-only analytics history is
        # written, never how the bot trades. They are overridable through
        # STRATEGY_SETTINGS_SCHEMA (settings_service) exactly like the
        # other strategy settings.
        #
        #   decision_history_market_hours_only:
        #       Skip per-symbol decision_history / decision_gate_evaluations
        #       writes while the US equity market is closed.
        #   decision_suppress_unchanged_holds:
        #       Skip a HOLD row whose observable state is unchanged versus
        #       the last persisted row for that symbol.
        #   decision_snapshot_score_tolerance:
        #       Score delta (points) that still counts as "unchanged".
        #   decision_history_retention_days:
        #       Retention window for the nightly pruning job.
        #   decision_history_prune_batch_size / _enabled:
        #       Batch size and master switch for the nightly pruning job.
        #   decision_history_archive_dir:
        #       Directory for the optional gzip JSONL archive of pruned rows.
        #   decision_history_prune_max_rows_per_night:
        #       Maximum number of parent rows the nightly pruning job may
        #       delete per night.
        self.decision_history_market_hours_only = True
        self.decision_suppress_unchanged_holds = True
        self.decision_snapshot_score_tolerance = 1.0
        self.decision_history_retention_days = 30
        self.decision_history_prune_enabled = True
        self.decision_history_prune_batch_size = 5000
        self.decision_history_archive_dir = "research_data/db_archive"
        # DB-GROWTH-FIX-4: hard cap on the number of parent rows the
        # nightly pruning job may delete in one night.
        self.decision_history_prune_max_rows_per_night = 200000
        # Last NY date on which the retention pruning job ran.
        self._last_retention_prune_date = None

        # Per-session counter baselines. Captured at start_session() so that
        # end_session() can compute a true per-session delta even on long-lived
        # SmartTradingBot instances. Initialized to 0 at construction.
        self._session_start_symbols = 0
        self._session_start_trades = 0
        self._session_start_errors = 0

        # AI integration
        self.ai = ai_agent

        # AI configuration flags
        self.use_ai_for_ticker_analysis = True  # Set to False to disable AI analysis for individual tickers
        self.use_ai_for_ticker_selection = False  # Disabled - use rolling list of all symbols instead
        self.use_ai_for_market_summary = True  # Set to False to disable AI market summaries

        # Stop-Loss Configuration
        self.stop_loss_pct = 8.0  # Hard stop: sell at X% loss (default: 8%)
        self.trailing_stop_pct = 5.0  # Trailing stop: lock in profits when X% above entry (default: 5%)
        self.take_profit_pct = 15.0  # Take profit: auto-sell at X% gain (default: 15%)
        self.enable_stop_loss = True  # Enable/disable stop-loss system

        # Dynamic ATR-based stop-loss
        self.use_atr_stop_loss = True  # Use 2x ATR instead of fixed percentage
        self.atr_stop_multiplier = 2.0  # Stop at current_price - (multiplier * ATR)

        # ATR-based Position Sizing Configuration
        self.enable_atr_sizing = True  # Use ATR for position sizing
        self.atr_position_size_pct = 2.0  # Risk 2% of portfolio per trade (default)
        self.risk_per_trade = self.atr_position_size_pct / 100  # Decimal used by sizing math
        self.max_position_pct = 0.05  # Max 5% of portfolio in single position

        # REBAL-40-50-10 — long-term allocation budget. These are CONFIG
        # values: authoritative defaults live in settings_service's
        # STRATEGY_SETTINGS_SCHEMA and DB overrides are applied by
        # _load_effective_strategy_settings (constructor defaults here
        # exist so that override mechanism can find the attributes).
        self.long_term_budget_pct = 40.0    # % of equity: this bot's long-term budget
        self.cash_floor_pct = 10.0          # % of equity that must stay in cash
        self.swing_order_label_prefixes = '["sl_short-", "rsi2-", "gf_mid-"]'
        self.swing_runner_db_paths = "[]"
        # (symbols, monotonic_computed_at) caches — see get_swing_runner_symbols
        self._swing_symbols_cache = (set(), 0.0)
        self._own_net_cache = ({}, 0.0)

        # Max Drawdown Protection
        self.enable_drawdown_protection = True  # Enable max drawdown protection
        self.max_drawdown_pct = 10.0  # Pause trading if portfolio drops X% from peak (default: 10%)
        self.peak_portfolio_value = None  # Track peak portfolio value
        self.drawdown_paused = False  # Flag if trading paused due to drawdown

        # Daily/Weekly Loss Limits
        self.enable_daily_loss_limit = True  # Enable daily loss limit
        self.daily_loss_limit_pct = 5.0  # Stop trading if daily loss exceeds X% (default: 5%)
        self.daily_starting_value = None  # Track portfolio value at start of day
        self.daily_loss_pct = 0.0  # Current daily loss percentage
        self.daily_loss_paused = False  # Flag if trading paused due to daily loss
        self.last_reset_date = None  # Track when we last reset daily tracking

        # Telegram Notifications (enabled)
        self.enable_email_notifications = False
        self.enable_telegram_notifications = os.getenv('TELEGRAM_ENABLED', 'true').lower() == 'true'
        self.telegram_chat_id = os.getenv('TELEGRAM_CHAT_ID', '')

        # Multi-Timeframe Analysis (enabled by default)
        self.enable_multi_timeframe = True  # Require daily AND hourly to agree on signals
        self.hourly_weight = 0.30  # Hourly weight (daily is 0.70)

        # Volume Confirmation (enabled by default)
        self.enable_volume_confirmation = True  # Require volume > 20-day average for signals

        # Filter toggles — loaded from DB so they survive restarts
        # Block BUY signals when these conflicts are detected (if enabled)
        self.enable_mtf_conflict_filter = True   # Block if daily/hourly timeframe signals conflict
        self.enable_vol_downgrade_filter = True  # Block if volume is below average (vol downgrade)
        self.enable_ai_conflict_filter = True    # Block if AI recommendation conflicts with technical signal

        # Earnings Filter (enabled by default - skip trades N days before earnings)
        self.earnings_days_skip = 3  # Skip trades within this many days before earnings
        self.earnings_cache = {}  # Cache earnings dates to avoid repeated API calls

        # Market Data Request Deduplication - cache API calls within a cycle
        self._market_data_cache = {}  # symbol -> (timestamp, DataFrame)
        self._market_data_cache_ttl = 30  # Cache valid for 30 seconds
        # ALPACA-DATA-PLAN basic mode: per-cycle prefetched bars
        # symbol -> (monotonic_ts, [bar, ...]); 120 s expiry.
        self._prefetched_daily = {}
        self._prefetched_hourly = {}
        self._prefetch_ttl = 120.0
        self._cycle_start_time = None  # Track cycle start for cache invalidation
        self._analysis_queue = []  # Queue of symbols to analyze in sequence
        self._analyzed_today = {}  # Track analyzed symbols with timestamps {symbol: datetime}
        self._current_analysis_index = 0  # Current position in the full symbol list

        # MKT-CACHE-001: scratch fields for market-data eligibility cache.
        # Set by get_market_data on every call (cache-hit OR fresh fetch).
        # Cleared at entry of each cycle's main loop so stale state from
        # a previous cycle cannot leak into the next persistence path.
        # Use a per-call sentinel default for tests that don't go through
        # the main loop.
        self._last_market_data_cache_decision = None  # CacheDecision | None
        self._last_market_data_outcome = None  # dict | None
        # Latest score_error_reason produced by get_market_data's classifier
        # (either a per-cycle fresh token or a cache-hit skip token). The
        # main loop reads this to populate the SCORE-002 field on the
        # SKIPPED_INVALID_DATA row.
        self._last_market_data_score_error_reason = None

        # SPY Relative Strength Filter (enabled by default)
        self.enable_sp_filter = True  # Only buy stocks outperforming SPY

        # Liquidity Filter (enabled by default) - filter out illiquid stocks
        self.enable_liquidity_filter = True  # Skip stocks with low volume or wide spreads
        self.min_daily_volume = 1000000  # Minimum 1M shares avg daily volume
        # P0 BUY->HOLD observability: persist the actual effective high-low
        # threshold used by check_liquidity(). Mirrors `min_daily_volume` and
        # is purely scaffolding — check_liquidity's default of 0.3 still
        # applies because run_analysis does not pass max_spread_pct. The
        # effective threshold is `self.max_spread_pct * 3 = 0.9` with
        # defaults. Persisted on the snapshot for observability only.
        self.max_spread_pct = 0.3  # Mirror of check_liquidity default

        # NOBUY-FIX-001 FIX 2: universe price floor. Symbols whose latest
        # close is below this are kept out of the scan queue (warrants and
        # penny stocks dominated it). Persisted override:
        # settings key ``universe_min_price``.
        self.universe_min_price = self.UNIVERSE_MIN_PRICE_DEFAULT

        # Sector Rotation Filter (enabled by default)
        self.enable_sector_filter = True  # Prefer stocks in strong sectors
        self.sector_rotation_scores = {}  # Cache sector scores

        # Sector Concentration Limit (default 25%)
        self.max_sector_concentration = 0.25  # Max 25% in any single sector

        # Correlation-aware position sizing (default: skip if > 0.7)
        self.max_correlation = 0.7  # Skip if correlation with any position > 0.7

        # Beta-adjusted exposure (default: stop adding if portfolio beta > 1.5)
        self.max_portfolio_beta = 1.5  # Max portfolio beta allowed
        self._portfolio_beta_cache = None  # Cache for portfolio beta

        # Market Regime Classifier
        self.enable_regime_filter = True  # Use ADX-based regime detection
        self.regime_symbol = "SPY"  # Symbol for regime detection
        self.adx_period = 14  # ADX calculation period

        # Position Rotation (enabled by default)
        self.enable_rotation = True  # Sell weak positions to buy stronger ones
        self.rotation_threshold = 20  # New opportunity must be X points better than worst position
        self.loop_delay_seconds = 300
        self.trend_threshold = 25.0  # ADX > this = trending
        self.range_threshold = 20.0  # ADX < this = ranging
        self._regime_classifier = None  # Will be initialized lazily
        self._forced_regime = None  # For testing

        # Load effective strategy settings from DB overrides plus schema defaults
        # (persisted via dashboard settings API) after all schema-backed defaults
        # exist as attributes.
        self._load_effective_strategy_settings()

        # BOT-001: reap any stale-open sessions from previous crashes/reboots
        # so the trading_sessions table never carries phantom ACTIVE rows.
        # max_age_seconds=60 means a session that has been "active" for over
        # a minute before THIS process started is suspicious and is reaped.
        # Tests can pass BOT-001_REAP_DISABLE=1 to opt out (e.g., the test
        # suite constructs throwaway bots and does not want reap noise).
        try:
            if os.environ.get("BOT001_REAP_DISABLE", "").lower() not in (
                "1", "true", "yes"
            ):
                reaped = self.reap_stale_sessions(max_age_seconds=60)
                if reaped:
                    logging.info(
                        f"BOT-001: reaped {reaped} stale-open session(s) at startup"
                    )
        except Exception as e:
            logging.debug(f"BOT-001 reap at startup skipped: {e}")

        # Simple sector mapping for common stocks (expand as needed)
        self.stock_sector_map = {
            # Technology
            'AAPL': 'XLK', 'MSFT': 'XLK', 'GOOGL': 'XLK', 'GOOG': 'XLK', 'META': 'XLK',
            'NVDA': 'XLK', 'AMD': 'XLK', 'INTC': 'XLK', 'CSCO': 'XLK', 'ORCL': 'XLK',
            'ADBE': 'XLK', 'CRM': 'XLK', 'PYPL': 'XLK', 'NFLX': 'XLK', 'AVGO': 'XLK',
            'NOW': 'XLK', 'SNOW': 'XLK', 'PANW': 'XLK', 'CRWD': 'XLK', 'ZS': 'XLK',
            'OKTA': 'XLK', 'DDOG': 'XLK', 'NET': 'XLK', 'MDB': 'XLK', 'TEAM': 'XLK',
            # Financials
            'JPM': 'XLF', 'BAC': 'XLF', 'WFC': 'XLF', 'C': 'XLF', 'GS': 'XLF',
            'MS': 'XLF', 'AXP': 'XLF', 'V': 'XLF', 'MA': 'XLF', 'BLK': 'XLF',
            'SCHW': 'XLF', 'USB': 'XLF', 'PNC': 'XLF', 'TFC': 'XLF', 'COF': 'XLF',
            # Energy
            'XOM': 'XLE', 'CVX': 'XLE', 'COP': 'XLE', 'SLB': 'XLE', 'EOG': 'XLE',
            'MPC': 'XLE', 'VLO': 'XLE', 'PSX': 'XLE', 'OXY': 'XLE', 'HAL': 'XLE',
            # Healthcare
            'JNJ': 'XLV', 'UNH': 'XLV', 'PFE': 'XLV', 'MRK': 'XLV', 'ABBV': 'XLV',
            'TMO': 'XLV', 'DHR': 'XLV', 'BMY': 'XLV', 'AMGN': 'XLV', 'GILD': 'XLV',
            'CVS': 'XLV', 'CI': 'XLV', 'HUM': 'XLV', 'ZTS': 'XLV', 'REGN': 'XLV',
            # Consumer Staples
            'PG': 'XLP', 'KO': 'XLP', 'PEP': 'XLP', 'WMT': 'XLP', 'COST': 'XLP',
            'MDLZ': 'XLP', 'CL': 'XLP', 'EL': 'XLP', 'KMB': 'XLP', 'GIS': 'XLP',
            # Consumer Discretionary
            'AMZN': 'XLY', 'TSLA': 'XLY', 'HD': 'XLY', 'MCD': 'XLY', 'NKE': 'XLY',
            'SBUX': 'XLY', 'TGT': 'XLY', 'LOW': 'XLY', 'TJX': 'XLY', 'BKNG': 'XLY',
            # Materials
            'LIN': 'XLB', 'APD': 'XLB', 'ECL': 'XLB', 'NEM': 'XLB', 'FCX': 'XLB',
            'SHW': 'XLB', 'DOW': 'XLB', 'PPG': 'XLB', 'NUE': 'XLB', 'VMC': 'XLB',
            # Industrials
            'CAT': 'XLI', 'BA': 'XLI', 'HON': 'XLI', 'UPS': 'XLI', 'UNP': 'XLI',
            'GE': 'XLI', 'RTX': 'XLI', 'LMT': 'XLI', 'DE': 'XLI', 'MMM': 'XLI',
            # Real Estate
            'PLD': 'XLRE', 'AMT': 'XLRE', 'EQIX': 'XLRE', 'CCI': 'XLRE', 'SPG': 'XLRE',
            'O': 'XLRE', 'PSA': 'XLRE', 'WELL': 'XLRE', 'AVB': 'XLRE', 'EQR': 'XLRE',
            # Utilities
            'NEE': 'XLU', 'DUK': 'XLU', 'SO': 'XLU', 'D': 'XLU', 'AEP': 'XLU',
            'SRE': 'XLU', 'EXC': 'XLU', 'XEL': 'XLU', 'ED': 'XLU', 'PEG': 'XLU',
            # Communication
            'META': 'XLC', 'GOOG': 'XLC', 'GOOGL': 'XLC', 'NFLX': 'XLC', 'DIS': 'XLC',
            'CMCSA': 'XLC', 'T': 'XLC', 'VZ': 'XLC', 'TMUS': 'XLC', 'CHTR': 'XLC',
        }

        # Yahoo Finance sector mapping (for dynamic lookup)
        # Map Yahoo sector names to our sector ETFs
        self.yahoo_sector_to_etf = {
            'Technology': 'XLK',
            'Financial Services': 'XLF',
            'Energy': 'XLE',
            'Healthcare': 'XLV',
            'Consumer Defensive': 'XLP',
            'Consumer Cyclical': 'XLY',
            'Basic Materials': 'XLB',
            'Industrials': 'XLI',
            'Real Estate': 'XLRE',
            'Utilities': 'XLU',
            'Communication Services': 'XLC',
        }

        # Cache for dynamically fetched sectors
        self._sector_cache = {}
        self._sector_allocation_cache = None  # Cache for sector allocation

        # Rate limit tracking
        self.rate_limit_detected = False
        self.rate_limit_count = 0
        self.last_rate_limit_time = None

        # Cooldown tracking for intelligent position management
        self.recent_trades = {}  # {symbol: timestamp} for tracking recent trades
        self.trade_times = {}  # symbol -> last trade timestamp
        self.position_sell_analysis_times = {}  # symbol -> last sell analysis timestamp
        self.research_times = {}  # symbol -> last research timestamp for AI ticker variety
        # NOBUY-FIX-001 FIX 4: real counters for periodic cooldown cleanup.
        # The old check used len(self.research_times) % 100 which is always
        # 0 when the DB is the store (the dict stays empty), so cleanup ran
        # and logged on every single symbol call (~71k log lines/day).
        self._research_writes_since_cleanup = 0
        self._last_cooldown_cleanup_at = None
        self.cooldown_cleanup_interval_writes = 100
        self.cooldown_cleanup_interval_seconds = 3600

        # Portfolio optimization engine
        try:
            from analysis.portfolio_optimizer import PortfolioOptimizer
            self.portfolio_optimizer = PortfolioOptimizer(
                risk_free_rate=0.05,
                lookback_days=60,
                max_position_weight=self.max_position_pct * 3,  # ~15% max
                rebalance_threshold=0.05,
            )
            self._last_portfolio_opt_time = None
            self.portfolio_opt_interval_loops = 6  # Run every 6 loops (~30 min at 5-min default)
        except Exception as e:
            logging.warning(f"Portfolio optimizer not available: {e}")
            self.portfolio_optimizer = None

        # Adaptive learning state
        self._symbol_size_multipliers: Dict[str, float] = {}
        self._last_learning_run = None
        self.learning_interval_loops = 12  # Run adaptive learning every 12 loops (~1 hr)
        try:
            from analysis.adaptive_learning import AdaptiveLearningEngine
            self.adaptive_learning = AdaptiveLearningEngine(db=self.db)
        except Exception as e:
            logging.warning(f"Adaptive learning engine not available: {e}")
            self.adaptive_learning = None

        # VIX cache
        self._vix_cache = None
        self._vix_cache_time = None

        # Pending entry tranches tracking  {symbol: tranche_plan_dict}
        self._pending_entry_tranches: Dict[str, dict] = {}

        logging.info("🤖 Smart Trading Bot initialized")
        if self.db.is_available():
            logging.info("✅ Database available via REST API")
        else:
            logging.warning("⚠️  Database not available - running locally only")

        if self.ai.is_configured:
            ai_config = self.ai.get_configuration_status()
            provider_status = self.ai.get_provider_status()
            logging.info(f"🧠 AI Agent configured: {sum(ai_config.values())}/{len(ai_config)} services")
            logging.info(f"🤖 Active AI Provider: {provider_status['current_provider'].upper() if provider_status['current_provider'] else 'None'}")
            if provider_status['failed_providers']:
                logging.warning(f"⚠️  Failed AI Providers: {', '.join(provider_status['failed_providers'])}")
        else:
            logging.warning("⚠️  AI Agent not configured - running without advanced analysis")

    def configure_ai_usage(self, ticker_analysis: bool = True, ticker_selection: bool = True, market_summary: bool = True):
        """
        Configure which AI features to enable/disable

        Args:
            ticker_analysis: Enable AI analysis for individual ticker insights (default: True)
            ticker_selection: Enable AI-based intelligent ticker selection (default: True)
            market_summary: Enable AI market sentiment summaries (default: True)

        Example:
            # Disable all AI features for pure technical analysis
            bot.configure_ai_usage(ticker_analysis=False, ticker_selection=False, market_summary=False)

            # Use AI only for ticker selection, not individual analysis
            bot.configure_ai_usage(ticker_analysis=False, ticker_selection=True, market_summary=False)
        """
        self.use_ai_for_ticker_analysis = ticker_analysis
        self.use_ai_for_ticker_selection = ticker_selection
        self.use_ai_for_market_summary = market_summary

        status = []
        if ticker_analysis:
            status.append("ticker analysis")
        if ticker_selection:
            status.append("ticker selection")
        if market_summary:
            status.append("market summaries")

        if status:
            logging.info(f"🧠 AI enabled for: {', '.join(status)}")
        else:
            logging.info("🚫 All AI features disabled - using pure technical analysis")

    def show_database_setup(self):
        """Show database setup instructions"""
        if not self.db.is_available():
            print("\n" + "="*80)
            print("🔧 DATABASE SETUP INSTRUCTIONS")
            print("="*80)
            print("To enable database logging:")
            print("1. Go to https://supabase.com/dashboard")
            print("2. Select your project")
            print("3. Go to SQL Editor")
            print("4. Create a new query and run this SQL:")
            print()
            print("""-- Create trading_sessions table
CREATE TABLE IF NOT EXISTS trading_sessions (
    id SERIAL PRIMARY KEY,
    session_start TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    session_end TIMESTAMP,
    bot_version VARCHAR(50),
    configuration JSON,
    total_symbols_processed INTEGER DEFAULT 0,
    total_trades_executed INTEGER DEFAULT 0,
    session_pnl FLOAT DEFAULT 0.0,
    error_count INTEGER DEFAULT 0,
    is_paper_trading BOOLEAN DEFAULT true,
    notes TEXT
);

-- Create trades table
CREATE TABLE IF NOT EXISTS trades (
    id SERIAL PRIMARY KEY,
    session_id INTEGER REFERENCES trading_sessions(id),
    alpaca_order_id VARCHAR(100) UNIQUE,
    symbol VARCHAR(10),
    side VARCHAR(10),
    quantity INTEGER,
    price FLOAT,
    order_price FLOAT,
    signal_time TIMESTAMP,
    order_time TIMESTAMP,
    fill_time TIMESTAMP,
    sma_fast FLOAT,
    sma_slow FLOAT,
    rsi FLOAT,
    signal_strength VARCHAR(20),
    status VARCHAR(20),
    pnl FLOAT,
    market_conditions JSON
);

-- Enable RLS and allow operations
ALTER TABLE trading_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE trades ENABLE ROW LEVEL SECURITY;

CREATE POLICY "Allow all operations" ON trading_sessions FOR ALL USING (true);
CREATE POLICY "Allow all operations" ON trades FOR ALL USING (true);""")
            print("="*80)
            print("5. After running the SQL, restart the bot")
            print("="*80)

    # Per-session counter snapshots. Captured at start_session() so that
    # end_session() can compute a true per-session delta even if the bot
    # instance is long-lived and accumulates lifetime counters. Also
    # initialized in __init__() with the same defaults; both locations
    # must agree so attribute access works even before __init__() runs
    # (e.g., during Mock-based tests that bypass __init__).
    _session_start_symbols: int = 0
    _session_start_trades: int = 0
    _session_start_errors: int = 0

    def start_session(self):
        """Start a new trading session.

        Resets per-session counters so end_session() captures this session's
        work, not lifetime cumulative counts. Without this, a long-lived
        SmartTradingBot instance re-entering the loop would write misleading
        per-session totals (see BOT-001 / audit
        2026-09-10_024500_smartbot-runtime-state-read-only-investigation.md).

        True lifetime / account-level metrics (peak_portfolio_value,
        daily_starting_value, etc.) are NOT reset.
        """
        # Capture lifetime totals at session start so end_session() can compute
        # a defensive per-session delta even if a future regression forgets
        # to call this method's reset path.
        self._session_start_symbols = self.symbols_processed
        self._session_start_trades = self.trades_executed
        self._session_start_errors = self.errors_count

        # Authoritative reset: per-session counters start at zero.
        self.symbols_processed = 0
        self.trades_executed = 0
        self.errors_count = 0

        if self.db.is_available():
            self.session_id = self.db.create_session(
                bot_version="2.1.0",
                configuration={
                    "sma_fast": self.sma_fast,
                    "sma_slow": self.sma_slow,
                    "rsi_period": self.rsi_period,
                    "trade_amount": self.trade_amount
                },
                is_paper_trading=True,
                notes="Smart bot with simple REST API"
            )

        logging.info(f"🚀 Started session {self.session_id or 'LOCAL-MODE'}")

    def end_session(self):
        """End the current trading session.

        Persists per-session deltas computed from the snapshot captured by
        start_session(). If start_session() was never called, the defensive
        delta falls back to the current cumulative value (which is the best
        estimate available). Either way, the value persisted to the database
        is this session's work, not lifetime cumulative counts.
        """
        # Per-session deltas. If start_session() was not called, snapshot
        # baselines default to 0 (set as class-level defaults above), so the
        # delta is the cumulative count. This is the safe fallback: it
        # over-reports rather than silently dropping data.
        symbols_delta = max(0, self.symbols_processed - self._session_start_symbols)
        trades_delta = max(0, self.trades_executed - self._session_start_trades)
        errors_delta = max(0, self.errors_count - self._session_start_errors)

        if self.db.is_available() and self.session_id:
            self.db.update_session(self.session_id, {
                "session_end": datetime.now(timezone.utc).isoformat(),
                "total_symbols_processed": symbols_delta,
                "total_trades_executed": trades_delta,
                "error_count": errors_delta,
                "status": "ENDED",
            })

        logging.info(
            f"🏁 Session ended: {symbols_delta} symbols, {trades_delta} trades, "
            f"{errors_delta} errors"
        )

    def mark_session_failed(self, reason: str = "exception") -> None:
        """Mark the current session FAILED without resetting counters.

        Use this from a top-level except handler that catches a crash while
        a session is active. The session_end timestamp and reason are
        persisted, but counters are persisted too (best-effort) so an
        operator can see how much work was done before the failure.
        """
        if not (self.db and self.db.is_available() and self.session_id):
            return
        try:
            symbols_delta = max(0, self.symbols_processed - self._session_start_symbols)
            trades_delta = max(0, self.trades_executed - self._session_start_trades)
            errors_delta = max(0, self.errors_count - self._session_start_errors)
            # Read the existing notes so we can append the failure reason
            # without losing the original session context.
            existing = ""
            try:
                sessions = self.db.get_sessions(limit=200)
                for s in sessions:
                    if s.get("id") == self.session_id:
                        existing = s.get("notes") or ""
                        break
            except Exception:
                pass
            new_notes = (
                f"{existing} [FAILED: {reason}]" if existing else f"[FAILED: {reason}]"
            )
            self.db.update_session(
                self.session_id,
                {
                    "session_end": datetime.now(timezone.utc).isoformat(),
                    "total_symbols_processed": symbols_delta,
                    "total_trades_executed": trades_delta,
                    "error_count": errors_delta,
                    "status": "FAILED",
                    "notes": new_notes,
                },
            )
        except Exception as e:
            logging.warning(f"mark_session_failed could not persist FAILED state: {e}")

    def _finalize_active_session_on_shutdown(self, reason: str = "shutdown") -> None:
        """BOT-002: finalize the in-progress session on graceful shutdown.

        Called from run_continuous_loop's KeyboardInterrupt / SystemExit
        handlers so the in-progress session row in trading_sessions is
        always closed (status=ENDED) before the process exits. Without
        this, systemd's SIGTERM would leave the session ACTIVE in the DB
        with no session_end timestamp; the BOT-001 reap-at-startup logic
        would close it on the next boot, but the audit trail loses the
        exact shutdown moment.

        Idempotent: if no session_id is set, this is a no-op. If
        end_session has already run for this session, it is also a
        no-op (the DB write will overwrite the same row but with the
        same values).
        """
        if not self.session_id:
            return
        try:
            logging.info(
                f"🛑 Finalizing session {self.session_id} on shutdown ({reason})"
            )
            self.end_session()
        except Exception as e:
            logging.warning(
                f"Shutdown session finalize failed for {self.session_id}: {e}; "
                f"falling back to mark_session_failed"
            )
            try:
                self.mark_session_failed(reason=f"shutdown: {reason}")
            except Exception as ee:
                logging.warning(f"mark_session_failed fallback also failed: {ee}")

    def reap_stale_sessions(self, max_age_seconds: int = 86400) -> int:
        """At startup, transition any stale-open sessions to FAILED.

        Returns the number of rows reaped. Called from SmartTradingBot.__init__
        so that crashes/reboots never leave behind phantom ACTIVE rows.
        max_age_seconds bounds the reaper to rows older than that; sessions
        started very recently are left alone so a normal startup does not
        reap its own just-created session.
        """
        if not self.db or not self.db.is_available():
            return 0
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)
        return self.db.close_stale_sessions(cutoff.isoformat(), reason="startup-reap")

    def get_session_counters(self) -> Dict[str, int]:
        """Return the current per-session counters and their lifetime baselines.

        Exposed for tests and operational observability. The deltas are what
        will be persisted on the next end_session() call.
        """
        return {
            "symbols_processed": self.symbols_processed,
            "trades_executed": self.trades_executed,
            "errors_count": self.errors_count,
            "session_start_symbols": self._session_start_symbols,
            "session_start_trades": self._session_start_trades,
            "session_start_errors": self._session_start_errors,
            "session_id": self.session_id,
        }

    def _load_effective_strategy_settings(self):
        """
        Load schema-defined strategy settings from DB overrides.

        Invalid persisted values are logged and ignored by keeping constructor
        defaults. The startup log is deterministic, bounded, and contains only
        non-secret strategy setting keys from the authoritative schema.
        """
        try:
            # REBAL-40-50-10: one-time, explicit, idempotent normalization of a
            # persisted LEGACY default (exactly 60.0) to the current schema
            # default. Custom/malformed values are untouched; a second run is a
            # no-op. Models normalize_swing_order_label_prefixes.
            try:
                allocation_policy.normalize_persisted_long_term_budget_pct(
                    settings_service,
                    settings_service.STRATEGY_SETTINGS_SCHEMA[
                        allocation_policy.LONG_TERM_BUDGET_PCT_KEY
                    ].default,
                )
            except Exception as migration_error:  # never block startup
                logging.warning(
                    "long_term_budget_pct normalization skipped: %s",
                    migration_error,
                )
            effective_settings = settings_service.load_effective_strategy_settings()
            for key, value in effective_settings.items():
                if hasattr(self, key):
                    setattr(self, key, value)
            if "atr_position_size_pct" in effective_settings:
                self.risk_per_trade = self.atr_position_size_pct / 100
            logging.info(
                "Effective strategy settings: %s",
                settings_service.format_effective_strategy_settings_for_log(effective_settings),
            )
        except Exception as e:
            logging.warning(f"Could not load effective strategy settings from DB: {e}")

    def _detect_rate_limit_error(self, error_message):
        """Detect if error is a rate limit error"""
        rate_limit_indicators = [
            "429", "quota", "rate limit", "exceeded your current quota",
            "requests per day", "rate-limits", "too many requests"
        ]
        return any(indicator.lower() in str(error_message).lower() for indicator in rate_limit_indicators)

    def _detect_ai_failure_error(self, error_message):
        """Detect if error indicates AI service failure"""
        ai_failure_indicators = [
            "finish_reason", "response.text", "valid `Part`", "none were returned",
            "connection error", "service unavailable", "internal error",
            "safety filter", "blocked response", "content filtering"
        ]
        return any(indicator.lower() in str(error_message).lower() for indicator in ai_failure_indicators)

    def _handle_rate_limit_error(self, error_message):
        """Handle rate limit error by attempting AI fallback, then disabling AI temporarily"""
        error_str = str(error_message)

        # Try AI provider fallback first
        if self.ai.is_configured:
            provider_before = self.ai.current_provider
            logging.warning(f"🔄 AI error detected, attempting provider fallback...")

            if self.ai.try_fallback_provider():
                provider_after = self.ai.current_provider
                if provider_after != provider_before:
                    logging.info(f"✅ Successfully switched AI provider: {provider_before} → {provider_after}")
                    print(f"\n🔄 SWITCHED AI PROVIDER: {provider_before.upper()} → {provider_after.upper()}")
                    return  # Don't disable AI if fallback succeeded
                else:
                    logging.warning(f"⚠️  AI fallback kept same provider: {provider_after}")
            else:
                logging.error("❌ AI provider fallback failed")

        # If fallback failed or not available, disable AI temporarily
        self.rate_limit_detected = True
        self.rate_limit_count += 1
        self.last_rate_limit_time = datetime.now()

        if self._detect_ai_failure_error(str(error_message)):
            if "finish_reason" in str(error_message) or "safety" in str(error_message).lower():
                print(f"\n⚠️  AI CONTENT FILTERING DETECTED (#{self.rate_limit_count})")
                print(f"🔄 Google AI is blocking financial content - switching to technical analysis")
            else:
                print(f"\n⚠️  AI SERVICE ISSUE DETECTED (#{self.rate_limit_count})")
                print(f"🔄 Temporarily disabling AI due to service issues")
        else:
            print(f"\n⚠️  RATE LIMIT DETECTED (#{self.rate_limit_count})")
            print(f"🔄 Automatically disabling AI to continue with technical analysis only")

        print(f"📱 Error: {str(error_message)[:100]}{'...' if len(str(error_message)) > 100 else ''}")
        logging.warning(f"AI issue detected, count: {self.rate_limit_count}, AI disabled")

    def _should_retry_ai(self):
        """Determine if we should try re-enabling AI after rate limit"""
        if not self.rate_limit_detected:
            return True

        # Try re-enabling AI after 1 hour, or every 10 loops if we've had multiple rate limits
        if self.last_rate_limit_time:
            time_since_rate_limit = datetime.now() - self.last_rate_limit_time

            # After 1 hour, try re-enabling
            if time_since_rate_limit > timedelta(hours=1):
                self.rate_limit_detected = False
                print(f"\n🔄 Attempting to re-enable AI (1 hour since last rate limit)")
                return True

        return False

    def get_ai_recommended_tickers(self, portfolio_analysis: Dict) -> List[str]:
        """Get AI-recommended tickers based on portfolio analysis"""
        if not self.ai.is_configured:
            logging.warning("⚠️ AI not configured, using smart fallback")
            return self._get_smart_fallback_tickers(portfolio_analysis)

        # If AI has failed multiple times recently, skip AI for ticker selection
        if self.rate_limit_detected:
            logging.info("🔄 AI temporarily disabled, using smart fallback for ticker selection")
            return self._get_smart_fallback_tickers(portfolio_analysis)

        try:
            # If AI has been problematic recently, skip AI and use smart fallback
            if self.rate_limit_detected:
                logging.info("🔄 AI disabled due to rate limits, using smart fallback ticker selection")
                return self._get_smart_fallback_tickers(portfolio_analysis)

            # Get recently researched tickers to avoid recommending them again
            recently_researched = self.get_recently_researched_tickers(cooldown_minutes=240)
            if recently_researched:
                print(f"\n🔍 Recently researched tickers to EXCLUDE ({len(recently_researched)}): {', '.join(recently_researched[:20])}")
                logging.info(f"🔍 Recently researched tickers to EXCLUDE ({len(recently_researched)}): {', '.join(recently_researched[:20])}")
            else:
                print("\n🔍 No recently researched tickers in cooldown period")
                logging.info("🔍 No recently researched tickers in cooldown period")

            # Prepare portfolio context for AI
            portfolio_context = {
                'total_value': portfolio_analysis.get('total_value', 0),
                'positions': portfolio_analysis.get('total_positions', 0),
                'cash_percentage': portfolio_analysis.get('cash_percentage', 0),
                'concentration_risk': portfolio_analysis.get('concentration_risk', 0),
                'top_holdings': portfolio_analysis.get('top_holdings', []),
                'sector_allocation': portfolio_analysis.get('sector_allocation', {}),
                'underperforming_positions': portfolio_analysis.get('underperforming_positions', []),
                'high_concentration_positions': portfolio_analysis.get('high_concentration_positions', []),
                'recently_researched': recently_researched
            }

            # Format exclusion list for prompt (comma-separated string)
            exclusion_list = ', '.join(recently_researched) if recently_researched else 'NONE'

            prompt = f"""
            For educational purposes, suggest 30 stock symbols to analyze based on this portfolio study.

            Portfolio Educational Data:
            - Portfolio Value: ${portfolio_context['total_value']:,.2f}
            - Position Count: {portfolio_context['positions']}
            - Cash Allocation: {portfolio_context['cash_percentage']:.1f}%
            - Concentration Level: {portfolio_context['concentration_risk']:.1f}% in top 5 positions

            Current Holdings Study: {portfolio_context['top_holdings'][:5]}
            Sector Distribution: {portfolio_context['sector_allocation']}
            Lower Performance Holdings: {portfolio_context['underperforming_positions'][:3]}
            High Concentration Holdings: {portfolio_context['high_concentration_positions']}

            ⚠️  ⚠️  ⚠️  MANDATORY EXCLUSION LIST - YOU MUST NOT RECOMMEND ANY OF THESE  ⚠️  ⚠️  ⚠️
            EXCLUSION LIST (tickers analyzed in the last 60 minutes):
            {exclusion_list}

            ⚠️  FAILURE TO FOLLOW THIS INSTRUCTION WILL RESULT IN INVALID RESPONSE.
            ⚠️  Every single ticker in your response MUST be different from the exclusion list above.

            Please suggest NEW symbols for educational analysis considering:
            1. Portfolio diversification patterns
            2. Sector balance opportunities
            3. Market growth sectors (for educational study)
            4. Stability analysis options
            5. Alternative holdings for comparison study

            Return educational data in JSON format:
            {{
                "recommended_tickers": ["30 DIFFERENT ticker symbols - NONE OF WHICH APPEAR IN THE EXCLUSION LIST ABOVE"],
                "reasoning": "Educational analysis approach explanation",
                "focus_areas": ["diversification_study", "sector_analysis", "growth_patterns", ...]
            }}

            Focus on liquid, well-known stocks (Apple, Microsoft, JPM, etc). Avoid penny stocks, ETFs, and recently analyzed symbols.
            Prioritize fresh analysis opportunities not in the recently researched list.
            """

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

            try:
                response = loop.run_until_complete(self.ai.analyze_with_context(prompt, "portfolio_ticker_selection"))

                if isinstance(response, dict) and 'recommended_tickers' in response:
                    tickers = response['recommended_tickers'][:30]  # Limit to 30
                    reasoning = response.get('reasoning', 'No reasoning provided')
                    focus_areas = response.get('focus_areas', [])

                    # Print ticker selection summary for visibility
                    print("\n" + "="*60)
                    print("🧠 AI TICKER SELECTION SUMMARY")
                    print("="*60)
                    print(f"📋 Strategy: {reasoning}")
                    print(f"🎯 Focus Areas: {', '.join(focus_areas)}")
                    print(f"📊 Recommended Tickers ({len(tickers)}): {', '.join(tickers[:10])}{'...' if len(tickers) > 10 else ''}")

                    # Also log
                    logging.info("\n" + "="*60)
                    logging.info("🧠 AI TICKER SELECTION SUMMARY")
                    logging.info("="*60)
                    logging.info(f"📋 Strategy: {reasoning}")
                    logging.info(f"🎯 Focus Areas: {', '.join(focus_areas)}")
                    logging.info(f"📊 Recommended Tickers ({len(tickers)}): {', '.join(tickers[:10])}{'...' if len(tickers) > 10 else ''}")
                    # Print reasoning for visibility
                    print("\n🔍 WHY THESE TICKERS WERE CHOSEN:")
                    if 'diversification' in focus_areas:
                        print("   📈 Diversification: Reduce concentration risk")
                    if 'growth' in focus_areas:
                        print("   🚀 Growth: Deploy excess cash in quality stocks")
                    if 'defensive' in focus_areas:
                        print("   🛡️  Defensive: Improve win rate with stable positions")
                    if 'quality' in focus_areas:
                        print("   ⭐ Quality: Focus on established, liquid companies")
                    print("="*60)

                    # Also log
                    logging.info("\n🔍 WHY THESE TICKERS WERE CHOSEN:")
                    if 'diversification' in focus_areas:
                        logging.info("   📈 Diversification: Reduce concentration risk")
                    if 'growth' in focus_areas:
                        logging.info("   🚀 Growth: Deploy excess cash in quality stocks")
                    if 'defensive' in focus_areas:
                        logging.info("   🛡️  Defensive: Improve win rate with stable positions")
                    if 'quality' in focus_areas:
                        logging.info("   ⭐ Quality: Focus on established, liquid companies")
                    logging.info("="*60)

                    # Filter out tickers in research cooldown before returning
                    cooldown_filtered_tickers = self.filter_tickers_by_cooldown(tickers, cooldown_minutes=240)

                    # Log which tickers were filtered out to diagnose AI ignoring exclusions
                    filtered_out = set(tickers) - set(cooldown_filtered_tickers)
                    if filtered_out:
                        print(f"\n⚠️  AI IGNORED EXCLUSION LIST! Recommended {len(filtered_out)} tickers in cooldown: {list(filtered_out)[:10]}")
                        logging.warning(f"⚠️  AI recommended {len(filtered_out)} tickers in cooldown (ignored instructions): {list(filtered_out)[:10]}")

                    # If AI ignored exclusions too badly, use fallback instead
                    if len(cooldown_filtered_tickers) < 5:
                        logging.warning(f"⚠️  AI ignored exclusion list! Only {len(cooldown_filtered_tickers)} valid tickers. Using smart fallback.")
                        print(f"\n⚠️  AI failed to respect exclusion list. Using smart fallback ticker selection...")
                        return self._get_smart_fallback_tickers(portfolio_analysis)

                    print(f"📊 AI recommended {len(tickers)} tickers, {len(cooldown_filtered_tickers)} available after filtering")
                    logging.info(f"📊 AI recommended {len(tickers)} tickers, {len(cooldown_filtered_tickers)} available after filtering")

                    return cooldown_filtered_tickers
                else:
                    # Provide detailed diagnosis of why AI response was invalid
                    response_type = type(response).__name__
                    if response is None:
                        logging.warning("⚠️ AI returned None response (likely API failure or safety filter), using smart fallback")
                    elif isinstance(response, str):
                        preview = response[:100] + "..." if len(response) > 100 else response
                        logging.warning(f"⚠️ AI returned string instead of JSON dict: '{preview}', using smart fallback")
                    elif isinstance(response, dict):
                        missing_keys = []
                        if 'recommended_tickers' not in response:
                            missing_keys.append('recommended_tickers')
                        available_keys = list(response.keys())
                        logging.warning(f"⚠️ AI returned dict missing required keys {missing_keys}. Available keys: {available_keys}, using smart fallback")
                    else:
                        logging.warning(f"⚠️ AI returned unexpected type {response_type}: {str(response)[:100]}, using smart fallback")
                    return self._get_smart_fallback_tickers(portfolio_analysis)

            finally:
                loop.close()

        except Exception as e:
            error_msg = str(e)
            if "429" in error_msg or "quota" in error_msg.lower():
                logging.error(f"❌ AI ticker recommendations failed: Rate limit exceeded - {error_msg[:200]}")
            elif "safety" in error_msg.lower() or "block" in error_msg.lower():
                logging.error(f"❌ AI ticker recommendations failed: Safety filter blocked request - {error_msg[:200]}")
            elif "timeout" in error_msg.lower():
                logging.error(f"❌ AI ticker recommendations failed: Request timeout - {error_msg[:200]}")
            elif "json" in error_msg.lower() or "parse" in error_msg.lower():
                logging.error(f"❌ AI ticker recommendations failed: JSON parsing error - {error_msg[:200]}")
            else:
                logging.error(f"❌ AI ticker recommendations failed: {type(e).__name__} - {error_msg[:200]}")
            return self._get_smart_fallback_tickers(portfolio_analysis)

    def _get_smart_fallback_tickers(self, portfolio_analysis: Dict) -> List[str]:
        """Intelligent fallback ticker selection based on portfolio analysis"""
        # Get recently researched tickers to avoid repeating them
        recently_researched = self.get_recently_researched_tickers(cooldown_minutes=240)

        fallback_tickers = []
        all_candidate_tickers = []

        # High concentration risk - add diversification tickers
        concentration_risk = portfolio_analysis.get('concentration_risk', 0)
        if concentration_risk > 50:
            # Add diversified large caps
            diversification_tickers = ['AAPL', 'MSFT', 'GOOGL', 'AMZN', 'TSLA', 'NVDA', 'META', 'JPM', 'JNJ', 'V', 'MA', 'UNH', 'BRK.B', 'LLY', 'WMT']
            all_candidate_tickers.extend(diversification_tickers)
            logging.info(f"🎯 High concentration risk ({concentration_risk:.1f}%) - adding diversification stocks")

        # High cash percentage - add growth tickers
        cash_percentage = portfolio_analysis.get('cash_percentage', 0)
        if cash_percentage > 80:
            # Add growth and tech stocks
            growth_tickers = ['AMD', 'NFLX', 'CRM', 'ADBE', 'PYPL', 'UBER', 'SQ', 'ROKU', 'ZM', 'SHOP', 'SNOW', 'PLTR', 'NET', 'DDOG', 'OKTA']
            all_candidate_tickers.extend(growth_tickers)
            logging.info(f"💰 High cash percentage ({cash_percentage:.1f}%) - adding growth stocks")

        # Add stable picks and additional quality stocks
        stable_tickers = ['KO', 'PG', 'WMT', 'HD', 'VZ', 'T', 'PFE', 'XOM', 'CVX', 'BAC', 'IBM', 'INTC', 'ORCL', 'CSCO', 'MRK', 'ABT', 'TMO', 'COST', 'LOW', 'TGT']
        all_candidate_tickers.extend(stable_tickers)

        # Add more variety to avoid recent research patterns
        additional_variety = ['DIS', 'BABA', 'NKE', 'SBUX', 'MCD', 'MMM', 'CAT', 'GE', 'F', 'GM', 'DAL', 'UAL', 'SPCE', 'COIN', 'SQ', 'RIVN', 'LCID', 'NIO', 'XPEV', 'LI']
        all_candidate_tickers.extend(additional_variety)

        # Filter out recently researched tickers to provide variety
        for ticker in all_candidate_tickers:
            if ticker not in recently_researched and ticker not in fallback_tickers:
                fallback_tickers.append(ticker)

        # If we don't have enough variety, add from recently researched as last resort
        if len(fallback_tickers) < 15:
            logging.info(f"📊 Adding recently researched tickers as fallback ({len(fallback_tickers)} < 15)")
            for ticker in all_candidate_tickers:
                if ticker not in fallback_tickers:
                    fallback_tickers.append(ticker)

        # Ensure we have enough tickers
        unique_tickers = list(dict.fromkeys(fallback_tickers))  # Preserves order
        selected = unique_tickers[:30]  # Limit to 30

        print("\n" + "="*60)
        print("🧠 SMART FALLBACK TICKER SELECTION")
        print("="*60)
        print(f"📋 Strategy: Portfolio-based intelligent selection avoiding recent research")
        print(f"🎯 Focus: Concentration risk: {concentration_risk:.1f}%, Cash: {cash_percentage:.1f}%")
        print(f"⏰ Recently researched ({len(recently_researched)}): {', '.join(recently_researched[:5])}{'...' if len(recently_researched) > 5 else ''}")
        print(f"📊 Selected Tickers ({len(selected)}): {', '.join(selected[:10])}{'...' if len(selected) > 10 else ''}")
        print("="*60)

        # Filter out tickers in research cooldown before returning
        cooldown_filtered_tickers = self.filter_tickers_by_cooldown(selected, cooldown_minutes=240)

        # If too few tickers after cooldown filtering, get fresh ticker list
        if len(cooldown_filtered_tickers) < 10:
            logging.warning(f"⚠️  Fallback: Only {len(cooldown_filtered_tickers)} tickers after cooldown")
            logging.info("🔄 Generating fresh ticker list excluding cooldown, orders, and portfolio positions...")
            cooldown_filtered_tickers = self._get_fresh_ticker_list(target_count=30)

        logging.info(f"📊 Smart fallback selected {len(selected)} tickers, {len(cooldown_filtered_tickers)} available after filtering")
        return cooldown_filtered_tickers

    def _build_asset_tolerant(self, raw_asset: Any) -> Any:
        """
        Build a strictly-validated ``alpaca.trading.models.Asset`` from one raw
        asset record.

        Policy for unknown exchange codes (UNIVERSE POLICY, documented here so
        it persists with the code):

        * ``Asset.exchange`` is typed as the ``AssetExchange`` enum. When the
          broker introduces a new exchange code the installed alpaca-py does
          not know (e.g. ``TXSE``, first returned 2026-10-19), strict
          validation of the WHOLE ``list[Asset]`` response fails and the whole
          universe collapses to zero symbols.
        * The repair is per-record and fail-closed: this builder performs
          FULL strict validation. A record that fails is skipped by
          :meth:`_fetch_assets_resilient` and reported. No record is partially
          trusted, no field is globally relaxed, and exchange validation is
          never disabled.
        * Consequence: until alpaca-py ships ``TXSE``, TXSE-listed symbols are
          absent from the universe. That is a bounded, logged, and
          intentional completeness gap rather than a total outage.
        """
        from alpaca.trading.models import Asset  # local import: SDK-only dependency

        return Asset(**raw_asset)

    def _fetch_assets_resilient(self) -> List[Any]:
        """
        Fetch the asset universe without letting ONE bad record empty it.

        Fast path: ``trading_client.get_all_assets()`` (unchanged behavior).

        If and only if that raises a pydantic ``ValidationError`` caused by
        per-record model validation, retry against the raw response and
        validate record-by-record, so a single unknown value (for example the
        exchange code ``TXSE`` the installed SDK does not model) cannot disable
        the entire universe. Records that fail per-record validation are
        SKIPPED — never partially trusted — and the skip count plus a bounded
        sample are logged so the universe-completeness impact stays
        observable.

        Genuine request-level failures (HTTP errors, auth errors, network
        errors) are NOT handled here: they propagate to the caller, which logs
        them at ERROR level. A request-level failure is never silently turned
        into a partial or empty list.
        """
        from pydantic import ValidationError

        try:
            return list(self.trading_client.get_all_assets())
        except ValidationError as exc:
            _strict_failure = exc
            logging.warning(
                "⚠️  Asset response failed strict alpaca-py validation (%s). "
                "Retrying with per-record validation so a single unmodelled "
                "field cannot empty the universe.",
                str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__,
            )

        # Raw response: the SDK applies List[Asset] validation only inside
        # get_all_assets(); the underlying GET returns plain dicts.
        get_fn = getattr(self.trading_client, "get", None)
        if get_fn is None:
            # Client does not expose raw records (e.g. mock clients). Re-raise
            # the original failure so the caller logs it rather than pretending
            # the universe loaded.
            raise _strict_failure

        raw_assets = get_fn("/assets", {})
        if isinstance(raw_assets, dict):
            # Some SDK versions wrap the payload; unwrap defensively.
            raw_assets = raw_assets.get("assets") or raw_assets.get("data") or []

        assets: List[Any] = []
        skipped: List[Tuple[str, str]] = []
        for raw in raw_assets:
            try:
                assets.append(self._build_asset_tolerant(raw))
            except ValidationError as record_exc:
                try:
                    symbol = str(dict(raw).get("symbol", ""))
                except Exception:
                    symbol = "<unreadable record>"
                skipped.append((symbol, self._describe_validation_failure(record_exc, raw)))

        if skipped:
            sample = "; ".join(f"{s or '<no symbol>'}: {r}" for s, r in skipped[:3])
            more = "" if len(skipped) <= 3 else f" (+{len(skipped) - 3} more)"
            logging.warning(
                "⚠️  Skipped %d of %d asset records the installed alpaca-py "
                "cannot model (most likely a new broker exchange code). "
                "Universe completeness impact: %d symbols unavailable. "
                "Sample: %s%s",
                len(skipped),
                len(raw_assets),
                len(skipped),
                sample,
                more,
            )
        return assets

    @staticmethod
    def _describe_validation_failure(exc: Exception, raw_asset: Any) -> str:
        """Summarize WHY one asset record was skipped, naming the culprit field."""
        try:
            fields = [str(err.get("loc")) for err in exc.errors()]  # type: ignore[attr-defined]
        except Exception:
            fields = []
        culprits = ", ".join(f for f in fields if f) or "unknown field"
        exchange = None
        try:
            exchange = dict(raw_asset).get("exchange")
        except Exception:
            pass
        return f"unmodelled field(s) {culprits}" + (f"; reported exchange={exchange!r}" if exchange is not None else "")

    # ------------------------------------------------------------------
    # NOBUY-FIX-001 FIX 2 — junk security-type / penny-stock universe filter
    # ------------------------------------------------------------------
    #
    # Warrants, rights and units (AMACW, FDMMW, PECEW, DAAQU, CHARR, BRLSW)
    # carry a 5-letter ticker whose last letter is W/R/U, but so does no
    # normal US common stock (common-stock tickers are 1-4 letters; a 5th
    # letter is a security-type suffix, anything after a '.' is a class
    # suffix e.g. BRK.B). The suffix pattern is therefore the reliable
    # check; the asset name is used as a secondary signal for records whose
    # ticker does not follow the convention. The name check is deliberately
    # narrow (whole-token "Warrant(s)/Right(s)/Unit(s)") so that legitimate
    # companies whose names merely contain e.g. "UNITED" or "WRIGHT" are
    # never excluded, and ETFs (SPY, IWM, QQQI) are never matched.
    UNIVERSE_MIN_PRICE_DEFAULT = 5.00  # default price floor, see settings key
    _JUNK_SUFFIX_LETTERS = frozenset({"W", "R", "U"})
    _JUNK_NAME_TOKENS = frozenset({
        "WARRANT", "WARRANTS", "RIGHT", "RIGHTS", "UNIT", "UNITS",
    })

    @classmethod
    def is_junk_security(cls, symbol: str, name: Optional[str] = None) -> bool:
        """
        True when the asset is a warrant/right/unit rather than a common
        stock or ETF. Conservative: only 5-letter tickers ending in W/R/U
        (no '.') and whole-token warrant/right/unit names match.
        """
        try:
            sym = str(symbol or "").strip().upper()
        except Exception:
            sym = ""
        if "." not in sym and len(sym) == 5 and sym[-1] in cls._JUNK_SUFFIX_LETTERS:
            return True
        if name:
            try:
                tokens = {
                    t.strip(".,;:()[]'\"").upper()
                    for t in str(name).split()
                }
            except Exception:
                tokens = set()
            if tokens & cls._JUNK_NAME_TOKENS:
                return True
        return False

    def _universe_min_price_value(self) -> float:
        """Configured universe price floor as a float (<=0 means disabled)."""
        min_price = getattr(self, "universe_min_price", self.UNIVERSE_MIN_PRICE_DEFAULT)
        try:
            return float(min_price)
        except (TypeError, ValueError):
            return float(self.UNIVERSE_MIN_PRICE_DEFAULT)

    def _passes_price_floor_value(self, price) -> bool:
        """
        NOBUY-FIX-001 FIX 2 (rev): pure, ZERO-API price floor check.

        Used ONLY where a price is already in hand (the ~30-symbol analysis
        batch), so enforcing the floor never costs an extra market-data
        request. Fail-open: a missing/non-finite/non-positive price passes,
        so a data outage never silently excludes a symbol.
        """
        min_price = self._universe_min_price_value()
        if min_price <= 0:
            return True
        try:
            value = float(price)
        except (TypeError, ValueError):
            return True
        try:
            if pd.isna(value) or value <= 0:
                return True
        except (TypeError, ValueError):
            return True
        return value >= min_price

    def _price_floor_ineligible_result(
        self,
        symbol: str,
        price,
        latest,
        multi_timeframe: bool = False,
        daily_signal=None,
        hourly_signal=None,
    ) -> Dict:
        """
        NOBUY-FIX-001 FIX 2 (rev): clean, non-actionable HOLD for a symbol
        below the universe price floor.

        Built from indicators that are already loaded, so it costs ZERO
        extra API calls. The mark ``universe_price_floor_ineligible`` is
        read by ``_build_decision_snapshot`` so the persisted OBS-001 /
        OBS-002 decision row says "ineligible on the universe price
        floor" instead of a generic "no actionable signal". No scoring or
        BUY/SELL evaluation runs for such a symbol.
        """
        min_price = self._universe_min_price_value()

        def _safe(col, fallback=None):
            try:
                value = latest.get(col, fallback)
            except Exception:
                return fallback
            try:
                if value is None or pd.isna(value):
                    return fallback
            except (TypeError, ValueError):
                return fallback
            return value

        try:
            price_value = float(price)
        except (TypeError, ValueError):
            price_value = price

        result = {
            'symbol': symbol,
            'price': price_value,
            'sma_fast': _safe(f'SMA_{getattr(self, "sma_fast", 10)}'),
            'sma_slow': _safe(f'SMA_{getattr(self, "sma_slow", 30)}'),
            'rsi': _safe('RSI'),
            'signal': 'HOLD',
            'signal_strength': 'WEAK',
            'buy_criteria': [],
            'passes_all_buy_criteria': False,
            'filter_results': {},
            'blocked_by': None,
            'blocked_count': 0,
            'timestamp': _safe('timestamp', datetime.now(timezone.utc)),
            'universe_price_floor_ineligible': True,
            'universe_min_price': min_price,
        }
        if multi_timeframe:
            # MTF BUY OBSERVABILITY: keep the same stamped contract as a
            # normal MTF result so the snapshot's multi_timeframe block is
            # populated from decision-time facts only.
            self._last_mtf_outcome = None
            self._last_mtf_reason = None
            self._last_mtf_daily_signal = daily_signal
            self._last_mtf_hourly_signal = hourly_signal
            self._last_mtf_hourly_data_available = (
                hourly_signal is not None
            )
            result['multi_timeframe'] = True
            result['daily_signal'] = daily_signal
            result['hourly_signal'] = hourly_signal
            result['mtf_outcome'] = None
            result['mtf_reason'] = None
            result['mtf_hourly_data_available'] = (
                self._last_mtf_hourly_data_available
            )
        logging.debug(
            f"⏭️ {symbol}: below universe price floor "
            f"(${min_price:.2f}); HOLD without scoring"
        )
        try:
            self.mark_recent_research(symbol)
        except Exception as _e:
            logging.debug(f"price-floor research mark failed for {symbol}: {_e}")
        return result

    def get_all_us_symbols(self) -> List[str]:
        """
        Get all tradeable US stock symbols.

        Universe-completeness policy: a single asset record the installed
        alpaca-py cannot model (for example the new ``TXSE`` exchange code
        returned by Alpaca since 2026-10-19) MUST NOT disable the entire
        universe. Such records are skipped and reported with a count and a
        bounded sample. All eligibility filters below are unchanged and still
        apply to every asset that loads.
        """
        try:
            assets = self._fetch_assets_resilient()
            # Filter for active, tradable US equity assets.
            # NOBUY-FIX-001 FIX 2: warrants/rights/units and sub-$5 stocks
            # are dropped BEFORE they can enter the scan queue (they used
            # to score 100/100 and dominate the queue, then all fail the
            # volume gate).
            symbols = []
            junk_skipped = 0
            for asset in assets:
                try:
                    # Unchanged eligibility comparison (pinned by
                    # tests/test_universe_txse_resilience.py).
                    if (asset.tradable and
                        str(asset.status) == 'AssetStatus.ACTIVE' and
                        str(asset.asset_class) == 'AssetClass.US_EQUITY'):
                        candidate = asset.symbol
                    else:
                        continue
                except Exception:
                    # If we can't check the attributes, just check tradable
                    if not asset.tradable:
                        continue
                    candidate = asset.symbol

                asset_name = getattr(asset, "name", None)
                if self.is_junk_security(candidate, asset_name):
                    junk_skipped += 1
                    continue
                # NOBUY-FIX-001 FIX 2 (rev): NO price check here. This loop
                # runs over every active US equity (~10k+) twice per cycle,
                # so any per-symbol get_market_data() call would mean
                # thousands of Alpaca requests per cycle. The $5 floor is
                # enforced later, at analysis time, from the daily bar that
                # is already fetched for the small (~30 symbol) batch.
                symbols.append(candidate)
            if junk_skipped:
                logging.info(
                    "Universe filter: skipped %d warrant/right/unit symbols",
                    junk_skipped,
                )
            if not symbols and assets:
                logging.warning(
                    "⚠️  Loaded %d assets but filtered to 0 US equity symbols; "
                    "universe may be incomplete.",
                    len(assets),
                )
            logging.info(f"📊 Retrieved {len(symbols)} tradeable symbols")
            return symbols
        except Exception as e:
            # Request-level failure (HTTP/auth/network) or an unrecoverable
            # client limitation. Logged loudly and surfaced as an empty
            # universe; never silently swallowed.
            logging.error(f"❌ Failed to get symbols: {e}")
            return []

    def rank_by_relative_strength(self, symbols: List[str], lookback_days: int = 20, top_n: int = 150) -> List[str]:
        """
        Score and rank symbols by relative strength vs SPY.

        Composite score (0-100):
          - RS excess return vs SPY 20-day (0-40 pts)
          - Proximity to 52-week high      (0-30 pts)
          - Current volume vs 20-day avg   (0-30 pts)

        Falls back to original order if SPY data unavailable.
        """
        try:
            spy_df = self.get_market_data('SPY')
            if spy_df is None or len(spy_df) < lookback_days:
                return symbols[:top_n]

            spy_start = float(spy_df['close'].iloc[-lookback_days])
            spy_end = float(spy_df['close'].iloc[-1])
            spy_return = (spy_end - spy_start) / spy_start if spy_start else 0.0

            scored = []
            for sym in symbols:
                try:
                    df = self.get_market_data(sym)
                    if df is None or len(df) < max(lookback_days, 30):
                        continue

                    # 1. Relative strength vs SPY
                    stock_start = float(df['close'].iloc[-lookback_days])
                    stock_end = float(df['close'].iloc[-1])
                    stock_return = (stock_end - stock_start) / stock_start if stock_start else 0.0
                    rs_excess = stock_return - spy_return
                    rs_score = max(0.0, min(40.0, (rs_excess + 0.10) * 200.0))

                    # 2. Proximity to 52-week high
                    lookback_high = min(252, len(df))
                    high_52w = float(df['high'].tail(lookback_high).max())
                    prox = stock_end / high_52w if high_52w > 0 else 0.0
                    momentum_score = prox * 30.0

                    # 3. Volume surge score
                    avg_vol = float(df['volume'].tail(20).mean())
                    curr_vol = float(df['volume'].iloc[-1])
                    vol_ratio = curr_vol / avg_vol if avg_vol > 0 else 1.0
                    vol_score = min(30.0, vol_ratio * 15.0)

                    total = rs_score + momentum_score + vol_score
                    scored.append((sym, total))
                except Exception:
                    continue

            if not scored:
                return symbols[:top_n]

            scored.sort(key=lambda x: x[1], reverse=True)
            ranked = [s for s, _ in scored[:top_n]]
            logging.info(f"RS Ranking: top 5 = {ranked[:5]} ({len(scored)} scored)")
            return ranked
        except Exception as e:
            logging.debug(f"RS ranking failed: {e}")
            return symbols[:top_n]

    def _get_rolling_ticker_list(self, target_count: int = 30) -> List[str]:
        """
        Get a sequential list of tickers - each analyzed once before any repeats.
        This ensures every stock gets analyzed before going back to the beginning.
        """
        # Get all US symbols
        all_symbols = self.get_all_us_symbols()

        # Initialize queue if empty or we've gone through all symbols
        if not self._analysis_queue or self._current_analysis_index >= len(self._analysis_queue):
            # Get current portfolio and pending to exclude
            portfolio_symbols = set()
            try:
                positions = self.trading_client.get_all_positions()
                portfolio_symbols = {p.symbol for p in positions if float(p.qty) > 0}
            except Exception:
                pass

            pending_symbols = set()
            try:
                orders = list(self.trading_client.get_orders())
                pending_symbols = {o.symbol for o in orders if o.status in [
                    OrderStatus.NEW, OrderStatus.ACCEPTED, OrderStatus.PENDING_NEW,
                    OrderStatus.PARTIALLY_FILLED, OrderStatus.PENDING_CANCEL
                ]}
            except Exception:
                pass

            excluded = portfolio_symbols | pending_symbols

            # Create queue excluding portfolio and pending
            candidate_queue = [s for s in all_symbols if s not in excluded]

            # RS-rank the first 300 candidates so the highest-RS symbols are
            # analyzed first each cycle (trades go to the best opportunities)
            if len(candidate_queue) > 50:
                try:
                    top_candidates = candidate_queue[:300]
                    remainder = candidate_queue[300:]
                    ranked_top = self.rank_by_relative_strength(top_candidates, lookback_days=20, top_n=150)
                    already_ranked = set(ranked_top)
                    remaining_candidates = [s for s in top_candidates if s not in already_ranked]
                    candidate_queue = ranked_top + remaining_candidates + remainder
                    logging.info(f"RS-ranked queue: top 150 prioritized")
                except Exception as e:
                    logging.debug(f"RS ranking in queue failed: {e}")

            self._analysis_queue = candidate_queue
            self._current_analysis_index = 0
            logging.info(f"🔄 Starting new analysis cycle: {len(self._analysis_queue)} symbols in queue")

        # MKT-CACHE-001: skip cached-ineligible symbols without consuming
        # target_count slots. Iterate through the queue, advancing
        # _current_analysis_index past any symbol with an unexpired cache
        # row, until we have collected up to target_count analyzable
        # symbols OR the queue is exhausted. Bounded iterations guard
        # against pathological cache / queue states.
        batch: List[str] = []
        skipped_cached = 0
        max_iterations = max(target_count * 4, 120)
        iterations = 0
        while len(batch) < target_count and iterations < max_iterations:
            if self._current_analysis_index >= len(self._analysis_queue):
                # Walked off the end; restart cycle.
                self._current_analysis_index = 0
                if not self._analysis_queue:
                    break
            sym = self._analysis_queue[self._current_analysis_index]
            self._current_analysis_index += 1
            iterations += 1
            try:
                eligible_set = self.db.get_market_data_eligible_symbols([sym])
                if sym not in eligible_set:
                    skipped_cached += 1
                    continue
            except Exception as _e:
                # Fail-open: if the cache consult errors, treat the
                # symbol as eligible and proceed (no worse than before).
                logging.debug(
                    f"MKT-CACHE-001 queue pre-filter failed for {sym}: {_e}"
                )
            batch.append(sym)
        if skipped_cached:
            logging.info(
                f"MKT-CACHE-001 queue pre-filter skipped {skipped_cached} "
                f"cached-ineligible symbols; returning {len(batch)} analyzable"
            )
        else:
            logging.info(
                f"📊 Analysis queue: {self._current_analysis_index}/{len(self._analysis_queue)} "
                f"complete, returning {len(batch)} symbols"
            )

        return batch

    def save_analysis_to_db(self, symbol: str, analysis: Dict):
        """Save analysis result to SQLite database"""
        self._analyzed_today[symbol] = {
            'analyzed_at': datetime.now(timezone.utc),
            'signal': analysis.get('signal', 'HOLD'),
            'total_score': analysis.get('total_score', 50),
            'rsi': analysis.get('rsi'),
            'price': analysis.get('price'),
        }
        self.db.save_analysis_result(symbol, analysis)

    # ── OBS-001 Phase A: decision-snapshot builder ──────────────────────
    # Observability only. The builder returns a JSON-serializable dict
    # matching the Phase A schema (schema_version=OBS_001_SCHEMA_VERSION).
    # It does NOT mutate any trading state, ranking, attempt order, or
    # selection behavior. All numbers are read-only captures of state
    # already computed by the existing pipeline.
    def _build_decision_snapshot(
        self,
        symbol: str,
        analysis: Dict,
        cycle_id: Optional[str] = None,
        ranking_state: Optional[Dict] = None,
        selection_state: Optional[Dict] = None,
        execution_state: Optional[Dict] = None,
        order_state: Optional[Dict] = None,
        baseline_diagnostics: Optional[Dict] = None,
    ) -> Dict:
        """Build a Phase A decision_snapshot dict matching schema_version=1."""
        from datetime import datetime as _dt, timezone as _tz
        now_iso = _dt.now(_tz.utc).isoformat()

        # P0 BUY->HOLD observability: pop the scratch keys stashed by
        # _apply_outer_liquidity_filter BEFORE any other consumer
        # serializes the analysis dict (e.g. save_analysis_to_db at line
        # ~7160). pop() with defaults ensures the snapshot builder is
        # safe to call on analysis dicts that never went through the
        # liquidity filter path (single-timeframe, HOLD/SELL pre-filter,
        # etc.). The signal_pipeline block below is an OPTIONAL additive
        # block; schema_version stays at 1 because the contract is purely
        # additive and consumers that ignore unknown keys are unaffected.
        p0_eval = analysis.pop("_p0_liquidity_eval", None)
        pre_signal = analysis.pop("_p0_pre_signal", None)
        pre_strength = analysis.pop("_p0_pre_signal_strength", None)

        signal = analysis.get("signal", "HOLD")
        signal_strength = analysis.get("signal_strength", "WEAK")
        strategy_eligible = signal in ("BUY", "SELL")
        # NOBUY-FIX-001 FIX 2 (rev): a symbol below the universe price
        # floor is HOLD before any gate is evaluated, so it must never be
        # reported as strategy-eligible and its reason must name the floor
        # rather than a generic "no actionable signal".
        _price_floor_ineligible = bool(
            analysis.get("universe_price_floor_ineligible")
        )
        if _price_floor_ineligible:
            strategy_eligible = False

        gates: List[Dict] = []
        rsi = analysis.get("rsi")
        sma_fast = analysis.get("sma_fast")
        sma_slow = analysis.get("sma_slow")
        macd_hist_for_gate = analysis.get("macd_histogram")
        if macd_hist_for_gate is None and isinstance(analysis.get("latest"), dict):
            macd_hist_for_gate = analysis["latest"].get("MACD_histogram")
        volume_ratio = analysis.get("volume_ratio")

        def _add_gate(name, passed, observed, threshold, reason):
            gates.append({
                "name": name,
                "category": "strategy_gate",
                "applied": True,
                "passed": passed,
                "observed_value": observed,
                "threshold_value": threshold,
                "reason": reason,
            })

        if rsi is not None and pd.notna(rsi):
            rsi_pass = bool(rsi < self.rsi_buy_threshold)
            _add_gate(
                "rsi_oversold",
                rsi_pass,
                float(rsi),
                float(self.rsi_buy_threshold),
                f"RSI {float(rsi):.1f} {'<' if rsi_pass else '>='} threshold {float(self.rsi_buy_threshold):.1f}",
            )
        if sma_fast is not None and sma_slow is not None:
            sma_pass = bool(sma_fast > sma_slow)
            _add_gate(
                "sma_uptrend",
                sma_pass,
                float(sma_fast) if sma_fast is not None else None,
                float(sma_slow) if sma_slow is not None else None,
                f"SMA fast {'>' if sma_pass else '<='} SMA slow",
            )
        if macd_hist_for_gate is not None and pd.notna(macd_hist_for_gate):
            macd_pass = bool(float(macd_hist_for_gate) > 0)
            _add_gate(
                "macd_positive",
                macd_pass,
                float(macd_hist_for_gate),
                0.0,
                f"MACD histogram {float(macd_hist_for_gate):.3f} {'>' if macd_pass else '<='} 0",
            )
        if self.enable_volume_confirmation and volume_ratio is not None and pd.notna(volume_ratio):
            vol_pass = bool(float(volume_ratio) >= 1.0)
            _add_gate(
                "volume_confirmation",
                vol_pass,
                float(volume_ratio),
                1.0,
                f"Volume ratio {float(volume_ratio):.2f}x {'>=' if vol_pass else '<'} 1.0x avg",
            )

        strategy_reason = None
        if _price_floor_ineligible:
            _floor = analysis.get("universe_min_price")
            strategy_reason = (
                "Strategy ineligible: below universe price floor "
                f"(${float(_floor):.2f})" if isinstance(_floor, (int, float))
                else "Strategy ineligible: below universe price floor"
            )
        elif not strategy_eligible:
            failed = [g["name"] for g in gates if g.get("passed") is False]
            if failed:
                strategy_reason = f"Strategy ineligible: failed gates: {', '.join(failed)}"
            else:
                strategy_reason = "Strategy ineligible (no actionable signal)"

        strategy_eligibility_block = {
            "strategy_eligible": strategy_eligible,
            "strategy_reason": strategy_reason,
            "evaluated_at": now_iso,
            "gates": gates,
            "signal": signal,
            "signal_strength": signal_strength,
        }

        scoring_block = {
            "components": {
                "rsi_score": analysis.get("rsi_score"),
                "sma_score": analysis.get("sma_score"),
                "macd_score": analysis.get("macd_score"),
                "bb_score": analysis.get("bb_score"),
                "catalyst_score": analysis.get("catalyst_score"),
                "regime_score": analysis.get("regime_score"),
            },
            "volatility_tier": analysis.get("volatility_tier"),
            "volatility_multiplier_rsi": analysis.get("volatility_multiplier_rsi"),
            "volatility_multiplier_sma": analysis.get("volatility_multiplier_sma"),
            "insider_boost_applied": bool(analysis.get("insider_boosted")),
            "insider_score": analysis.get("insider_score", 0),
            "blended_signed": analysis.get("blended_signed"),
            "total_score": analysis.get("total_score"),
            "score_invalid_data": analysis.get("score_invalid_data", False),
        }
        # SCORE-002 observability: persist the fail-closed reason when
        # the caller supplied one. This is a stable, machine-readable
        # token (see SCORE_REASON_* class constants) identifying the
        # exact validation that tripped. ``None`` for non-SKIP paths and
        # for older callers that did not pass the kwarg. Downstream
        # dashboards group SKIPPED_INVALID_DATA by this field.
        if analysis.get("score_error_reason") is not None:
            scoring_block["score_error_reason"] = analysis["score_error_reason"]

        if ranking_state is None:
            ranking_state = {}
        ranking_block = {
            "applicable": bool(ranking_state.get("applicable", False)),
            "ranked_candidate": bool(ranking_state.get("ranked_candidate", False)),
            "eligible_candidate_count": ranking_state.get("eligible_candidate_count"),
            "candidate_rank": ranking_state.get("candidate_rank"),
            "tiebreak_basis": "symbol ASC",
            "total_score": ranking_state.get("total_score", analysis.get("total_score")),
            "eligible_count_at_l3": ranking_state.get("eligible_count_at_l3"),
        }

        if selection_state is None:
            selection_state = {}
        selection_block = {
            "attempted": bool(selection_state.get("attempted", False)),
            "selection_attempted_at": selection_state.get("selection_attempted_at"),
            "slots_available_at_attempt": selection_state.get("slots_available_at_attempt"),
        }

        if execution_state is None:
            execution_state = {}
        # OBS-001 Phase A: `execution_state` is the finalized trace
        # from _obs_001_finalize_attempt. It contains `checks`,
        # `first_blocking_check`, `first_blocking_reason`, and the
        # `current_state_at_attempt` snapshot. Tests use this flat
        # contract.
        execution_block = {
            "current_state_at_attempt": execution_state.get(
                "current_state_at_attempt", {}
            ),
            "checks": execution_state.get("checks", []),
            "first_blocking_check": execution_state.get(
                "first_blocking_check"
            ),
            "first_blocking_reason": execution_state.get(
                "first_blocking_reason"
            ),
            "evaluated_in_order": list(OBS_001_EXECUTION_CHECK_ORDER),
        }

        if order_state is None:
            order_state = {}
        submitted = bool(order_state.get("submitted", False))
        order_block = {
            "submitted": submitted,
            "alpaca_order_id": order_state.get("alpaca_order_id"),
            "status_known": order_state.get("status_known"),
            "submitted_at": order_state.get("submitted_at"),
            "no_order_reason": order_state.get("no_order_reason"),
            "fill_confirmed": False,
            "fill_confirmation_method": None,
            "fill_price": None,
            "fill_quantity": None,
            "fill_timestamp": None,
            "slot_consumed": submitted,
            "slot_consumed_semantics_version": OBS_001_SLOT_SEMANTICS_VERSION,
        }

        if order_block["submitted"]:
            if signal == "BUY":
                decision_outcome = "BUY_ORDER_SUBMITTED"
            elif signal == "SELL":
                decision_outcome = "SELL_ORDER_SUBMITTED"
            else:
                decision_outcome = "SKIPPED_INVALID_DATA"
        elif execution_block.get("first_blocking_check") is not None:
            # A pre-submit blocker was observed. Block reason wins over
            # submit_attempted because submit_order was NOT reached.
            if signal == "SELL":
                decision_outcome = "SELL_BLOCKED_DYNAMIC"
            else:
                decision_outcome = "BUY_BLOCKED_DYNAMIC"
        elif order_state.get("submit_attempted"):
            if signal == "BUY":
                decision_outcome = "BUY_ORDER_FAILED"
            elif signal == "SELL":
                decision_outcome = "SELL_ORDER_FAILED"
            else:
                decision_outcome = "SKIPPED_INVALID_DATA"
        elif ranking_block.get("applicable") and not ranking_block.get("ranked_candidate"):
            decision_outcome = "BUY_ELIGIBLE_NOT_SELECTED"
        elif analysis.get("score_invalid_data"):
            decision_outcome = "SKIPPED_INVALID_DATA"
        elif signal == "SELL":
            decision_outcome = "SELL_BLOCKED_NO_POSITION"
        else:
            decision_outcome = "HOLD_INELIGIBLE"

        primary_reason = (
            execution_block.get("first_blocking_reason")
            or order_block.get("no_order_reason")
            or strategy_reason
            or (
                f"Rank #{ranking_block.get('candidate_rank')}/"
                f"{ranking_block.get('eligible_candidate_count')}; "
                f"slots available {selection_block.get('slots_available_at_attempt')}"
                if ranking_block.get("applicable") and not ranking_block.get("ranked_candidate")
                else "frozen Phase A outcome"
            )
        )

        decision_block = {
            "outcome": decision_outcome,
            "primary_reason": primary_reason,
            "decision_evaluated_at": now_iso,
        }

        bd_block = None
        if baseline_diagnostics is not None:
            bd_block = dict(baseline_diagnostics)
            bd_block.setdefault(
                "_label",
                "OBSERVED-ONLY: for future pre-rank analysis. "
                "Phase A does NOT use this as a trading gate.",
            )

        # MTF BUY OBSERVABILITY: persist the daily/hourly signal
        # components and the normalized MTF outcome/reason only when
        # the analysis actually reached the MTF combination step (the
        # multi_timeframe path). Single-timeframe analyses get None;
        # invalid-data early-exits also get None because the scratch
        # fields are cleared at the start of analyze_multi_timeframe and
        # the MTF block only contributes when analysis.get("multi_timeframe")
        # is truthy. This guarantees we never fabricate hourly_signal /
        # MTF outcome for non-MTF paths.
        mtf_block = None
        if analysis.get("multi_timeframe"):
            # Prefer the freshly-stamped values on the analysis_result
            # (decision-time truth). Fall back to scratch fields only if
            # a caller constructed an analysis dict without them — these
            # fallbacks exist for compatibility and always reflect what
            # was actually executed, never current-indicator recomputation.
            mtf_daily = analysis.get(
                "daily_signal",
                getattr(self, "_last_mtf_daily_signal", None),
            )
            mtf_hourly = analysis.get(
                "hourly_signal",
                getattr(self, "_last_mtf_hourly_signal", None),
            )
            mtf_outcome = analysis.get(
                "mtf_outcome",
                getattr(self, "_last_mtf_outcome", None),
            )
            mtf_reason = analysis.get(
                "mtf_reason",
                getattr(self, "_last_mtf_reason", None),
            )
            mtf_avail = analysis.get(
                "mtf_hourly_data_available",
                getattr(self, "_last_mtf_hourly_data_available", False),
            )
            mtf_block = {
                "daily_signal": mtf_daily,
                "hourly_signal": mtf_hourly,
                "hourly_data_available": bool(mtf_avail),
                "mtf_outcome": mtf_outcome,
                "mtf_reason": mtf_reason,
            }

        snapshot = {
            "schema_version": OBS_001_SCHEMA_VERSION,
            "schema_version_notes":
                "OBS-001 Phase A production. Observes current bot "
                "behavior; introduces no new trading gates.",
            "symbol": symbol,
            "analysis_timestamp": now_iso,
            "session_id": getattr(self, "session_id", None),
            "bot_version": getattr(self, "bot_version", "2.1.0"),
            "timeframe_mode": (
                "multi_timeframe" if analysis.get("multi_timeframe") else
                "single_timeframe" if analysis.get("signal") else None
            ),
            "cycle_id": cycle_id,
            "strategy_eligibility": strategy_eligibility_block,
            "scoring": scoring_block,
            "multi_timeframe": mtf_block,
            "ranking": ranking_block,
            "selection": selection_block,
            "execution_checks": execution_block,
            "order": order_block,
            "decision": decision_block,
            "baseline_diagnostics": bd_block,
        }

        # P0 BUY->HOLD observability: emit the optional signal_pipeline
        # block only when the analyzer-stage signal was BUY (i.e. the
        # outer liquidity filter helper was invoked). For non-BUY
        # pre-filter signals (HOLD/SELL coming out of the analyzer) the
        # scratch keys are never set, pre_signal is None, and we omit
        # the block. Schema version stays at 1 — see comment at the top
        # of this method.
        final_signal = analysis.get("signal", "HOLD")
        final_strength = analysis.get("signal_strength", "WEAK")
        if pre_signal is not None or p0_eval is not None:
            downgraded = (pre_signal == "BUY" and final_signal != "BUY")
            downgrade_stage = None
            downgrade_reason = None
            if downgraded and p0_eval:
                downgrade_stage = "liquidity_filter"
                if p0_eval.get("result") == "FAILED":
                    downgrade_reason = p0_eval.get("reason_raw")
            snapshot["signal_pipeline"] = {
                "analyzer_signal": pre_signal,
                "analyzer_signal_strength": pre_strength,
                "final_signal": final_signal,
                "final_signal_strength": final_strength,
                "downgraded": downgraded,
                "downgrade_stage": downgrade_stage,
                "downgrade_reason": downgrade_reason,
                "liquidity_filter_evaluation": p0_eval,
            }
        return snapshot

    def _capture_baseline_observed_state(self) -> Dict:
        """OBS-001 Phase A: capture observable broker/account state at
        the START of run_analysis. Used only for the OBSERVED-ONLY
        `baseline_diagnostics` block in each per-symbol snapshot.

        This is NOT called per-symbol to avoid duplicate broker/API
        reads. The captured state is shared across all symbols in the
        cycle (with the cycle_start timestamp) and is labeled as
        OBSERVED-ONLY inside each snapshot.

        Captured fields (each labeled by its source):
          - confirmed positions: trading_client.get_all_positions()
          - pending orders: trading_client.get_orders()
          - account.cash: trading_client.get_account()
          - sector allocation: get_sector_allocation()
          - portfolio beta: get_portfolio_beta()
        """
        observed = {
            "source_labels": {
                "confirmed_positions": "trading_client.get_all_positions()",
                "pending_orders": "trading_client.get_orders() (open statuses only)",
                "cash": "trading_client.get_account().cash",
                "sector_allocation_pct": "get_sector_allocation()",
                "portfolio_beta": "get_portfolio_beta()",
            },
            "pending_orders": [],
            "sector_allocation_pct": {},
            "portfolio_beta": None,
            "cash": None,
            "trades_executed_pre_cycle": getattr(self, "trades_executed", 0),
        }

        try:
            from alpaca.trading.enums import OrderStatus as _OS
            open_statuses = {
                _OS.NEW, _OS.ACCEPTED, _OS.PENDING_NEW,
                _OS.PARTIALLY_FILLED, _OS.PENDING_CANCEL,
                _OS.PENDING_REPLACE, _OS.PENDING_REVIEW,
            }
            orders = list(self.trading_client.get_orders())
            observed["pending_orders"] = [
                {
                    "symbol": o.symbol,
                    "qty": float(o.qty),
                    "side": str(o.side),
                    "status": str(o.status),
                }
                for o in orders if o.status in open_statuses
            ]
        except Exception:
            pass

        try:
            observed["sector_allocation_pct"] = (
                self.get_sector_allocation() or {}
            )
        except Exception:
            pass

        try:
            observed["portfolio_beta"] = self.get_portfolio_beta()
        except Exception:
            pass

        try:
            account = self.trading_client.get_account()
            observed["cash"] = float(account.cash)
        except Exception:
            pass

        return observed

    def _capture_symbol_observed_state(self, symbol: str) -> Dict:
        """OBS-001 Phase A: capture ONLY the symbol-specific observable
        state at the moment execute_trade is called. This is a small,
        targeted read used to populate
        `baseline_diagnostics.potential_l2_blockers_for_this_symbol`.

        It does NOT call get_all_positions() or any portfolio-wide
        function — those are captured once at cycle start. It only
        reads:
          - pending_orders_for_this_symbol (single symbol filter)
          - cooldown_remaining_minutes for this symbol
          - existing_position_qty for this symbol
        """
        observed = {
            "as_of": datetime.now(timezone.utc).isoformat(),
            "pending_orders_for_this_symbol": 0,
            "cooldown_active": False,
            "cooldown_remaining_minutes": None,
            "existing_position_qty": 0.0,
            "existing_position_value": 0.0,
        }
        try:
            from alpaca.trading.enums import OrderStatus as _OS
            open_statuses = {
                _OS.NEW, _OS.ACCEPTED, _OS.PENDING_NEW,
                _OS.PARTIALLY_FILLED, _OS.PENDING_CANCEL,
                _OS.PENDING_REPLACE, _OS.PENDING_REVIEW,
            }
            orders = list(self.trading_client.get_orders())
            observed["pending_orders_for_this_symbol"] = sum(
                1 for o in orders
                if o.symbol == symbol and o.status in open_statuses
            )
        except Exception:
            observed["pending_orders_for_this_symbol"] = None

        try:
            if self.is_in_cooldown(symbol, cooldown_minutes=240):
                observed["cooldown_active"] = True
                last_trade_time = (
                    self.db.get_trade_cooldown(symbol)
                    if self.db.is_available() else None
                )
                if last_trade_time is not None:
                    elapsed_min = (
                        datetime.utcnow() - last_trade_time.replace(tzinfo=None)
                    ).total_seconds() / 60.0
                    observed["cooldown_remaining_minutes"] = max(
                        0.0, 240.0 - elapsed_min
                    )
        except Exception:
            pass

        try:
            pos = self.trading_client.get_open_position(symbol)
            if pos:
                observed["existing_position_qty"] = float(pos.qty)
                observed["existing_position_value"] = float(pos.market_value)
        except Exception:
            pass

        return observed

    def get_analysis_status(self) -> Dict:
        """Get current analysis status for dashboard"""
        total_in_queue = len(self._analysis_queue)
        progress = self._current_analysis_index
        analyzed_count = len(self._analyzed_today)

        # Get recent analyses
        recent = sorted(self._analyzed_today.items(), key=lambda x: x[1]['analyzed_at'], reverse=True)[:50]

        return {
            'queue_total': total_in_queue,
            'queue_progress': progress,
            'analyzed_today': analyzed_count,
            'recent_analyses': [
                {'symbol': s, **data} for s, data in recent
            ]
        }

    def get_vix_regime(self) -> dict:
        """
        Fetch the current VIX level and classify the volatility regime.
        Results are cached for 15 minutes to avoid hammering yfinance.

        Returns:
            Dict with keys:
              vix_level        (float)
              regime           ('LOW' | 'NORMAL' | 'HIGH' | 'EXTREME')
              should_reduce_sizing (bool)
              size_multiplier  (float, 0.5 - 1.0)
        """
        _default = {
            'vix_level': 20.0,
            'regime': 'NORMAL',
            'should_reduce_sizing': False,
            'size_multiplier': 1.0
        }
        try:
            now = datetime.now(timezone.utc)
            # Return cached value if fresh (15-minute TTL)
            if (hasattr(self, '_vix_cache')
                    and self._vix_cache
                    and (now - self._vix_cache_time).total_seconds() < 900):
                return self._vix_cache

            import yfinance as yf
            hist = yf.Ticker("^VIX").history(period="5d")
            if hist.empty:
                return _default

            vix = float(hist['Close'].iloc[-1])

            if vix < 15:
                regime, reduce, mult = 'LOW', False, 1.0
            elif vix < 25:
                regime, reduce, mult = 'NORMAL', False, 1.0
            elif vix < 35:
                regime, reduce, mult = 'HIGH', True, 0.75
            else:
                regime, reduce, mult = 'EXTREME', True, 0.50

            result = {
                'vix_level': round(vix, 1),
                'regime': regime,
                'should_reduce_sizing': reduce,
                'size_multiplier': mult
            }
            self._vix_cache = result
            self._vix_cache_time = now
            return result
        except Exception as e:
            logging.debug(f"VIX check failed: {e}")
            return _default

    def get_market_data(self, symbol: str) -> Optional[pd.DataFrame]:
        """Get market data for analysis with request deduplication.

        MKT-CACHE-001: consult the persistent market_data_eligibility_cache
        before issuing an Alpaca request. If the symbol has an unexpired
        cache row, return None without making the network call. The
        caller is expected to consult ``_last_market_data_cache_decision``
        to decide which score_error_reason token to emit on the
        SKIPPED_INVALID_DATA persistence path (the SCORE-002 observability
        contract distinguishes ``market_data_cached_*`` from a fresh
        failure).
        """
        # MKT-CACHE-001: consult eligibility cache before fetching.
        try:
            from core.market_data_eligibility import consult_cache_for_symbol
            decision = consult_cache_for_symbol(self.db, symbol)
            self._last_market_data_cache_decision = decision
            if decision.should_skip:
                # Also prime the in-memory _market_data_cache so callers
                # that consult it directly see the same result. Returning
                # None here is consistent with the historical contract.
                self._market_data_cache[symbol] = (
                    datetime.now(timezone.utc), None,
                )
                logging.debug(
                    f"MKT-CACHE-001 cache-hit skip {symbol} "
                    f"reason={decision.reason}"
                )
                return None
        except Exception as _cache_err:
            logging.debug(
                f"MKT-CACHE-001 consult failed for {symbol}: {_cache_err}"
            )
            self._last_market_data_cache_decision = None

        # Check if we have a valid cached result
        now = datetime.now(timezone.utc)

        # Start new cycle if needed
        if self._cycle_start_time is None:
            self._cycle_start_time = now

        # Invalidate cache if more than TTL seconds have passed since cycle start
        cache_age = (now - self._cycle_start_time).total_seconds()
        if cache_age > self._market_data_cache_ttl:
            self._market_data_cache.clear()
            self._cycle_start_time = now

        # Return cached data if available
        if symbol in self._market_data_cache:
            cached_time, cached_df = self._market_data_cache[symbol]
            if cached_df is not None:
                logging.debug(f"�_cache Hit: {symbol}")
                return cached_df.copy()  # Return a copy to prevent mutation

        # Fetch fresh data
        try:
            end_date = datetime.now()
            start_date = end_date - timedelta(days=100)
            _plan_kwargs = _data_plan.bars_kwargs()
            if _plan_kwargs:
                end_date = _data_plan.clamp_end(end_date)

            request = StockBarsRequest(
                symbol_or_symbols=[symbol],
                timeframe=TimeFrame.Day,
                start=start_date,
                end=end_date,
                **_plan_kwargs
            )
            _pf = self._prefetched_lookup(getattr(self, "_prefetched_daily", None), symbol)
            if _pf is not None:
                barset = types.SimpleNamespace(data={symbol: _pf})
            elif _data_plan.is_basic():
                barset = _data_plan.call_limited_with_retry(
                    lambda: self.data_client.get_stock_bars(request),
                    is_rate_limited=lambda exc: getattr(exc, "status_code", None) == 429)
            else:
                _data_plan.acquire()
                _data_plan.note_call()
                barset = self.data_client.get_stock_bars(request)

            if not barset or symbol not in barset.data:
                self._market_data_cache[symbol] = (now, None)
                self._last_market_data_outcome = {
                    "kind": "not_in_feed",
                    "bars_returned": 0,
                    "barset_key_present": False,
                    "first_bar_timestamp": None,
                    "latest_bar_timestamp": None,
                }
                return None

            bars = barset.data[symbol]
            if not bars:
                self._market_data_cache[symbol] = (now, None)
                self._last_market_data_outcome = {
                    "kind": "not_in_feed",
                    "bars_returned": 0,
                    "barset_key_present": True,
                    "first_bar_timestamp": None,
                    "latest_bar_timestamp": None,
                }
                return None

            df = pd.DataFrame([{
                'timestamp': bar.timestamp,
                'open': bar.open,
                'high': bar.high,
                'low': bar.low,
                'close': bar.close,
                'volume': bar.volume
            } for bar in bars])

            # MKT-CACHE-001: capture the outcome so the main loop can
            # classify it and write/update the cache row. We deliberately
            # record this on EVERY successful fresh call (including
            # sufficient bars) so the loop can delete the cache row.
            self._last_market_data_outcome = {
                "kind": "ok",
                "bars_returned": len(bars),
                "barset_key_present": True,
                "first_bar_timestamp": (
                    bars[0].timestamp.isoformat() if bars else None
                ),
                "latest_bar_timestamp": (
                    bars[-1].timestamp.isoformat() if bars else None
                ),
            }

            # Cache the result
            self._market_data_cache[symbol] = (now, df)

            return df

        except Exception as e:
            logging.debug(f"Data fetch failed for {symbol}: {e}")
            self._market_data_cache[symbol] = (now, None)
            self._last_market_data_outcome = {
                "kind": "api_exception",
                "bars_returned": None,
                "barset_key_present": None,
                "first_bar_timestamp": None,
                "latest_bar_timestamp": None,
                "error": str(e)[:200],
            }
            return None

    # ── P0 BUY->HOLD observability helper ──────────────────────────────────
    # Extracted from the inline conditional in run_analysis so tests can
    # exercise the BUY -> liquidity-HOLD path deterministically without
    # invoking run_analysis. Trading behavior is unchanged: the existing
    # mutation (signal HOLD / signal_strength WEAK / liquidity_warning) is
    # applied identically to the pre-extraction code path. The helper also
    # stashes a `_p0_liquidity_eval` dict + pre-mutation signal values on
    # the analysis dict (with `_p0_` prefix) so _build_decision_snapshot
    # can consume them and pop them back off before persistence.
    def _apply_outer_liquidity_filter(self, symbol: str, analysis: Dict) -> None:
        """Apply the post-MTF outer liquidity filter and record its
        measurement + threshold + result on the analysis dict for the
        decision snapshot builder.

        Behavior contract (UNCHANGED from pre-extraction):
          - Only acts when the analyzer-stage signal was BUY.
          - When enable_liquidity_filter is False: emits a NOT_APPLICABLE
            eval block and returns without mutation.
          - When check_liquidity returns (False, ...): mutates the
            analysis dict in place to signal=HOLD, signal_strength=WEAK,
            and sets liquidity_warning to the fail reason. Emits a
            FAILED eval block.
          - When check_liquidity returns (True, ...) with a normal reason:
            no mutation. Emits a PASSED eval block.
          - When check_liquidity returns (True, ...) with a fail-open
            reason ("Insufficient data" or "Check failed"): no mutation.
            Emits a COULD_NOT_BE_EVALUATED eval block (fail-open preserved).
        """
        # Pre-mutation capture (LOCAL only; never written into analysis
        # before the helper returns). These reflect the analyzer-stage
        # signal that just survived save_analysis_to_db.
        pre_signal = analysis.get("signal")
        pre_signal_strength = analysis.get("signal_strength")

        if not self.enable_liquidity_filter:
            # Disabled: persist a NOT_APPLICABLE eval so downstream
            # consumers can distinguish "filter not enabled" from "filter
            # passed" without consulting bot config. No mutation.
            p0_eval: Dict = {
                "enabled": False,
                "applicable": False,
                "evaluated": False,
                "result": "NOT_APPLICABLE",
                "avg_volume": None,
                "min_daily_volume": float(self.min_daily_volume),
                "high_low_pct": None,
                "effective_max_high_low_pct": float(self.max_spread_pct * 3),
                "reason_raw": "liquidity filter disabled",
                "signal_before": pre_signal,
                "signal_after": analysis.get("signal"),
            }
            analysis["_p0_liquidity_eval"] = p0_eval
            analysis["_p0_pre_signal"] = pre_signal
            analysis["_p0_pre_signal_strength"] = pre_signal_strength
            return

        passes_liquidity, avg_vol, spread, reason = self.check_liquidity(
            symbol, self.min_daily_volume,
        )

        # Determine the result token. Fail-open reasons still record the
        # measurements and threshold (they were observed; the bot chose
        # not to fail) but they do NOT mutate analysis.
        result_token: str
        if not passes_liquidity:
            result_token = "FAILED"
        elif isinstance(reason, str) and (
            reason.startswith("Insufficient data")
            or reason.startswith("Check failed")
        ):
            result_token = "COULD_NOT_BE_EVALUATED"
        else:
            result_token = "PASSED"

        # Apply the existing mutation ONLY when the filter failed.
        if not passes_liquidity:
            analysis["signal"] = "HOLD"
            analysis["signal_strength"] = "WEAK"
            analysis["liquidity_warning"] = reason
            logging.debug(
                f"⏭️ {symbol}: Failed liquidity filter - {reason}"
            )

        p0_eval = {
            "enabled": True,
            "applicable": True,
            "evaluated": True,
            "result": result_token,
            "avg_volume": float(avg_vol) if avg_vol is not None else None,
            "min_daily_volume": float(self.min_daily_volume),
            "high_low_pct": float(spread) if spread is not None else None,
            "effective_max_high_low_pct": float(self.max_spread_pct * 3),
            "reason_raw": reason,
            "signal_before": pre_signal,
            "signal_after": analysis.get("signal"),
        }
        analysis["_p0_liquidity_eval"] = p0_eval
        analysis["_p0_pre_signal"] = pre_signal
        analysis["_p0_pre_signal_strength"] = pre_signal_strength
        return

    # NOBUY-FIX-001: a daily high/low range is NOT a spread. Only a truly
    # broken/extreme intraday range (>= this percent of price) is treated as
    # a data-quality problem when no real quote is available.
    MAX_INTRADAY_RANGE_PCT = 20.0

    def _get_bid_ask_spread_pct(self, symbol: str, price: float) -> Optional[float]:
        """
        Return the real bid/ask spread as a percent of price, or None.

        Reuses the quote-client pattern from
        src/analysis/smart_orders/smart_orders.py: StockLatestQuoteRequest
        via the historical data client this bot already holds. Never raises;
        any missing client / SDK problem / empty or stale quote returns None
        so callers can fall back to a non-rejecting path.
        """
        client = getattr(self, "data_client", None)
        if client is None or price is None or price <= 0:
            return None
        try:
            from alpaca.data.requests import StockLatestQuoteRequest
        except Exception:
            try:
                from alpaca.data import StockLatestQuoteRequest  # older SDK
            except Exception:
                return None
        try:
            request = StockLatestQuoteRequest(
                symbol_or_symbols=[symbol], **_data_plan.quote_kwargs())
            if _data_plan.is_basic():
                response = _data_plan.call_limited_with_retry(
                    lambda: client.get_stock_latest_quote(request),
                    is_rate_limited=lambda exc: getattr(exc, "status_code", None) == 429)
            else:
                _data_plan.acquire()
                _data_plan.note_call()
                response = client.get_stock_latest_quote(request)
        except Exception as e:
            logging.debug(f"Latest quote unavailable for {symbol}: {e}")
            return None

        quote = None
        try:
            data = getattr(response, "data", None)
            if data:
                quote = data.get(symbol) if hasattr(data, "get") else data[symbol]
        except Exception:
            quote = None
        if quote is None:
            return None

        try:
            bid = float(quote.bid_price or 0)
            ask = float(quote.ask_price or 0)
        except Exception:
            return None
        # Require a sane, two-sided, non-crossed quote.
        if bid <= 0 or ask <= bid:
            return None
        return ((ask - bid) / price) * 100

    def check_liquidity(self, symbol: str, min_volume: int = 1000000, max_spread_pct: float = 0.3) -> tuple:
        """
        Check if stock meets liquidity criteria.

        NOBUY-FIX-001: the spread check no longer uses the daily high/low
        range as a proxy (a 4.3% high-low day is completely normal for a
        23M-volume large cap and used to reject it as "Spread too wide").

        - During market hours with a real two-sided quote, the actual
          bid/ask spread must be <= max_spread_pct.
        - Without a usable quote (missing/zero/stale/off-hours) the spread
          check is skipped, except for a truly broken daily range
          (> MAX_INTRADAY_RANGE_PCT, labeled "Intraday range", not "Spread").

        Args:
            symbol: Stock symbol
            min_volume: Minimum average daily volume (default: 1M)
            max_spread_pct: Maximum bid-ask spread percentage (default: 0.3%)

        Returns:
            (passes: bool, avg_volume: float, spread_pct: float, reason: str)
            spread_pct is the observed bid/ask spread when a quote was used,
            otherwise the daily high-low percent (observability only).
        """
        try:
            # Get recent data for volume calculation
            df = self.get_market_data(symbol)
            if df is None or len(df) < 20:
                return (True, 0, 0, "Insufficient data - skipping liquidity check")

            # Calculate average daily volume (last 20 days)
            avg_volume = df['volume'].tail(20).mean()

            latest = df.iloc[-1]
            price = latest['close']

            if price <= 0:
                return (True, 0, 0, "Invalid price - skipping liquidity check")

            # Intraday high-low range, used only as a data-quality guard and
            # for observability; it is NOT a spread.
            high_low_range_pct = ((latest['high'] - latest['low']) / price) * 100

            # Check volume requirement (unchanged)
            if avg_volume < min_volume:
                return (False, avg_volume, high_low_range_pct, f"Volume {avg_volume/1e6:.1f}M < {min_volume/1e6:.0f}M minimum")

            # Market hours gate for the real-quote path.
            market_open = True
            try:
                market_open = market_calendar.is_market_open()
            except Exception:
                market_open = False

            if market_open:
                bid_ask_pct = self._get_bid_ask_spread_pct(symbol, float(price))
                if bid_ask_pct is not None:
                    if bid_ask_pct > max_spread_pct:
                        return (False, avg_volume, bid_ask_pct, f"Spread {bid_ask_pct:.2f}% too wide")
                    return (True, avg_volume, bid_ask_pct, "Passes liquidity check")

            # No usable quote: do not reject liquid stocks for normal daily
            # high-low movement. Only guard truly extreme/broken ranges.
            if high_low_range_pct > self.MAX_INTRADAY_RANGE_PCT:
                return (
                    False, avg_volume, high_low_range_pct,
                    f"Intraday range {high_low_range_pct:.1f}% > "
                    f"{self.MAX_INTRADAY_RANGE_PCT:.0f}% (possible bad data)"
                )

            return (True, avg_volume, high_low_range_pct, "Passes liquidity check")

        except Exception as e:
            logging.debug(f"Liquidity check failed for {symbol}: {e}")
            return (True, 0, 0, "Check failed - allowing")  # Don't filter if check fails

    def get_volatility_tier(self, symbol: str) -> str:
        """
        Classify stock into volatility tier based on ATR%.

        Returns:
            'low' - Low volatility (< 2% ATR) - good for mean-reversion
            'mid' - Medium volatility (2-5% ATR) - standard strategy
            'high' - High volatility (> 5% ATR) - momentum strategy
        """
        try:
            df = self.get_market_data(symbol)
            if df is None or len(df) < 20:
                return 'mid'  # Default to mid if no data

            df = self.calculate_indicators(df)
            atr_pct = df['ATR_pct'].iloc[-1] if len(df) > 0 else 0

            if pd.isna(atr_pct) or atr_pct <= 0:
                return 'mid'

            if atr_pct < 2.0:
                return 'low'
            elif atr_pct > 5.0:
                return 'high'
            else:
                return 'mid'

        except Exception as e:
            logging.debug(f"Volatility tier check failed for {symbol}: {e}")
            return 'mid'

    # Major sector ETFs for rotation tracking
    SECTOR_ETFS = {
        'XLK': 'Technology',
        'XLF': 'Financials',
        'XLE': 'Energy',
        'XLV': 'Healthcare',
        'XLP': 'Consumer Staples',
        'XLY': 'Consumer Discretionary',
        'XLB': 'Materials',
        'XLI': 'Industrials',
        'XLRE': 'Real Estate',
        'XLU': 'Utilities',
        'XLC': 'Communication',
    }

    def get_sector_rotation_scores(self, lookback_days: int = 20) -> dict:
        """
        Calculate relative strength scores for major sector ETFs.

        Returns:
            dict of {symbol: score} where positive = outperforming, negative = underperforming
        """
        scores = {}
        try:
            # Get SPY as benchmark
            spy = self.get_market_data('SPY')
            if spy is None or len(spy) < lookback_days:
                return {k: 0 for k in self.SECTOR_ETFS}

            spy_current = spy['close'].iloc[-1]
            spy_past = spy['close'].iloc[-lookback_days]
            spy_return = ((spy_current - spy_past) / spy_past) * 100 if spy_past > 0 else 0

            # Calculate each sector's return vs SPY
            for symbol in self.SECTOR_ETFS.keys():
                try:
                    df = self.get_market_data(symbol)
                    if df is None or len(df) < lookback_days:
                        scores[symbol] = 0
                        continue

                    current = df['close'].iloc[-1]
                    past = df['close'].iloc[-lookback_days]
                    sector_return = ((current - past) / past) * 100 if past > 0 else 0

                    # Score = sector return - SPY return (positive = outperforming)
                    scores[symbol] = sector_return - spy_return

                except Exception:
                    scores[symbol] = 0

            return scores

        except Exception as e:
            logging.debug(f"Sector rotation calculation failed: {e}")
            return {k: 0 for k in self.SECTOR_ETFS}

    def scan_catalysts(self, symbol: str) -> dict:
        """
        Scan for trading catalysts in a stock.

        Returns dict with:
        - has_volume_surge: bool (>2x avg volume)
        - is_52_week_high: bool
        - has_gap_up: bool (gap > 1% up from previous close)
        - catalyst_score: int (0-25, boosts signal if positive)
        """
        try:
            df = self.get_market_data(symbol)
            if df is None or len(df) < 30:
                return {'has_volume_surge': False, 'is_52_week_high': False,
                        'has_gap_up': False, 'catalyst_score': 0, 'catalysts': []}

            latest = df.iloc[-1]
            prev = df.iloc[-2] if len(df) >= 2 else None

            catalysts = []
            catalyst_score = 0

            # 1. Volume surge (>2x 20-day average)
            avg_volume = df['volume'].tail(20).mean()
            if latest['volume'] > avg_volume * 2:
                catalysts.append('volume_surge')
                catalyst_score += 8

            # 2. 52-week high (within 1% of 52-week high)
            high_52w = df['high'].tail(252).max() if len(df) >= 252 else df['high'].max()
            if latest['close'] >= high_52w * 0.99:
                catalysts.append('52_week_high')
                catalyst_score += 10

            # 3. Gap up (>1% gap from previous close)
            if prev is not None:
                gap_pct = ((latest['open'] - prev['close']) / prev['close']) * 100
                if gap_pct > 1:
                    catalysts.append('gap_up')
                    catalyst_score += 7

            # Cap catalyst score at 25
            catalyst_score = min(25, catalyst_score)

            return {
                'has_volume_surge': 'volume_surge' in catalysts,
                'is_52_week_high': '52_week_high' in catalysts,
                'has_gap_up': 'gap_up' in catalysts,
                'catalyst_score': catalyst_score,
                'catalysts': catalysts,
                'volume_ratio': latest['volume'] / avg_volume if avg_volume > 0 else 1,
                'distance_from_52w_high': ((high_52w - latest['close']) / high_52w * 100) if high_52w > 0 else 0
            }

        except Exception as e:
            logging.debug(f"Catalyst scan failed for {symbol}: {e}")
            return {'has_volume_surge': False, 'is_52_week_high': False,
                    'has_gap_up': False, 'catalyst_score': 0, 'catalysts': []}

    def get_hourly_market_data(self, symbol: str, lookback_hours: int = 168) -> Optional[pd.DataFrame]:
        """Fetch hourly market data for multi-timeframe analysis"""
        try:
            end_date = datetime.now()
            start_date = end_date - timedelta(hours=lookback_hours)
            _plan_kwargs = _data_plan.bars_kwargs()
            if _plan_kwargs:
                end_date = _data_plan.clamp_end(end_date)

            # Get 1-hour timeframe bars
            request = StockBarsRequest(
                symbol_or_symbols=[symbol],
                timeframe=TimeFrame.Hour,
                start=start_date,
                end=end_date,
                **_plan_kwargs
            )
            _pf = (self._prefetched_lookup(
                getattr(self, "_prefetched_hourly", None), symbol)
                if lookback_hours == 120 else None)
            if _pf is not None:
                barset = types.SimpleNamespace(data={symbol: _pf})
            elif _data_plan.is_basic():
                barset = _data_plan.call_limited_with_retry(
                    lambda: self.data_client.get_stock_bars(request),
                    is_rate_limited=lambda exc: getattr(exc, "status_code", None) == 429)
            else:
                _data_plan.acquire()
                _data_plan.note_call()
                barset = self.data_client.get_stock_bars(request)

            if not barset or symbol not in barset.data:
                return None

            bars = barset.data[symbol]
            if not bars or len(bars) < 24:  # Need at least 24 hours of data
                return None

            df = pd.DataFrame([{
                'timestamp': bar.timestamp,
                'open': bar.open,
                'high': bar.high,
                'low': bar.low,
                'close': bar.close,
                'volume': bar.volume
            } for bar in bars])

            return df

        except Exception as e:
            logging.debug(f"Hourly data fetch failed for {symbol}: {e}")
            return None

    @staticmethod
    def _safe_float(value: Any, default: Optional[float] = None) -> Optional[float]:
        """float(value) or default when missing/NaN/inf/unparseable."""
        try:
            out = float(value)
        except (TypeError, ValueError):
            return default
        if math.isnan(out) or math.isinf(out):
            return default
        return out

    @classmethod
    def _bollinger_position_pct(
        cls, close: Any, bb_upper: Any, bb_lower: Any,
    ) -> Optional[float]:
        """
        Position of close inside the Bollinger bands as 0-100%.

        NOBUY-FIX-001: returns None when the bands are missing or degenerate
        (so callers can render a real fallback instead of a hardcoded 50).
        """
        c = cls._safe_float(close)
        upper = cls._safe_float(bb_upper)
        lower = cls._safe_float(bb_lower)
        if c is None or upper is None or lower is None:
            return None
        if upper <= lower or upper <= 0:
            return None
        return ((c - lower) / (upper - lower)) * 100.0

    def _volatility_tier_from_atr_pct(self, atr_pct: Any) -> str:
        """Same thresholds as get_volatility_tier(), from an ATR% value."""
        val = self._safe_float(atr_pct)
        if val is None or val <= 0:
            return 'mid'
        if val < 2.0:
            return 'low'
        if val > 5.0:
            return 'high'
        return 'mid'

    def analyze_multi_timeframe(self, symbol: str, use_ai: bool = False) -> Optional[Dict]:
        """Analyze symbol using multiple timeframes (daily + hourly)"""
        # SCORE-002 observability: clear the scratch reason field at the
        # start of each call so a stale value from a prior analysis
        # cannot leak into the SKIPPED_INVALID_DATA persistence path.
        self._last_score_error_reason = None
        # MTF BUY OBSERVABILITY: scratch fields for the MTF outcome/reason.
        # Cleared at every call entry so a stale value cannot leak between
        # symbols or cycles. Always populated when the analyzer reaches the
        # MTF combination step. The build_decision_snapshot() helper
        # consumes ``self._last_mtf_outcome`` / ``self._last_mtf_reason``
        # / ``self._last_mtf_daily_signal`` /
        # ``self._last_mtf_hourly_signal`` /
        # ``self._last_mtf_hourly_data_available`` when
        # ``multi_timeframe`` is True on the analysis result.
        self._last_mtf_outcome = None
        self._last_mtf_reason = None
        self._last_mtf_daily_signal = None
        self._last_mtf_hourly_signal = None
        self._last_mtf_hourly_data_available = False
        try:
            # Get daily data
            df_daily = self.get_market_data(symbol)
            if df_daily is None or len(df_daily) < self.sma_slow:
                return None

            df_daily = self.calculate_indicators(df_daily)

            # Get hourly data
            df_hourly = self.get_hourly_market_data(symbol)
            hourly_indicators = None
            if df_hourly is not None and len(df_hourly) >= self.sma_slow:
                df_hourly = self.calculate_indicators(df_hourly)
                hourly_indicators = df_hourly.iloc[-1]

            latest = df_daily.iloc[-1]

            if pd.isna(latest[f'SMA_{self.sma_fast}']) or pd.isna(latest['RSI']):
                return None

            sma_fast_daily = latest[f'SMA_{self.sma_fast}']
            sma_slow_daily = latest[f'SMA_{self.sma_slow}']
            rsi_daily = latest['RSI']
            price = latest['close']

            # Analyze daily timeframe
            daily_signal = None
            if sma_fast_daily > sma_slow_daily and rsi_daily < self.rsi_buy_threshold:
                daily_signal = "BUY"
            elif sma_fast_daily < sma_slow_daily and rsi_daily > self.rsi_sell_threshold:
                daily_signal = "SELL"

            # Analyze hourly timeframe (if available)
            hourly_signal = None
            if hourly_indicators is not None:
                sma_fast_hourly = hourly_indicators[f'SMA_{self.sma_fast}']
                sma_slow_hourly = hourly_indicators[f'SMA_{self.sma_slow}']
                rsi_hourly = hourly_indicators['RSI']

                if not pd.isna(sma_fast_hourly) and not pd.isna(rsi_hourly):
                    if sma_fast_hourly > sma_slow_hourly and rsi_hourly < self.rsi_buy_threshold:
                        hourly_signal = "BUY"
                    elif sma_fast_hourly < sma_slow_hourly and rsi_hourly > self.rsi_sell_threshold:
                        hourly_signal = "SELL"


            # NOBUY-FIX-001 FIX 2 (rev): universe price floor, enforced
            # here because the daily bar is ALREADY loaded (zero extra API
            # calls). The scan universe no longer price-checks symbols, so
            # a sub-$min_price name gets this clean HOLD instead of a BUY.
            if not self._passes_price_floor_value(price):
                return self._price_floor_ineligible_result(
                    symbol, price, latest,
                    multi_timeframe=True,
                    daily_signal=daily_signal,
                    hourly_signal=hourly_signal,
                )

            # Multi-timeframe signal generation
            # Require BOTH daily AND hourly to agree (weighted: daily 70%, hourly 30%)
            signal = None
            signal_strength = "WEAK"

            # MTF BUY OBSERVABILITY: classify the (daily, hourly, hourly_avail)
            # triple into a stable mtf_outcome / mtf_reason pair via the pure
            # helper. The scratch fields on self are the bridge to the snapshot
            # builder; the same values are also stamped on the analysis_result
            # dict below so callers can read them without crossing scratch state.
            from core.mtf_outcome import compute_mtf_outcome
            mtf_classification = compute_mtf_outcome(
                daily_signal=daily_signal,
                hourly_signal=hourly_signal,
                hourly_data_available=(hourly_indicators is not None),
            )
            self._last_mtf_outcome = mtf_classification["mtf_outcome"]
            self._last_mtf_reason = mtf_classification["mtf_reason"]
            self._last_mtf_daily_signal = mtf_classification["daily_signal_normalized"]
            self._last_mtf_hourly_signal = mtf_classification["hourly_signal_normalized"]
            self._last_mtf_hourly_data_available = mtf_classification["hourly_data_available"]

            if daily_signal and hourly_signal:
                # Both timeframes must agree
                if daily_signal == hourly_signal:
                    signal = daily_signal
                    # Strength based on how strong the signals are
                    if daily_signal == "BUY":
                        rsi_score = (30 - rsi_daily) / 30  # Lower RSI = stronger
                        signal_strength = "STRONG" if rsi_daily < 25 else "MEDIUM"
                    else:
                        rsi_score = (rsi_daily - 70) / 30  # Higher RSI = stronger
                        signal_strength = "STRONG" if rsi_daily > 75 else "MEDIUM"
                else:
                    # Conflicting signals - no trade
                    signal = "HOLD"
                    signal_strength = "CONFLICTED"
            elif daily_signal and not hourly_indicators:
                # No hourly data - use daily only but mark as weaker
                signal = daily_signal
                signal_strength = "DAILY_ONLY"
            else:
                signal = "HOLD"

            # Track multi-timeframe conflict & volume downgrade (before downstream filters)
            mtf_conflict_blocked = (
                daily_signal is not None
                and hourly_signal is not None
                and daily_signal != hourly_signal
            )
            volume_confirmed = True
            volume_ratio = 1.0
            volume_downgrade = False
            if self.enable_volume_confirmation and signal in ["BUY", "SELL"]:
                vol_confirmed, volume_ratio, _ = self.check_volume_confirmation(df_daily)
                if not vol_confirmed:
                    if signal_strength in ["STRONG", "MEDIUM"]:
                        signal_strength = "WEAK_VOLUME"
                        volume_downgrade = True
                    volume_confirmed = False

            # AI enhancement (if enabled globally, configured, and enabled at ticker level)
            ai_insight = None
            ai_research = None  # Define unconditionally so it's in scope for the filter_results block below
            if use_ai and self.ai.is_configured and self.use_ai_for_ticker_analysis and signal in ["BUY", "SELL"]:
                try:
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    ai_research = loop.run_until_complete(self.ai.research_symbol(symbol, lookback_days=2))
                    loop.close()

                    if ai_research and ai_research.get('ai_recommendation'):
                        ai_rec = ai_research['ai_recommendation']
                        ai_signal = ai_rec.recommendation.upper()

                        if ai_signal == signal and ai_rec.confidence > 0.7:
                            signal_strength = "AI_ENHANCED"
                            ai_insight = f"AI confirms {signal} with {ai_rec.confidence:.1%} confidence"
                        elif ai_signal != signal:
                            signal_strength = "CONFLICTED"
                            ai_insight = f"AI suggests {ai_signal} vs technical {signal}"

                except Exception as e:
                    if self._detect_rate_limit_error(str(e)) or self._detect_ai_failure_error(str(e)):
                        self._handle_rate_limit_error(e)
                    logging.debug(f"AI analysis failed for {symbol}: {e}")

            # ── Build filter_results (all downstream filter results) ─────────────────
            ai_rec_data = ai_research.get('ai_recommendation') if ai_research else None
            ai_signal_raw = ai_rec_data.recommendation.upper() if ai_rec_data else None
            ai_conflict_blocked_flag = (
                ai_signal_raw is not None
                and ai_signal_raw != signal
                and signal in ['BUY', 'SELL']
            )
            ai_enhanced_flag = (
                ai_signal_raw is not None
                and ai_signal_raw == signal
                and (ai_rec_data.confidence or 0) > 0.7
            )

            filter_results = {
                'multi_timeframe_conflict': {
                    'passed': not mtf_conflict_blocked,
                    'blocked': mtf_conflict_blocked,
                    'reason': f"Daily {daily_signal} vs hourly {hourly_signal} conflict" if mtf_conflict_blocked else None,
                    'daily_signal': str(daily_signal) if daily_signal else None,
                    'hourly_signal': str(hourly_signal) if hourly_signal else None,
                },
                'volume_downgrade': {
                    'passed': not volume_downgrade,
                    'blocked': volume_downgrade,
                    'reason': f"Volume {float(volume_ratio):.2f}x avg" if volume_downgrade else None,
                    'volume_ratio': float(volume_ratio) if pd.notna(volume_ratio) else None,
                },
                'ai_conflict': {
                    'passed': not ai_conflict_blocked_flag,
                    'blocked': ai_conflict_blocked_flag,
                    'reason': f"AI recommends {ai_signal_raw} vs {signal}" if ai_conflict_blocked_flag else None,
                    'ai_signal': ai_signal_raw,
                    'ai_confidence': float(ai_rec_data.confidence) if ai_rec_data else None,
                    'enhanced': ai_enhanced_flag,
                },
            }

            # ── Apply filter blocks (only if signal is BUY and filter is enabled) ────────
            if signal == "BUY":
                blocked_by_filter = None
                if self.enable_mtf_conflict_filter and mtf_conflict_blocked:
                    signal = "HOLD"
                    signal_strength = "WEAK"
                    blocked_by_filter = "multi_timeframe_conflict"
                    logging.info(f"⏸ {symbol}: MTF conflict block (daily={daily_signal} vs hourly={hourly_signal})")
                elif self.enable_vol_downgrade_filter and volume_downgrade:
                    signal = "HOLD"
                    signal_strength = "WEAK"
                    blocked_by_filter = "volume_downgrade"
                    logging.info(f"⏸ {symbol}: Volume downgrade block ({float(volume_ratio):.2f}x avg)")
                elif self.enable_ai_conflict_filter and ai_conflict_blocked_flag:
                    signal = "HOLD"
                    signal_strength = "WEAK"
                    blocked_by_filter = "ai_conflict"
                    ai_rec_data = ai_research.get('ai_recommendation') if ai_research else None
                    ai_sig = ai_rec_data.recommendation.upper() if ai_rec_data else None
                    logging.info(f"⏸ {symbol}: AI conflict block (AI={ai_sig} vs tech={signal})")

            filter_results, blocked_by, blocked_count = self._finalize_filter_results(filter_results)

            # ── Compute total_score from available indicators (needed for buy_criteria) ──
            # SCORE-001: use the same bounded component helper as analyze_symbol()
            # so the MTF buy_criteria score uses ATR-normalized MACD and a
            # real (price-derived) BB position instead of the prior raw
            # ``macd_hist * 50`` and ``BB_width``-as-position bugs.
            #
            # SCORE-001 fail-closed (amend #1): if the helper returns None
            # because the daily bar has non-finite indicator data, the
            # function aborts with None so the caller treats the symbol as
            # non-actionable. The persisted total_score / rsi_score_daily
            # / buy_criteria fields are NOT updated.
            latest_daily = df_daily.iloc[-1]
            # SCORE-002 observability: capture the fail-closed reason on
            # ``self._last_score_error_reason`` so the SKIPPED_INVALID_DATA
            # persistence path can record exactly which validation tripped
            # in the MTF path. Same scratch-field pattern as
            # ``analyze_symbol``; cleared at the start of each call.
            mtf_components, mtf_score_reason = self._score_components_with_reason(
                latest_daily,
            )
            if mtf_components is None:
                logging.debug(
                    f"⏸ {symbol}: SCORE-001 fail-closed; MTF daily bar has "
                    f"non-finite indicator data ({mtf_score_reason}), skipping analysis"
                )
                self._last_score_error_reason = mtf_score_reason
                return None
            _rsi_score_daily = mtf_components['rsi_score']
            _sma_score_daily = mtf_components['sma_score']
            _macd_score_daily = mtf_components['macd_score']
            _bb_score_daily = mtf_components['bb_score']
            rsi_score_daily, rsi_clamp_reason = self._clamp_total_score_with_reason(
                50.0 + _rsi_score_daily,
            )
            if rsi_score_daily is None:
                logging.debug(
                    f"⏸ {symbol}: SCORE-001 fail-closed; MTF rsi_score_daily "
                    f"clamp received non-finite input, skipping analysis"
                )
                self._last_score_error_reason = rsi_clamp_reason
                return None
            macd_hist = latest_daily.get('MACD_histogram', None)
            # NOBUY-FIX-001 FIX 3: real indicator display values. Before this
            # the HOLD/WEAK log line had no data to read and printed
            # "MACD:+0.00 | BB:50% | VWAP:+0.0% | Vol:mid(0.0%)" for ~98% of
            # symbols. Values are computed once here from the daily bar.
            _disp_macd = self._safe_float(latest_daily.get('MACD', None))
            _disp_bb_pos = self._bollinger_position_pct(
                price,
                latest_daily.get('BB_upper', None),
                latest_daily.get('BB_lower', None),
            )
            _disp_vwap_distance = self._safe_float(
                latest_daily.get('vwap_distance', None),
            )
            _disp_atr_pct = self._safe_float(latest_daily.get('ATR_pct', None))
            _disp_volatility_tier = self._volatility_tier_from_atr_pct(
                _disp_atr_pct,
            )
            # Total score: 0..100 bounded, centered at 50.
            total_score, total_clamp_reason = self._clamp_total_score_with_reason(
                50.0 + _rsi_score_daily + _sma_score_daily + _macd_score_daily + _bb_score_daily
            )
            if total_score is None:
                logging.debug(
                    f"⏸ {symbol}: SCORE-001 fail-closed; MTF total_score "
                    f"clamp received non-finite input, skipping analysis"
                )
                self._last_score_error_reason = total_clamp_reason
                return None

            # Build buy_criteria for storage.
            #
            # SCORE-002: the first entry is a *rank disclosure*, not a gate.
            # total_score is no longer consulted by the BUY-eligibility
            # decision; it ranks otherwise eligible candidates. Consumers
            # must treat `passed is None` as "not a gate" and must NOT add
            # it to `failed_criteria`. `kind='rank'` is added (additive)
            # so renderers can colour it neutrally.
            buy_criteria = [
                {
                    'name': 'Score',
                    'passed': None,
                    'kind': 'rank',
                    'detail': f'{total_score:.0f}/100',
                },
                {
                    'name': 'RSI not overbought',
                    'passed': bool(rsi_daily < 70),
                    'detail': f'{rsi_daily:.1f}',
                },
                {
                    'name': 'SMA uptrend',
                    'passed': bool(sma_fast_daily > sma_slow_daily),
                    'detail': 'uptrend' if sma_fast_daily > sma_slow_daily else 'downtrend',
                },
                {
                    'name': 'MACD positive',
                    'passed': bool(macd_hist is not None and pd.notna(macd_hist) and macd_hist > 0),
                    'detail': f'{float(macd_hist):.3f}' if macd_hist is not None and pd.notna(macd_hist) else 'N/A',
                },
            ]
            if volume_ratio is not None:
                buy_criteria.append({
                    'name': 'Volume ≥ avg',
                    'passed': bool(float(volume_ratio) >= 1.0),
                    'detail': f'{float(volume_ratio):.2f}x',
                })

            # SCORE-002: only gate entries (passed is True/False) can fail.
            # Rank entries have passed=None and are excluded from
            # failed_criteria regardless of value.
            failed_criteria = [
                c['name'] for c in buy_criteria
                if c.get('passed') is False
            ]
            passes_all_buy_criteria = all(
                c.get('passed') is True
                for c in buy_criteria
                if c.get('kind') != 'rank'
            ) and any(
                c.get('kind') != 'rank' for c in buy_criteria
            )

            analysis_result = {
                'symbol': symbol,
                'price': price,
                'sma_fast': sma_fast_daily,
                'sma_slow': sma_slow_daily,
                'rsi': rsi_daily,
                'signal': signal,
                'signal_strength': signal_strength,
                'total_score': total_score,
                'rsi_score': rsi_score_daily,
                'sma_score': _sma_score_daily,
                'macd_score': _macd_score_daily,
                'bb_score': _bb_score_daily,
                'buy_criteria': buy_criteria,
                'passes_all_buy_criteria': passes_all_buy_criteria,
                'filter_results': filter_results,
                'blocked_by': blocked_by,
                'blocked_count': blocked_count,
                'timestamp': latest.get('timestamp', datetime.now(timezone.utc)),
                'multi_timeframe': True,
                'volume_confirmed': volume_confirmed,
                'volume_ratio': volume_ratio,
                # NOBUY-FIX-001 FIX 3: real display values (see log paths).
                # macd is None only when the column is missing/non-finite;
                # bb_pos is None only when the bands are missing/degenerate;
                # vwap_distance is a percent; atr_pct is a percent.
                'macd': _disp_macd,
                'macd_histogram': (
                    self._safe_float(macd_hist) if macd_hist is not None else None
                ),
                'bb_upper': self._safe_float(latest_daily.get('BB_upper', None)),
                'bb_lower': self._safe_float(latest_daily.get('BB_lower', None)),
                'bb_pos': _disp_bb_pos,
                'vwap_distance': _disp_vwap_distance,
                'volatility_tier': _disp_volatility_tier,
                'atr_pct': _disp_atr_pct,
            }

            # Add hourly data to result if available
            if hourly_indicators is not None:
                analysis_result['hourly_rsi'] = hourly_indicators['RSI']
                analysis_result['hourly_signal'] = hourly_signal

            # MTF BUY OBSERVABILITY: stamp the daily signal and the
            # normalized MTF outcome/reason onto the analysis_result so the
            # downstream _build_decision_snapshot() helper can persist them
            # without re-deriving anything from current indicators/config.
            # These values are decision-time facts and are NEVER recomputed.
            analysis_result['daily_signal'] = daily_signal  # None|"BUY"|"SELL"
            analysis_result['mtf_outcome'] = self._last_mtf_outcome
            analysis_result['mtf_reason'] = self._last_mtf_reason
            analysis_result['mtf_hourly_data_available'] = (
                self._last_mtf_hourly_data_available
            )

            if ai_insight and self.use_ai_for_ticker_analysis:
                analysis_result['ai_insight'] = ai_insight

            self.mark_recent_research(symbol)
            return analysis_result

        except Exception as e:
            logging.debug(f"Multi-timeframe analysis failed for {symbol}: {e}")
            return None

    def check_earnings_calendar(self, symbol: str, days_ahead: int = 3) -> tuple:
        """
        Check if stock has earnings coming up within specified days.
        Uses Yahoo Finance free API.

        Args:
            symbol: Stock symbol
            days_ahead: Number of days to look ahead

        Returns:
            (has_earnings: bool, earnings_date: datetime or None, days_until: int or None)
        """
        try:
            ticker = yf.Ticker(symbol)
            earnings_dates = ticker.earnings_dates

            if earnings_dates is None or earnings_dates.empty:
                return (False, None, None)

            # Get the next earnings date
            now = datetime.now()
            for date in earnings_dates.index:
                if isinstance(date, str):
                    # Parse string format
                    earnings_date = pd.to_datetime(date)
                else:
                    earnings_date = date

                # Skip past earnings
                if earnings_date <= now:
                    continue

                # Check if within the window
                days_until = (earnings_date - now).days

                if days_until <= days_ahead:
                    return (True, earnings_date, days_until)

            return (False, None, None)

        except Exception as e:
            logging.debug(f"Earnings check failed for {symbol}: {e}")
            return (False, None, None)

    def _finalize_filter_results(self, filter_results: Dict) -> tuple:
        """
        Compute blocked_by and blocked_count from a populated filter_results dict.
        Called by both analyze_multi_timeframe and analyze_symbol before they
        build their respective analysis_result dicts.

        Returns (filter_results, blocked_by, blocked_count).
        blocked_by is the first filter that blocked, or None.
        """
        blocking_filters = [
            name for name, res in filter_results.items()
            if res.get('blocked') is True
        ]
        blocked_count = len(blocking_filters)
        blocked_by = blocking_filters[0] if blocking_filters else None
        return filter_results, blocked_by, blocked_count

    # =============================================================================
    # SCORE-001 — Normalize indicator scores
    # =============================================================================
    # Documented component ranges (BEFORE any volatility-tier multiplier and
    # BEFORE final _clamp_total_score()):
    #
    #   RSI:        -25 .. +25   (linear; RSI=0 → +25, RSI=50 → 0, RSI=100 → -25)
    #   SMA:        -25 .. +25   (5% SMA separation = ±25; >5% saturates)
    #   MACD:       -25 .. +25   (ATR-normalized: 1 ATR of histogram = ±25)
    #   BB:         -25 .. +25   (lower band=+25, upper band=-25, midpoint=0)
    #   Catalyst:    0  .. +25   (additive bonus from gap-up / volume surge)
    #   Regime:    -20  .. +20   (market regime penalty/bonus, optional)
    #
    # After the documented low-volatility RSI multiplier (1.3x) or high-volatility
    # SMA multiplier (1.3x) the affected component can briefly span ±32.5 in
    # either direction. That is the documented worst case.
    #
    # The final total_score is clamped to 0..100 by _clamp_total_score() as
    # defense-in-depth so a malformed input, an indicator regression, or a
    # future strategy tweak can never push a BUY/SELL gate out of its
    # documented 0..100 range.
    #
    # Monotonicity contract: stronger bullish evidence (lower RSI, wider
    # positive SMA separation, larger positive MACD, price closer to lower
    # BB) NEVER reduces the score. Stronger bearish evidence NEVER increases
    # it. The MACD formula is dimensionless (macd_histogram / ATR), so a
    # high-volatility symbol and a low-volatility symbol receive comparable
    # MACD contribution and MACD cannot dominate via raw price scale.
    # =============================================================================

    @staticmethod
    def _is_finite_number(value: object) -> bool:
        """Return True iff ``value`` is a finite real number (no NaN, no
        inf, no unparseable input). Used by the scoring helpers to detect
        invalid indicator data and fail closed."""
        if value is None:
            return False
        if isinstance(value, bool):  # bool is a subclass of int; reject
            return False
        if isinstance(value, float):
            return math.isfinite(value)
        if isinstance(value, (int,)):
            return True
        if isinstance(value, (str, bytes)):
            try:
                f = float(value)
            except (TypeError, ValueError):
                return False
            return math.isfinite(f)
        # numpy / pandas scalars and pd.NA / NaT
        try:
            if pd.isna(value):  # type: ignore[arg-type]
                return False
        except (TypeError, ValueError):
            pass
        try:
            f = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return False
        return math.isfinite(f)

    # ---- SCORE-002 observability: fail-closed reason codes ---------------
    #
    # Stable, machine-readable tokens that identify which validation check
    # caused ``_score_components`` or ``_clamp_total_score`` to return
    # ``None``. The fallback persistence path (SKIPPED_INVALID_DATA rows)
    # uses these reasons to make the exact failure point visible after
    # the fact. They MUST NOT change without updating dashboards/tests.
    #
    # The full set of possible reasons (single-field):
    #   - rsi_non_finite
    #   - sma_fast_non_finite
    #   - sma_slow_non_finite
    #   - macd_histogram_non_finite
    #   - atr_non_finite
    #   - atr_zero
    #   - bb_upper_non_finite
    #   - bb_lower_non_finite
    #   - close_non_finite
    #   - catalyst_non_finite
    #   - macd_ratio_non_finite   (defensive: macd_hist/atr non-finite)
    #   - clamp_total_score_non_finite
    # When multiple fields are invalid simultaneously, the reason string
    # is the comma-joined ordered list of those tokens (so the first
    # invalid field is the first token, matching the existing first-fail
    # short-circuit contract preserved by callers).
    SCORE_REASON_RSI_NON_FINITE = "rsi_non_finite"
    SCORE_REASON_SMA_FAST_NON_FINITE = "sma_fast_non_finite"
    SCORE_REASON_SMA_SLOW_NON_FINITE = "sma_slow_non_finite"
    SCORE_REASON_MACD_HISTOGRAM_NON_FINITE = "macd_histogram_non_finite"
    SCORE_REASON_ATR_NON_FINITE = "atr_non_finite"
    SCORE_REASON_ATR_ZERO = "atr_zero"
    SCORE_REASON_BB_UPPER_NON_FINITE = "bb_upper_non_finite"
    SCORE_REASON_BB_LOWER_NON_FINITE = "bb_lower_non_finite"
    SCORE_REASON_CLOSE_NON_FINITE = "close_non_finite"
    SCORE_REASON_CATALYST_NON_FINITE = "catalyst_non_finite"
    SCORE_REASON_MACD_RATIO_NON_FINITE = "macd_ratio_non_finite"
    SCORE_REASON_CLAMP_NON_FINITE = "clamp_total_score_non_finite"

    def _score_components(
        self,
        latest: pd.Series,
        catalyst_score: float = 0.0,
    ) -> Optional[Dict[str, float]]:
        """Compute bounded component scores for one bar's indicators.

        Returns a dict with the four documented components plus a
        diagnostic ``macd_atr_ratio`` and the validated ``catalyst_score``.
        Each component is individually clamped to its documented range
        BEFORE any volatility-tier multiplier is applied, so the returned
        values are always within ``±25`` regardless of input scale. The
        volatility-tier multiplier in :meth:`analyze_symbol` is applied on
        top of these and may briefly push RSI / SMA to ±32.5; the final
        ``_clamp_total_score`` is responsible for keeping the published
        total in 0..100.

        MACD uses the dimensionless ratio ``macd_histogram / ATR`` so the
        component cannot dominate via raw price scale (the prior
        ``(macd_hist / price) * 5000`` scaling was symbol-dependent).

        **Fail-closed:** if any required input (RSI, SMA_fast, SMA_slow,
        MACD_histogram, ATR, BB_upper, BB_lower, close) is missing,
        non-finite, or unparseable, or if ``catalyst_score`` is not a
        finite number, the function returns ``None`` and the caller MUST
        treat the symbol as non-actionable (skip/HOLD). It does NOT
        silently substitute a neutral 0, which would let a missing MACD
        or ATR pass other components' bullish contribution through and
        produce a false BUY.

        This is a thin wrapper over :meth:`_score_components_with_reason`
        that preserves the existing call-site contract (returns just the
        dict on success, ``None`` on failure). See
        :meth:`_score_components_with_reason` for the reason token.
        """
        components, _reason = self._score_components_with_reason(
            latest, catalyst_score=catalyst_score,
        )
        return components

    def _score_components_with_reason(
        self,
        latest: pd.Series,
        catalyst_score: float = 0.0,
    ) -> Tuple[Optional[Dict[str, float]], Optional[str]]:
        """Compute bounded component scores and report a fail-closed reason.

        Returns ``(components_dict_or_None, reason_token_or_None)``.

        On success: ``(dict, None)`` — components are within their
        documented ranges; the reason slot is unused.

        On fail-closed: ``(None, reason_token_or_comma_joined_tokens)``
        where the reason identifies which validation(s) failed. The token
        list is ordered (left-to-right) by the order in which the
        offending fields appear in ``SCORE_REASON_*``. When multiple
        fields are invalid, every invalid field is reported so the
        production dashboard can distinguish "only MACD was bad" from
        "everything was bad" without rerunning analysis.

        This helper is intentionally a pure function (no DB / logging
        side-effects) so tests can assert exact reason tokens for each
        fail-closed case.
        """
        # Map each required indicator to its reason token. Order is
        # preserved for multi-field reports so the first-listed token
        # corresponds to the first invalid field detected.
        required: List[Tuple[str, str]] = [
            ("RSI", self.SCORE_REASON_RSI_NON_FINITE),
            (f"SMA_{self.sma_fast}", self.SCORE_REASON_SMA_FAST_NON_FINITE),
            (f"SMA_{self.slow_getter()}", self.SCORE_REASON_SMA_SLOW_NON_FINITE),
            ("MACD_histogram", self.SCORE_REASON_MACD_HISTOGRAM_NON_FINITE),
            ("ATR", self.SCORE_REASON_ATR_NON_FINITE),
            ("BB_upper", self.SCORE_REASON_BB_UPPER_NON_FINITE),
            ("BB_lower", self.SCORE_REASON_BB_LOWER_NON_FINITE),
            ("close", self.SCORE_REASON_CLOSE_NON_FINITE),
        ]
        values: Dict[str, object] = {}
        invalid: List[str] = []
        for field, reason_token in required:
            v = latest.get(field) if hasattr(latest, "get") else None
            if not self._is_finite_number(v):
                invalid.append(reason_token)
            else:
                values[field] = v
        if not self._is_finite_number(catalyst_score):
            invalid.append(self.SCORE_REASON_CATALYST_NON_FINITE)
        if invalid:
            # Preserve the existing first-fail short-circuit semantic for
            # callers that compare against a single reason token: the
            # first invalid token is the dominant one.
            return None, ",".join(invalid)

        rsi = float(values["RSI"])
        sma_fast_val = float(values[f"SMA_{self.sma_fast}"])
        sma_slow_val = float(values[f"SMA_{self.slow_getter()}"])
        macd_hist = float(values["MACD_histogram"])
        atr = float(values["ATR"])
        bb_upper = float(values["BB_upper"])
        bb_lower = float(values["BB_lower"])
        price = float(values["close"])
        catalyst = float(catalyst_score)

        # RSI: monotonic linear. RSI=0 -> +25 (max bullish), RSI=50 -> 0,
        # RSI=100 -> -25 (max bearish). Always clamped to ±25.
        rsi_score = max(-25.0, min(25.0, 25.0 - (rsi / 2.0)))

        # SMA: pct separation × 5. 5% separation = ±25 (saturates beyond).
        sma_score = 0.0
        if sma_slow_val > 0:
            sma_pct = ((sma_fast_val - sma_slow_val) / sma_slow_val) * 100.0
            sma_score = max(-25.0, min(25.0, sma_pct * 5.0))

        # MACD: ATR-normalized. 1 ATR of histogram = ±25. Dimensionless,
        # so volatility differences across symbols are absorbed by ATR.
        # Extreme inputs are clamped to ±25 (defense-in-depth). ATR must
        # be strictly positive; an ATR of 0 (or any value that makes the
        # MACD ratio non-finite) fails closed.
        macd_score = 0.0
        macd_ratio = 0.0
        if atr > 0:
            macd_ratio = macd_hist / atr
            if not self._is_finite_number(macd_ratio):
                return None, self.SCORE_REASON_MACD_RATIO_NON_FINITE
            macd_score = max(-25.0, min(25.0, macd_ratio * 25.0))
        else:
            # ATR is required to be strictly positive for the MACD
            # ratio to be well-defined. ATR=0 fails closed.
            return None, self.SCORE_REASON_ATR_ZERO

        # BB: position-based. lower band -> +25, upper band -> -25.
        bb_score = 0.0
        if bb_upper > bb_lower > 0 and price > 0:
            bb_position = (price - bb_lower) / (bb_upper - bb_lower)
            bb_score = max(-25.0, min(25.0, 25.0 - (bb_position * 50.0)))

        return {
            "rsi_score": rsi_score,
            "sma_score": sma_score,
            "macd_score": macd_score,
            "bb_score": bb_score,
            "catalyst_score": catalyst,
            # Diagnostic field: the raw dimensionless MACD ratio
            # (macd_histogram / ATR) is exposed for tests and audit so the
            # normalization can be inspected without re-deriving it.
            "macd_atr_ratio": macd_ratio,
        }, None

    def slow_getter(self) -> int:
        """Compatibility shim: returns the configured slow SMA period.

        Used by ``_score_components`` to look up the slow SMA column
        without baking the format string into the validation block.
        """
        return self.sma_slow

    def _clamp_total_score(self, raw_score: object) -> Optional[float]:
        """Explicit defense-in-depth clamp of total_score to 0..100.

        Each component is individually clamped to its documented range, but
        the sum (plus volatility-tier multiplier, catalyst bonus, regime
        adjustment, and hourly blend) can theoretically exceed 0..100.
        This final clamp guarantees the published total_score contract
        regardless of intermediate inputs.

        **Fail-closed:** returns ``None`` for NaN, inf, unparseable, or
        non-numeric input. Callers MUST treat ``None`` as "non-actionable;
        skip/HOLD" rather than substituting 0 (which would appear as the
        most extreme bearish score and could in principle corrupt the
        ``total_score`` history of a symbol with malformed data).

        Thin wrapper over :meth:`_clamp_total_score_with_reason`; preserves
        the existing call-site contract. See that method for the reason
        token.
        """
        value, _reason = self._clamp_total_score_with_reason(raw_score)
        return value

    def _clamp_total_score_with_reason(
        self, raw_score: object,
    ) -> Tuple[Optional[float], Optional[str]]:
        """Compute the 0..100 clamped total and report a fail-closed reason.

        Returns ``(clamped_value_or_None, reason_token_or_None)``.

        On success: ``(float in 0..100, None)``.

        On fail-closed: ``(None, self.SCORE_REASON_CLAMP_NON_FINITE)``.
        This helper is a pure function so tests can assert the reason.
        """
        if not self._is_finite_number(raw_score):
            return None, self.SCORE_REASON_CLAMP_NON_FINITE
        return max(0.0, min(100.0, float(raw_score))), None

    def check_sp_relative_strength(self, symbol: str, df: pd.DataFrame, lookback_days: int = 20) -> tuple:
        """
        Check if stock is outperforming SPY over the lookback period.

        Args:
            symbol: Stock symbol
            df: Stock DataFrame with price data
            lookback_days: Number of days to compare (default: 20)

        Returns:
            (outperforming: bool, stock_return: float, spy_return: float, spread: float)
        """
        try:
            # Guard against None or empty DataFrame
            if df is None or df.empty or 'close' not in df.columns:
                return (True, 0, 0, 0)

            # Calculate stock return
            if len(df) < lookback_days:
                return (True, 0, 0, 0)  # Not enough data, don't filter

            current_price = df['close'].iloc[-1]
            past_price = df['close'].iloc[-lookback_days]

            if pd.isna(current_price) or pd.isna(past_price) or past_price <= 0:
                return (True, 0, 0, 0)

            stock_return = ((current_price - past_price) / past_price) * 100

            # Get SPY data (use cache if available for this cycle)
            spy_symbol = "SPY"
            if spy_symbol in self._market_data_cache:
                # Use cached SPY data if available
                cached_time, spy_df = self._market_data_cache.get(spy_symbol, (None, None))
                if spy_df is not None and len(spy_df) >= lookback_days:
                    spy_current = spy_df['close'].iloc[-1]
                    spy_past = spy_df['close'].iloc[-lookback_days]
                    if not pd.isna(spy_current) and not pd.isna(spy_past) and spy_past > 0:
                        spy_return = ((spy_current - spy_past) / spy_past) * 100
                        spread = stock_return - spy_return
                        return (spread > 0, stock_return, spy_return, spread)

            # Fallback to yfinance if no cache
            spy = yf.Ticker("SPY")
            spy_hist = spy.history(period=f"{lookback_days+10}d")

            if spy_hist.empty or len(spy_hist) < lookback_days:
                return (True, 0, 0, 0)  # Can't get SPY data, don't filter

            spy_current = spy_hist['Close'].iloc[-1]
            spy_past = spy_hist['Close'].iloc[-lookback_days]

            if pd.isna(spy_current) or pd.isna(spy_past) or spy_past <= 0:
                return (True, 0, 0, 0)

            spy_return = ((spy_current - spy_past) / spy_past) * 100

            # Spread: positive = stock outperforming SPY
            spread = stock_return - spy_return

            # Stock is outperforming if spread > 0
            return (spread > 0, stock_return, spy_return, spread)

        except Exception as e:
            logging.debug(f"SPY relative strength check failed for {symbol}: {e}")
            return (True, 0, 0, 0)  # Don't filter if check fails

    def check_volume_confirmation(self, df: pd.DataFrame, min_volume_ratio: float = 1.0) -> tuple:
        """
        Check if volume confirms the price movement.

        Args:
            df: DataFrame with volume data
            min_volume_ratio: Minimum volume / volume_sma_20 ratio (default: 1.0 = above average)

        Returns:
            (confirmed: bool, volume_ratio: float, volume_sma: float)
        """
        if df is None or len(df) < 20:
            return False, 0.0, 0.0

        latest = df.iloc[-1]
        volume = latest.get('volume', 0)
        volume_sma = latest.get('volume_sma_20', 0)

        if volume_sma is None or volume_sma == 0:
            return False, 0.0, 0.0

        volume_ratio = volume / volume_sma
        confirmed = volume_ratio >= min_volume_ratio

        return confirmed, volume_ratio, volume_sma

    def calculate_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        """Calculate technical indicators"""
        if len(df) < max(self.sma_slow, self.rsi_period):
            return df

        # SMAs
        df[f'SMA_{self.sma_fast}'] = df['close'].rolling(window=self.sma_fast).mean()
        df[f'SMA_{self.sma_slow}'] = df['close'].rolling(window=self.sma_slow).mean()

        # RSI
        delta = df['close'].diff()
        gain = (delta.where(delta > 0, 0)).rolling(window=self.rsi_period).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window=self.rsi_period).mean()
        rs = gain / loss
        df['RSI'] = 100 - (100 / (1 + rs))

        # MACD (12, 26, 9)
        ema_12 = df['close'].ewm(span=12, adjust=False).mean()
        ema_26 = df['close'].ewm(span=26, adjust=False).mean()
        df['MACD'] = ema_12 - ema_26
        df['MACD_signal'] = df['MACD'].ewm(span=9, adjust=False).mean()
        df['MACD_histogram'] = df['MACD'] - df['MACD_signal']

        # Bollinger Bands (20, 2) - for mean-reversion signals
        df['BB_middle'] = df['close'].rolling(window=20).mean()
        bb_std = df['close'].rolling(window=20).std()
        df['BB_upper'] = df['BB_middle'] + (2 * bb_std)
        df['BB_lower'] = df['BB_middle'] - (2 * bb_std)
        df['BB_width'] = (df['BB_upper'] - df['BB_lower']) / df['BB_middle']  # Bandwidth

        # ATR (Average True Range) - for volatility-based position sizing
        high_low = df['high'] - df['low']
        high_close = abs(df['high'] - df['close'].shift())
        low_close = abs(df['low'] - df['close'].shift())
        true_range = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
        df['ATR'] = true_range.rolling(window=14).mean()
        df['ATR_pct'] = (df['ATR'] / df['close']) * 100  # ATR as percentage of price

        # Volume SMA - for volume confirmation
        df['volume_sma_20'] = df['volume'].rolling(window=20).mean()
        df['volume_ratio'] = df['volume'] / df['volume_sma_20']  # Current volume vs 20-day average

        # VWAP (Volume Weighted Average Price) - for entry timing
        typical_price = (df['high'] + df['low'] + df['close']) / 3
        df['vwap'] = (typical_price * df['volume']).cumsum() / df['volume'].cumsum()
        # Fill NaN values in VWAP using forward fill then backward fill
        df['vwap'] = df['vwap'].ffill().bfill()
        df['vwap_distance'] = ((df['close'] - df['vwap']) / df['vwap']) * 100  # Distance from VWAP in %

        return df

    def analyze_symbol(self, symbol: str, use_ai: bool = False) -> Optional[Dict]:
        """Analyze symbol for trading opportunities with optional AI enhancement"""
        # SCORE-002 observability: clear the scratch reason field at the
        # start of each call so a stale value from a prior analysis
        # cannot leak into the SKIPPED_INVALID_DATA persistence path.
        self._last_score_error_reason = None
        # MTF BUY OBSERVABILITY: clear the MTF scratch fields too. The
        # single-timeframe path never populates them and never emits the
        # ``multi_timeframe`` snapshot block, but explicit clearing
        # prevents any future cross-symbol leakage if a refactor ever
        # touches the scratch-state contract.
        self._last_mtf_outcome = None
        self._last_mtf_reason = None
        self._last_mtf_daily_signal = None
        self._last_mtf_hourly_signal = None
        self._last_mtf_hourly_data_available = False
        try:
            df = self.get_market_data(symbol)
            if df is None or len(df) < self.sma_slow:
                return None

            df = self.calculate_indicators(df)
            latest = df.iloc[-1]

            if pd.isna(latest[f'SMA_{self.sma_fast}']) or pd.isna(latest['RSI']):
                return None

            sma_fast = latest[f'SMA_{self.sma_fast}']
            sma_slow = latest[f'SMA_{self.sma_slow}']
            rsi = latest['RSI']
            price = latest['close']

            # NOBUY-FIX-001 FIX 2 (rev): universe price floor from the
            # already-loaded daily bar (zero extra API calls).
            if not self._passes_price_floor_value(price):
                return self._price_floor_ineligible_result(
                    symbol, price, latest, multi_timeframe=False,
                )

            signal = None
            signal_strength = "WEAK"
            ai_insight = None

            # SCORE-002 defensive: filter_results is initialized here
            # so the filter entries assembled further down always have
            # a dict to mutate. Pre-SCORE-002 this was a latent binding
            # only triggered when the prior MTF path (Path 1) had
            # already exited, but the analyze_symbol function continues
            # to populate filter_results below. SCORE-002's expanded
            # eligibility surface increases the trigger rate for this
            # latent bug; the fix is independent of the SCORE-002
            # semantic change.
            filter_results: Dict = {}
            # SCORE-002 defensive: the second analysis path (Path 2)
            # below references locals initialized only in Path 1
            # (mtf_conflict_blocked, volume_downgrade, volume_ratio,
            # ai_research, daily_signal, hourly_signal). Initialize
            # them with safe defaults so Path 2 doesn't NameError.
            mtf_conflict_blocked = False
            volume_downgrade = False
            volume_ratio = latest.get('volume_ratio', 1.0)
            ai_research = None
            daily_signal = None
            hourly_signal = None

            # SCORE-001: compute bounded component scores from the indicators
            # produced by calculate_indicators(). Each component is individually
            # clamped to its documented range (±25). The dimensionless MACD
            # ratio (macd_histogram / ATR) absorbs volatility differences so
            # MACD cannot dominate via raw price scale.
            #
            # SCORE-001 fail-closed (amend #1): catalyst_score is also
            # validated and routed through the helper. If any required
            # indicator (RSI, SMA fast/slow, MACD_histogram, ATR, BB
            # upper/lower, close) or catalyst is non-finite, the helper
            # returns None and this function aborts with None so the
            # caller treats the symbol as non-actionable (skip/HOLD).
            # No BUY, no SELL, and no published 0/100 score is emitted.
            catalyst_data = self.scan_catalysts(symbol)
            catalyst_score = catalyst_data.get('catalyst_score', 0)
            # SCORE-002 observability: capture the fail-closed reason so
            # the SKIPPED_INVALID_DATA persistence path can record
            # exactly which validation tripped. The plain helper is still
            # used by every other caller (signature unchanged); this is
            # the only call site that needs the reason token. The reason
            # is exposed via ``self._last_score_error_reason`` because
            # ``analyze_symbol`` is contractually ``-> Optional[Dict]``
            # and we MUST NOT change that contract (callers branch on
            # ``None`` to decide whether to enter the fallback HOLD
            # score path).
            components, score_error_reason = self._score_components_with_reason(
                latest, catalyst_score=catalyst_score,
            )
            if components is None:
                logging.debug(
                    f"⏸ {symbol}: SCORE-001 fail-closed; invalid indicator "
                    f"or catalyst data ({score_error_reason}), skipping analysis"
                )
                # Per-symbol scratch field; cleared at the start of each
                # analysis call so a stale value cannot leak between
                # symbols or cycles.
                self._last_score_error_reason = score_error_reason
                return None
            rsi_score = components['rsi_score']
            sma_score = components['sma_score']
            macd_score = components['macd_score']
            bb_score = components['bb_score']
            macd_atr_ratio = components['macd_atr_ratio']

            # SCORE-002 defensive: Path 2's analysis_result also
            # references MTF-specific score locals
            # (rsi_score_daily, _sma_score_daily, _macd_score_daily,
            # _bb_score_daily) that were only defined in Path 1.
            rsi_score_daily = rsi_score
            _sma_score_daily = sma_score
            _macd_score_daily = macd_score
            _bb_score_daily = bb_score

            # Get volatility tier and adjust scoring
            # Low volatility = mean-reversion works better
            # High volatility = momentum works better
            # Note: the 1.3x multiplier can briefly push the affected component
            # beyond its documented ±25 range (±32.5 worst case). The final
            # _clamp_total_score() below is the authoritative 0..100 guard.
            atr_pct = latest.get('ATR_pct', 0)
            volatility_tier = 'mid'
            if pd.notna(atr_pct):
                if atr_pct < 2.0:
                    volatility_tier = 'low'
                    # Boost mean-reversion signals for low volatility
                    rsi_score *= 1.3  # Stronger weight on RSI for low-vol
                elif atr_pct > 5.0:
                    volatility_tier = 'high'
                    # Boost momentum signals for high volatility
                    sma_score *= 1.3  # Stronger weight on SMA/momentum for high-vol

            # Multi-timeframe blending: blend daily (70%) with hourly (30%)
            # Hourly score uses RSI + SMA on 1-hour bars for intraday confirmation
            hourly_score = None
            if self.enable_multi_timeframe:
                try:
                    df_hourly = self.get_hourly_market_data(symbol, lookback_hours=120)
                    if df_hourly is not None and len(df_hourly) >= self.sma_slow:
                        df_hourly = self.calculate_indicators(df_hourly)
                        h = df_hourly.iloc[-1]
                        h_rsi = h.get('RSI', float('nan'))
                        h_sma_fast = h.get(f'SMA_{self.sma_fast}', float('nan'))
                        h_sma_slow = h.get(f'SMA_{self.sma_slow}', float('nan'))
                        if pd.notna(h_rsi) and pd.notna(h_sma_fast) and pd.notna(h_sma_slow):
                            # Simplified 0-100 score from hourly indicators
                            h_rsi_score = 0
                            if h_rsi < 30:
                                h_rsi_score = 25 * (1 - h_rsi / 30)
                            elif h_rsi > 70:
                                h_rsi_score = -25 * ((h_rsi - 70) / 30)
                            h_sma_score = 0
                            if h_sma_fast > h_sma_slow:
                                h_sma_pct = ((h_sma_fast - h_sma_slow) / h_sma_slow) * 100
                                h_sma_score = min(25, h_sma_pct * 5)
                            elif h_sma_fast < h_sma_slow:
                                h_sma_pct = ((h_sma_slow - h_sma_fast) / h_sma_slow) * 100
                                h_sma_score = -min(25, h_sma_pct * 5)
                            hourly_score = h_rsi_score + h_sma_score
                except Exception as e:
                    logging.debug(f"Hourly score failed for {symbol}: {e}")

            # Total Score (0-100 scale, 50 = neutral) - daily component.
            # Centered at 50: raw signed sum of components plus 50, then
            # explicitly clamped to 0..100 via _clamp_total_score().
            # The raw signed daily score is kept separate so the existing
            # SELL threshold check (signed ``<= -50``) can still fire on
            # strong bearish indicators without the clamp hiding it.
            #
            # SCORE-001 fail-closed (amend #1): if _clamp_total_score
            # returns None (NaN/unparseable input slipped through), this
            # function aborts with None rather than publishing a 0/100
            # bearish score.
            daily_raw_signed = rsi_score + sma_score + macd_score + bb_score + catalyst_score
            daily_score, daily_clamp_reason = self._clamp_total_score_with_reason(
                50.0 + daily_raw_signed,
            )
            if daily_score is None:
                logging.debug(
                    f"⏸ {symbol}: SCORE-001 fail-closed; daily_score clamp "
                    f"received non-finite input ({daily_clamp_reason}), skipping analysis"
                )
                self._last_score_error_reason = daily_clamp_reason
                return None

            if hourly_score is not None:
                # hourly_score is also signed; blend preserves signed range.
                blended_signed = (
                    daily_raw_signed * (1 - self.hourly_weight)
                    + hourly_score * self.hourly_weight
                )
                total_score, blended_clamp_reason = self._clamp_total_score_with_reason(
                    50.0 + blended_signed,
                )
                if total_score is None:
                    logging.debug(
                        f"⏸ {symbol}: SCORE-001 fail-closed; blended total "
                        f"clamp received non-finite input ({blended_clamp_reason}), skipping analysis"
                    )
                    self._last_score_error_reason = blended_clamp_reason
                    return None
                logging.debug(
                    f"MTF blend {symbol}: daily_signed={daily_raw_signed:.1f} "
                    f"hourly={hourly_score:.1f} \u2192 blended_signed={blended_signed:.1f} "
                    f"total={total_score:.1f}"
                )
            else:
                blended_signed = daily_raw_signed
                total_score = daily_score

            # Determine signal.
            #
            # SCORE-002 (PR-ready): BUY eligibility is determined entirely
            # by non-score strategy gates. total_score is the published
            # 0..100 quality rank and may NOT independently turn an
            # otherwise eligible BUY into HOLD. The non-score BUY gates
            # are the documented indicator set:
            #
            #   - RSI < rsi_buy_threshold (oversold, default 30)
            #   - SMA fast > SMA slow (uptrend)
            #   - MACD histogram > 0
            #   - Volume >= average (when enable_volume_confirmation is True)
            #
            # Volume confirmation is also a downstream BUY->HOLD filter
            # (see enable_volume_confirmation block below); it is checked
            # here too as part of the documented BUY requirements so a
            # candidate does not pass eligibility and immediately fail
            # the volume filter downstream (which would silently couple
            # the two paths).
            #
            # Signal strength STRONG/MEDIUM continues to derive from
            # total_score (rank-derived), preserving the existing
            # calculate_position_size allocation mapping.
            #
            # SELL uses the internal signed blended score against the
            # existing -50 hardcoded threshold so the corrected score
            # scale does not silently swallow bearish signals. SCORE-002
            # does NOT change SELL logic, SELL thresholds, or position
            # sizing. min_score_buy (default 50) is preserved in the
            # settings schema for backward compatibility but is no
            # longer consulted here; SCORE-002 forbids score from
            # independently gating BUY eligibility.
            macd_hist_for_gate = latest.get('MACD_histogram', None)
            volume_ratio_for_gate = latest.get('volume_ratio', None)
            buy_eligible = (
                (rsi is not None and pd.notna(rsi) and rsi < self.rsi_buy_threshold)
                and (sma_fast is not None and sma_slow is not None and sma_fast > sma_slow)
                and (macd_hist_for_gate is not None and pd.notna(macd_hist_for_gate) and float(macd_hist_for_gate) > 0)
                and (
                    not self.enable_volume_confirmation
                    or (
                        volume_ratio_for_gate is not None
                        and pd.notna(volume_ratio_for_gate)
                        and float(volume_ratio_for_gate) >= 1.0
                    )
                )
            )

            if buy_eligible:
                signal = "BUY"
                if total_score is not None and total_score >= 65:
                    signal_strength = "STRONG"
                else:
                    signal_strength = "MEDIUM"
            elif blended_signed <= -50:
                signal = "SELL"
                if blended_signed <= 20:
                    signal_strength = "STRONG"
                else:
                    signal_strength = "MEDIUM"
            else:
                signal = "HOLD"
                signal_strength = "WEAK"

            # Apply market regime modifiers (if enabled).
            # SCORE-002: the previous score-derived sub-gate inside the
            # regime filter was a BUY->HOLD suppression and is removed.
            # The non-score regime behavior (require a stronger RSI
            # threshold in trending markets) is preserved.
            regime_info = None
            regime_blocked = False
            if self.enable_regime_filter:
                try:
                    regime_info = self.get_current_market_regime()
                    mods = regime_info.get('modifiers', {})

                    if regime_info.get('regime') in ['TRENDING_BULLISH', 'TRENDING_BEARISH']:
                        # In trending markets, be more selective about BUY signals.
                        # SCORE-002: non-score-only regime gate — block BUY only if
                        # RSI exceeds the regime-modified oversold threshold.
                        # (Previously also required score below the
                        # STRONG/MEDIUM boundary; that score-derived
                        # sub-gate was removed by SCORE-002.)
                        if signal == "BUY" and rsi is not None and rsi >= mods.get('rsi_buy_threshold', self.rsi_buy_threshold):
                            signal = "HOLD"
                            signal_strength = "WEAK"
                            logging.debug(f"📊 {symbol}: Blocked by regime filter ({regime_info['regime']}, RSI: {rsi:.1f})")
                            regime_blocked = True

                    # Add regime info to result
                    if regime_info:
                        analysis_result['_regime'] = regime_info.get('regime')
                        analysis_result['_regime_adx'] = regime_info.get('adx')
                    filter_results['regime_filter'] = {
                        'passed': not regime_blocked,
                        'blocked': regime_blocked,
                        'reason': f"{regime_info.get('regime')} market" if regime_blocked else None,
                        'regime': regime_info.get('regime') if regime_info else None,
                        'adx': regime_info.get('adx') if regime_info else None,
                    }

                except Exception as e:
                    logging.debug(f"Regime check failed for {symbol}: {e}")
                    filter_results['regime_filter'] = {'passed': True, 'blocked': False, 'reason': None}

            # Earnings filter: skip BUY signals near earnings
            earnings_warning = None
            if signal == "BUY" and self.earnings_days_skip > 0:
                has_earnings, earnings_date, days_until = self.check_earnings_calendar(symbol, self.earnings_days_skip)
                if has_earnings:
                    signal = "HOLD"
                    signal_strength = "WEAK"
                    earnings_warning = f"Earnings in {days_until} days - skipping buy"
                    logging.info(f"⚠️ {symbol}: {earnings_warning}")
                    earnings_blocked = True
                    filter_results["earnings_filter"] = {
                        "passed": not earnings_blocked,
                        "blocked": earnings_blocked,
                        "reason": earnings_warning,
                        "days_until": days_until,
                    }

            # SPY Relative Strength filter: only buy stocks outperforming SPY
            sp_warning = None
            sp_blocked = False
            if signal == "BUY" and self.enable_sp_filter:
                # Need to recalculate indicators to get the dataframe
                df = self.calculate_indicators(df.copy())
                outperforming, stock_ret, spy_ret, spread = self.check_sp_relative_strength(symbol, df)
                if not outperforming:
                    signal = "HOLD"
                    signal_strength = "WEAK"
                    sp_warning = f"Underperforming SPY ({spread:+.1f}% spread)"
                    logging.info(f"⚠️ {symbol}: {sp_warning} (Stock: {stock_ret:+.1f}%, SPY: {spy_ret:+.1f}%)")

                    sp_blocked = True
                    filter_results["sp_relative_strength"] = {
                        "passed": not sp_blocked,
                        "blocked": sp_blocked,
                        "reason": sp_warning,
                        "spread": spread,
                    }
            # ================================================
            # NEW: Wire up additional signal filters (Phases 6.2, 7.1, 7.2, 7.3)
            # ================================================

            # Volume Confirmation filter - require above-average volume for BUY signals
            volume_warning = None
            volume_blocked = False
            # SCORE-002 defensive: initialize volume_ratio before the
            # gated branch so the filter_results entry below can
            # always serialize it. Pre-SCORE-002 this was a latent bug
            # only triggered when the SP filter or another filter
            # downgraded a candidate to HOLD before the volume filter
            # ran. SCORE-002's expanded eligibility surface increases
            # the trigger rate; the latent fix is independent of the
            # SCORE-002 semantic change.
            volume_ratio = latest.get('volume_ratio', 1.0)
            if signal == "BUY" and self.enable_volume_confirmation:
                if pd.notna(volume_ratio) and volume_ratio < 1.0:
                    signal = "HOLD"
                    signal_strength = "WEAK"
                    volume_warning = f"Below-average volume ({volume_ratio:.2f}x avg)"
                    logging.info(f"📊 {symbol}: Volume confirmation failed ({volume_ratio:.2f}x avg volume)")
                    volume_blocked = True
            filter_results["volume_confirmation"] = {
                "passed": not volume_blocked,
                "blocked": volume_blocked,
                "reason": volume_warning,
                "volume_ratio": float(volume_ratio) if pd.notna(volume_ratio) else None,
            }

            if signal == "BUY":
                try:
                    from src.analysis.trading_windows import is_trading_allowed
                    allowed, time_reason = is_trading_allowed()
                    if not allowed:
                        signal = "HOLD"
                        signal_strength = "WEAK"
                        logging.info(f"⏰ {symbol}: Blocked by trading window ({time_reason})")
                except Exception as e:
                    logging.debug(f"Trading window check failed: {e}")
            trading_window_blocked = True
            # SCORE-002 defensive: trading_window_warning was previously
            # only assigned inside the conditional branch; if signal was
            # downgraded to HOLD before this point, the local was never
            # defined. Initialize it explicitly so the filter_results
            # entry below always serializes.
            trading_window_warning = None
            filter_results["trading_window"] = {
                "passed": not trading_window_blocked,
                "blocked": trading_window_blocked,
                "reason": trading_window_warning,
            }

            # News Sentiment filter (Phase 7.1) - skip if strongly negative
            news_warning = None
            news_blocked = False
            # SCORE-002 defensive: news_score is referenced later even
            # when the BUY branch is skipped (e.g. signal already HOLD).
            news_score = None
            if signal == "BUY":
                try:
                    from src.analysis.news_sentiment import filter_signal_by_sentiment
                    allowed, news_score, news_reason = filter_signal_by_sentiment(symbol, signal)
                    if not allowed:
                        signal = "HOLD"
                        signal_strength = "WEAK"
                        news_warning = f"Negative news sentiment ({news_reason})"
                        news_blocked = True
                        logging.info(f"📰 {symbol}: {news_warning}")
                except Exception as e:
                    logging.debug(f"News sentiment check failed: {e}")

            # Short Interest filter (Phase 7.2) - skip if high short + bearish
            filter_results["news_sentiment"] = {
                "passed": not news_blocked,
                "blocked": news_blocked,
                "reason": news_warning,
                "news_score": news_score,
            }

            short_warning = None
            short_blocked = False
            # SCORE-002 defensive: squeeze_score is referenced in the
            # filter entry below even when the BUY branch is skipped.
            squeeze_score = None
            if signal == "BUY":
                try:
                    from src.analysis.short_interest import filter_by_short_interest
                    allowed, squeeze_score, short_reason = filter_by_short_interest(symbol, signal)
                    if not allowed:
                        signal = "HOLD"
                        signal_strength = "WEAK"
                        short_warning = f"Short interest warning ({short_reason})"
                        short_blocked = True
                        logging.info(f"📉 {symbol}: {short_warning}")
                except Exception as e:
                    logging.debug(f"Short interest check failed: {e}")

            filter_results["short_interest"] = {
                "passed": not short_blocked,
                "blocked": short_blocked,
                "reason": short_warning,
                "squeeze_score": squeeze_score,
            }

            insider_score = 0
            # SCORE-002 defensive: insider_boosted was only assigned
            # inside the BUY branch; preserve a default.
            insider_boosted = False
            if signal == "BUY":
                try:
                    from src.analysis.insider_trading import get_insider_score
                    insider_score = get_insider_score(symbol)
                    if insider_score > 50:
                        # Boost signal strength for strong insider buying
                        clamped, insider_clamp_reason = self._clamp_total_score_with_reason(
                            total_score + 10,
                        )
                        if clamped is None:
                            logging.debug(
                                f"⏸ {symbol}: SCORE-001 fail-closed; insider "
                                f"boost produced non-finite total "
                                f"({insider_clamp_reason}), skipping"
                            )
                            self._last_score_error_reason = insider_clamp_reason
                            return None
                        total_score = clamped
                        logging.info(f"📋 {symbol}: Insider score {insider_score} - signal boosted")
                except Exception as e:
                    logging.debug(f"Insider check failed: {e}")
            filter_results['insider_trading'] = {
                'passed': True,  # not a blocking filter
                'blocked': False,
                'reason': None,
                'insider_score': insider_score,
                'boosted': insider_boosted,
            }

            # ================================================
            # End new filters
            # ================================================

            # Ensure ai_research is always defined for blocked_by computation below
            ai_research = None

            # AI enhancement (if enabled globally, configured, and enabled at ticker level)
            if use_ai and self.ai.is_configured and self.use_ai_for_ticker_analysis and signal:
                try:
                    # Get AI research (non-blocking)
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    ai_research = loop.run_until_complete(self.ai.research_symbol(symbol, lookback_days=2))
                    loop.close()

                    if ai_research and ai_research.get('ai_recommendation'):
                        ai_rec = ai_research['ai_recommendation']
                        ai_signal = ai_rec.recommendation.upper()

                        # Enhance signal with AI
                        if ai_signal == signal and ai_rec.confidence > 0.7:
                            signal_strength = "AI_ENHANCED"
                            ai_insight = f"AI confirms {signal} with {ai_rec.confidence:.1%} confidence"
                        elif ai_signal != signal:
                            signal_strength = "CONFLICTED"
                            ai_insight = f"AI suggests {ai_signal} vs technical {signal}"

                except Exception as e:
                    if self._detect_rate_limit_error(str(e)) or self._detect_ai_failure_error(str(e)):
                        self._handle_rate_limit_error(e)
                        # Don't break the analysis, just skip AI for this symbol
                    logging.debug(f"AI analysis failed for {symbol}: {e}")

            ANALYSIS_RESULT_PLACEHOLDER = True
            # ── Populate filter_results with all downstream filter results ──────────
            # These were tracked via local variables as each filter ran;
            # now we assemble them into the filter_results dict.
            if 'filter_results' not in locals() or not filter_results:
                filter_results = {}

            # mtf conflict
            filter_results['multi_timeframe_conflict'] = {
                'passed': not mtf_conflict_blocked,
                'blocked': mtf_conflict_blocked,
                'reason': f"Daily {daily_signal} vs hourly {hourly_signal} conflict" if mtf_conflict_blocked else None,
                'daily_signal': str(daily_signal) if daily_signal else None,
                'hourly_signal': str(hourly_signal) if hourly_signal else None,
            }
            # volume downgrade
            filter_results['volume_downgrade'] = {
                'passed': not volume_downgrade,
                'blocked': volume_downgrade,
                'reason': f"Volume {float(volume_ratio):.2f}x avg" if volume_downgrade else None,
                'volume_ratio': float(volume_ratio) if pd.notna(volume_ratio) else None,
            }
            # ai conflict / enhancement
            ai_rec_data = ai_research.get('ai_recommendation') if ai_research else None
            ai_signal_raw = ai_rec_data.recommendation.upper() if ai_rec_data else None
            ai_conflict_blocked = (
                ai_signal_raw is not None
                and ai_signal_raw != signal
                and signal in ['BUY', 'SELL']
            )
            ai_enhanced_flag = (
                ai_signal_raw is not None
                and ai_signal_raw == signal
                and (ai_rec_data.confidence or 0) > 0.7
            )
            filter_results['ai_conflict'] = {
                'passed': not ai_conflict_blocked,
                'blocked': ai_conflict_blocked,
                'reason': f"AI recommends {ai_signal_raw} vs {signal}" if ai_conflict_blocked else None,
                'ai_signal': ai_signal_raw,
                'ai_confidence': float(ai_rec_data.confidence) if ai_rec_data else None,
                'enhanced': ai_enhanced_flag,
            }

            # ── Apply filter blocks (only if signal is BUY and filter is enabled) ────────
            if signal == "BUY":
                if self.enable_mtf_conflict_filter and mtf_conflict_blocked:
                    signal = "HOLD"
                    signal_strength = "WEAK"
                    logging.info(f"⏸ {symbol}: MTF conflict block (daily={daily_signal} vs hourly={hourly_signal})")
                elif self.enable_vol_downgrade_filter and volume_downgrade:
                    signal = "HOLD"
                    signal_strength = "WEAK"
                    logging.info(f"⏸ {symbol}: Volume downgrade block ({float(volume_ratio):.2f}x avg)")
                elif self.enable_ai_conflict_filter and ai_conflict_blocked:
                    signal = "HOLD"
                    signal_strength = "WEAK"
                    logging.info(f"⏸ {symbol}: AI conflict block (AI={ai_signal_raw} vs tech={signal})")

            filter_results, blocked_by, blocked_count = self._finalize_filter_results(filter_results)

            # SCORE-002: Path 2 also needs to publish buy_criteria and
            # passes_all_buy_criteria (Path 1 already does this for the
            # MTF-enabled flow). Pre-SCORE-002 Path 2 silently omitted
            # these fields, leaving them null for non-MTF analyses.
            buy_criteria_p2 = [
                {
                    'name': 'Score',
                    'passed': None,
                    'kind': 'rank',
                    'detail': f'{total_score:.0f}/100',
                },
                {
                    'name': 'RSI not overbought',
                    'passed': bool(rsi < 70),
                    'detail': f'{rsi:.1f}',
                },
                {
                    'name': 'SMA uptrend',
                    'passed': bool(sma_fast > sma_slow),
                    'detail': 'uptrend' if sma_fast > sma_slow else 'downtrend',
                },
                {
                    'name': 'MACD positive',
                    'passed': bool(latest.get('MACD_histogram') is not None and float(latest.get('MACD_histogram')) > 0),
                    'detail': f'{float(latest.get("MACD_histogram")):.3f}' if latest.get('MACD_histogram') is not None else 'N/A',
                },
            ]
            vratio_p2 = latest.get('volume_ratio', None)
            if vratio_p2 is not None and pd.notna(vratio_p2):
                buy_criteria_p2.append({
                    'name': 'Volume ≥ avg',
                    'passed': bool(float(vratio_p2) >= 1.0),
                    'detail': f'{float(vratio_p2):.2f}x',
                })
            failed_criteria_p2 = [
                c['name'] for c in buy_criteria_p2
                if c.get('passed') is False
            ]
            passes_all_buy_criteria_p2 = all(
                c.get('passed') is True for c in buy_criteria_p2
                if c.get('kind') != 'rank'
            ) and any(
                c.get('kind') != 'rank' for c in buy_criteria_p2
            )

            analysis_result = {
                'symbol': symbol,
                'price': price,
                'sma_fast': sma_fast,
                'sma_slow': sma_slow,
                'rsi': rsi,
                'macd': latest.get('MACD', 0),
                'macd_signal': latest.get('MACD_signal', 0),
                'macd_histogram': latest.get('MACD_histogram', 0),
                'bb_upper': latest.get('BB_upper', 0),
                'bb_middle': latest.get('BB_middle', 0),
                'bb_lower': latest.get('BB_lower', 0),
                # NOBUY-FIX-001 FIX 3: display values for the HOLD/WEAK log.
                'bb_pos': self._bollinger_position_pct(
                    price,
                    latest.get('BB_upper', None),
                    latest.get('BB_lower', None),
                ),
                'vwap_distance': self._safe_float(
                    latest.get('vwap_distance', None),
                ),
                'signal': signal,
                'signal_strength': signal_strength,
                'total_score': total_score,
                'rsi_score': rsi_score_daily,
                'sma_score': _sma_score_daily,
                'macd_score': _macd_score_daily,
                'bb_score': _bb_score_daily,
                'total_score': total_score,
                'rsi_score': rsi_score,
                'sma_score': sma_score,
                'macd_score': macd_score,
                'bb_score': bb_score,
                'volatility_tier': volatility_tier,
                'atr_pct': atr_pct if pd.notna(atr_pct) else 0,
                'catalyst_score': catalyst_score,
                'catalysts': catalyst_data.get('catalysts', []),
                'earnings_warning': earnings_warning,
                'sp_warning': sp_warning,
                'filter_results': filter_results,
                'blocked_by': blocked_by,
                'blocked_count': blocked_count,
                'buy_criteria': buy_criteria_p2,
                'passes_all_buy_criteria': passes_all_buy_criteria_p2,
                'failed_criteria': failed_criteria_p2,
                'timestamp': latest.get('timestamp', datetime.now(timezone.utc))
            }

            # Only use AI insight if enabled at ticker level
            if ai_insight and self.use_ai_for_ticker_analysis:
                analysis_result['ai_insight'] = ai_insight

            # Track research time for cooldown variety
            self.mark_recent_research(symbol)

            return analysis_result

        except Exception as e:
            logging.debug(f"Analysis failed for {symbol}: {e}")
            self.errors_count += 1
            return None

    def get_current_position_size(self, symbol: str) -> float:
        """Get current position size for a symbol"""
        try:
            position = self.trading_client.get_open_position(symbol)
            return float(position.qty) if position else 0.0
        except:
            return 0.0

    def get_current_position_value(self, symbol: str) -> float:
        """Get current position market value for a symbol"""
        try:
            position = self.trading_client.get_open_position(symbol)
            return float(position.market_value) if position else 0.0
        except:
            return 0.0

    def has_pending_orders(self, symbol: str) -> bool:
        """Check if there are pending orders for a symbol"""
        try:
            # Get all orders and filter for open/pending ones

            # Get recent orders and filter for open ones
            orders = list(self.trading_client.get_orders())

            # Filter for open statuses and matching symbol
            open_statuses = {
                OrderStatus.NEW, OrderStatus.ACCEPTED, OrderStatus.PENDING_NEW,
                OrderStatus.PARTIALLY_FILLED, OrderStatus.PENDING_CANCEL,
                OrderStatus.PENDING_REPLACE, OrderStatus.PENDING_REVIEW
            }

            pending_orders = [order for order in orders
                            if order.status in open_statuses and order.symbol == symbol]
            pending_count = len(pending_orders)

            if pending_count > 0:
                logging.info(f"📋 {symbol}: Found {pending_count} pending orders - skipping trade")
                for order in pending_orders:
                    logging.info(f"  └─ Order {order.id}: {order.status} - {order.qty} shares")
            return pending_count > 0
        except Exception as e:
            logging.warning(f"⚠️ Failed to check pending orders for {symbol}: {e}")
            # Conservative: if we can't check, assume there might be pending orders
            return True

    def get_portfolio_total_value(self) -> float:
        """Get total portfolio value"""
        try:
            account = self.trading_client.get_account()
            return float(account.portfolio_value)
        except:
            return 100000.0  # Default fallback

    def check_drawdown_protection(self) -> tuple:
        """
        Check if portfolio has exceeded max drawdown threshold.

        Returns:
            (shouldause:_p bool, current_drawdown: float, peak_value: float)
        """
        if not self.enable_drawdown_protection:
            return False, 0.0, self.peak_portfolio_value or 0.0

        try:
            current_value = self.get_portfolio_total_value()

            # Update peak value if current is higher
            if self.peak_portfolio_value is None or current_value > self.peak_portfolio_value:
                self.peak_portfolio_value = current_value
                self.drawdown_paused = False  # Reset pause if we hit new high
                return False, 0.0, current_value

            # Calculate drawdown from peak
            drawdown = (self.peak_portfolio_value - current_value) / self.peak_portfolio_value * 100

            # Check if we should pause
            if drawdown >= self.max_drawdown_pct:
                self.drawdown_paused = True
                logging.warning(f"🛑 MAX DRAWDOWN TRIGGERED: {drawdown:.1f}% (max: {self.max_drawdown_pct}%)")
                logging.warning(f"   Peak: ${self.peak_portfolio_value:,.2f} | Current: ${current_value:,.2f}")
                logging.warning(f"   ⚠️ TRADING PAUSED - Manual resume required")
                return True, drawdown, self.peak_portfolio_value

            return False, drawdown, self.peak_portfolio_value

        except Exception as e:
            logging.debug(f"Error checking drawdown: {e}")
            return False, 0.0, self.peak_portfolio_value or 0.0

    def send_trade_notification(self, trade_type: str, symbol: str, quantity: int,
                                price: float, side: str, analysis: Dict = None) -> bool:
        """
        Send Telegram notification when a trade is executed.

        Returns:
            True if notification sent successfully, False otherwise
        """
        if not self.enable_telegram_notifications:
            return False

        if not self.telegram_chat_id:
            logging.warning("⚠️ Telegram notifications enabled but no chat ID configured")
            return False

        try:
            # Build message
            emoji = "🟢" if side.upper() == "BUY" else "🔴"

            message = f"""
{emoji} *TRADE EXECUTED*

*Side:* {side.upper()}
*Symbol:* {symbol}
*Shares:* {quantity}
*Price:* ${price:,.2f}
*Total:* ${price * quantity:,.2f}
"""

            if analysis and analysis.get('rsi'):
                message += f"""
📊 *Technical:*
• RSI: {analysis.get('rsi', 0):.1f}
• SMA Fast: ${analysis.get('sma_fast', 0):.2f}
• SMA Slow: ${analysis.get('sma_slow', 0):.2f}
• Signal: {analysis.get('signal', 'N/A')}
"""

            message += f"""
💼 *Portfolio:* ${self.get_portfolio_total_value():,.2f}
⏰ {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}
"""

            # Send via Telegram Bot API directly

            bot_token = os.getenv('TELEGRAM_BOT_TOKEN', '')
            if bot_token:
                url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
                data = {
                    'chat_id': self.telegram_chat_id,
                    'text': message,
                    'parse_mode': 'Markdown'
                }
                resp = requests.post(url, json=data, timeout=10)
                if resp.status_code == 200:
                    logging.info(f"📱 Telegram notification sent for {symbol}")
                    return True
                else:
                    logging.warning(f"⚠️ Telegram API error: {resp.text}")
                    return False
            else:
                logging.warning(f"⚠️ Telegram notifications enabled but no bot token")
                return False

        except Exception as e:
            logging.warning(f"⚠️ Failed to send trade notification: {e}")
            return False

    def send_summary_notification(self, loop_count: int, total_trades: int, portfolio_value: float,
                                unrealized_pl: float, positions: int, summary_type: str = "periodic",
                                symbols_analyzed: int = 0) -> bool:
        """
        Send a periodic summary notification via Telegram.

        Args:
            loop_count: Current loop number
            total_trades: Trades executed this session
            portfolio_value: Current portfolio value
            unrealized_pl: Unrealized P&L
            positions: Number of open positions
            summary_type: "periodic" or "session_end"
            symbols_analyzed: Number of symbols analyzed

        Returns:
            True if notification sent successfully, False otherwise
        """
        if not self.enable_telegram_notifications:
            return False

        if not self.telegram_chat_id:
            return False

        try:
            if summary_type == "session_end":
                title = "🔄 SESSION ENDED"
            else:
                title = "📊 BOT SUMMARY"

            # Get portfolio beta
            beta = self.get_portfolio_beta()
            beta_status = "⚠️" if beta > 1.5 else "✅"

            message = f"""
{title}

*Portfolio:* ${portfolio_value:,.2f}
*Unrealized P&L:* ${unrealized_pl:,.2f}
*Positions:* {positions}
*Symbols Analyzed:* {symbols_analyzed}
*Trades:* {total_trades}
*Win Rate:* {self.get_win_rate():.1f}%
*{beta_status} Beta:* {beta:.2f}

⏰ {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}
"""

            # Send via Telegram

            bot_token = os.getenv('TELEGRAM_BOT_TOKEN', '')
            if bot_token:
                url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
                data = {
                    'chat_id': self.telegram_chat_id,
                    'text': message,
                    'parse_mode': 'Markdown'
                }
                resp = requests.post(url, json=data, timeout=10)
                if resp.status_code == 200:
                    logging.info(f"📱 Summary notification sent")
                    return True

            return False

        except Exception as e:
            logging.debug(f"Summary notification error: {e}")
            return False

    def get_win_rate(self) -> float:
        """Get current win rate from trades.

        EXEC-003.1: SUBMITTED != FILLED. Only rows with status='FILLED'
        count as completed trades. SUBMITTED, REJECTED, CANCELED,
        UNKNOWN and NULL rows are excluded so the win rate reflects
        only filled, closed trades.
        """
        try:
            if self.db.is_available():
                trades = self.db.get_all_trades()
                # EXEC-003.1 contract: filter to completed trades only.
                completed = [
                    t for t in trades if t.get('status') == 'FILLED'
                ]
                if completed:
                    winners = sum(1 for t in completed if t.get('pnl', 0) > 0)
                    return (winners / len(completed)) * 100
        except:
            pass
        return 0.0

    def check_daily_loss_limit(self) -> tuple:
        """
        Check if daily loss limit has been exceeded.

        Returns:
            (should_pause: bool, daily_loss_pct: float, starting_value: float)
        """
        if not self.enable_daily_loss_limit:
            return False, 0.0, self.daily_starting_value or 0.0

        try:
            from datetime import datetime, date
            current_date = date.today()
            current_value = self.get_portfolio_total_value()

            # Reset daily tracking if it's a new day
            if self.last_reset_date != current_date:
                self.daily_starting_value = current_value
                self.last_reset_date = current_date
                self.daily_loss_paused = False
                logging.info(f"📅 New day reset - Starting Value: ${current_value:,.2f}")
                return False, 0.0, current_value

            # If we don't have a starting value, set it
            if self.daily_starting_value is None or self.daily_starting_value == 0:
                self.daily_starting_value = current_value
                return False, 0.0, current_value

            # Calculate daily loss/gain percentage
            daily_change = (current_value - self.daily_starting_value) / self.daily_starting_value * 100

            # Only care about losses (negative changes)
            if daily_change < 0:
                daily_loss = abs(daily_change)
                self.daily_loss_pct = daily_loss

                if daily_loss >= self.daily_loss_limit_pct:
                    self.daily_loss_paused = True
                    logging.warning(f"🛑 DAILY LOSS LIMIT TRIGGERED: {daily_loss:.1f}% (max: {self.daily_loss_limit_pct}%)")
                    logging.warning(f"   Starting: ${self.daily_starting_value:,.2f} | Current: ${current_value:,.2f}")
                    logging.warning(f"   ⚠️ TRADING PAUSED FOR TODAY - Resume tomorrow")
                    return True, daily_loss, self.daily_starting_value

                return False, daily_loss, self.daily_starting_value
            else:
                # We're in profit today - reset loss tracking
                self.daily_loss_pct = 0
                return False, 0.0, self.daily_starting_value

        except Exception as e:
            logging.debug(f"Error checking daily loss limit: {e}")
            return False, self.daily_loss_pct, self.daily_starting_value or 0.0

    # ── REBAL-40-50-10: allocation budget + position attribution ─────────────
    # Contracts live in core/allocation_policy.py: foreign swing-runner
    # positions are NEVER sold/resized/counted as own; ownership must be
    # ledger-proven; the cash floor is a hard BUY-side constraint; no
    # entry rules are changed by any of the methods below.

    def _swing_order_prefixes(self) -> Tuple[str, ...]:
        """Configured swing-runner client_order_id prefixes (fail-closed).

        A persisted value equal to a superseded shipped default (the old
        ["sl_short-", "rsi2-"] list) is widened to the current defaults so
        deployments pick up the GAPFADE midcap gf_mid- runner; custom lists
        and malformed values keep the fail-closed behavior.
        """
        return allocation_policy.normalize_swing_order_label_prefixes(
            getattr(self, "swing_order_label_prefixes", None),
            allocation_policy.DEFAULT_SWING_ORDER_LABEL_PREFIXES,
        )

    def get_swing_runner_symbols(self, force_refresh: bool = False) -> set:
        """Symbols currently owned by the EXTERNAL swing runners.

        Evidence: broker order labels (the runners keep resting stop
        orders open, e.g. sl_short-AMD-s-20261102,
        rsi2-AMD-20261103-1-stop-r2 or gf_mid-AAA-sell-20261103-1) plus
        optional runner SQLite DBs
        (swing_runner_db_paths config, opened READ-ONLY). Cached for
        one analysis cycle. Any failure degrades to fewer evidence
        sources and never raises; sell-side safety does NOT depend on
        this method (it depends on ledger-proven ownership), so an
        attribution failure can only make the bot MORE conservative.
        """
        import time as _time
        cached, computed_at = getattr(self, "_swing_symbols_cache", (set(), 0.0))
        ttl = max(60.0, float(getattr(self, "loop_delay_seconds", 300) or 300))
        if not force_refresh and cached and (_time.monotonic() - computed_at) < ttl:
            return cached
        symbols: set = set()
        try:
            orders = list(self.trading_client.get_orders())
            symbols |= allocation_policy.swing_symbols_from_orders(
                orders, self._swing_order_prefixes()
            )
        except Exception as e:
            logging.warning(
                f"⚠️ Allocation: could not read orders for swing attribution: {e}"
            )
        for db_path in allocation_policy.parse_json_list(
            getattr(self, "swing_runner_db_paths", "[]"), ()
        ):
            symbols |= allocation_policy.swing_symbols_from_runner_db(db_path)
        if symbols:
            logging.info(
                f"🧷 Swing-runner positions (never sold/resized/counted by this bot): "
                f"{sorted(symbols)}"
            )
        self._swing_symbols_cache = (symbols, _time.monotonic())
        return symbols

    def _ledger_own_net_qty(self, force_refresh: bool = False) -> Dict[str, float]:
        """Net confirmed qty per symbol from THIS bot's own trades ledger.

        Cached for 60s; failures return {} (nothing is provably own —
        fail-closed: the bot then manages no positions rather than
        guessing).
        """
        import time as _time
        cached, computed_at = getattr(self, "_own_net_cache", ({}, 0.0))
        if not force_refresh and cached and (_time.monotonic() - computed_at) < 60.0:
            return cached
        net: Dict[str, float] = {}
        try:
            if self.db and self.db.is_available():
                rows = self.db.get_all_trades(limit=10_000_000)
                net = allocation_policy.own_net_qty_from_ledger_rows(rows)
        except Exception as e:
            logging.warning(
                f"⚠️ Allocation: ledger read failed ({e}); no position is provably own"
            )
            net = {}
        self._own_net_cache = (net, _time.monotonic())
        return net

    def _is_foreign_or_unproven_position(self, symbol: str) -> bool:
        """True when the bot must NOT manage this broker position.

        Swing-runner owned (label/DB evidence) OR not provably own via
        the bot's own ledger — either way: never sell, never resize,
        never stop-loss, never count as own.
        """
        sym = str(symbol).upper()
        if sym in self.get_swing_runner_symbols():
            return True
        return self._ledger_own_net_qty().get(sym, 0.0) <= 0

    def _proven_own_qty(self, symbol: str) -> float:
        """Ledger-proven own quantity for SYMBOL (0.0 when unprovable).

        Fail-closed: a failed ledger read proves NOTHING, so a caller must
        refuse to sell rather than guess an order size.
        """
        try:
            return float(
                self._ledger_own_net_qty().get(str(symbol).upper(), 0.0) or 0.0
            )
        except Exception as e:
            logging.warning(
                f"⚠️ Allocation: ownership read failed ({e}); "
                f"no quantity is provably own for {symbol}"
            )
            return 0.0

    def _sell_qty_cap(self, symbol: str, broker_qty) -> int:
        """Max sellable quantity for SYMBOL: min(broker_qty, own_qty).

        The broker position may include shares owned by another sleeve (the
        swing runners share this same paper account), so the raw broker
        quantity is NEVER a safe order size on its own. Returns 0 when the
        ledger-proven own quantity cannot be established — the caller
        must then REFUSE the SELL (fail closed).
        """
        try:
            broker = int(abs(float(broker_qty)))
        except (TypeError, ValueError):
            return 0
        own = self._proven_own_qty(symbol)
        if broker <= 0 or own <= 0:
            return 0
        return int(min(broker, int(own)))

    def _broker_position_qty(self, symbol: str) -> float:
        """Broker position quantity for SYMBOL (0.0 when unknown).

        Symbol comparison is CASE-INSENSITIVE. The broker may report a
        position symbol with different casing than the caller (e.g. the
        broker returns 'Aaa' while the ledger/caller uses 'AAA'). A
        case-sensitive comparison silently reported 0.0 for a position
        that actually existed, which the fail-closed SELL path then read
        as "broker bound unavailable" and refused a legitimate SELL.
        """
        try:
            wanted = str(symbol or "").strip().upper()
            for p in self.trading_client.get_all_positions():
                p_symbol = str(getattr(p, "symbol", "") or "").strip().upper()
                if p_symbol and p_symbol == wanted:
                    return float(getattr(p, "qty", 0.0) or 0.0)
        except Exception as e:
            logging.warning(
                f"⚠️ Allocation: could not read positions for "
                f"{symbol}: {e}"
            )
        return 0.0

    def get_sleeve_cash_qty(self) -> dict:
        """Quantities a swing sleeve proves it holds as CASH (GFCASH-BIL).

        Evidence is the sleeve runner's own read-only state file (written
        after each fill reconcile), NOT open orders: a filled BIL MOO has
        no resting order left, so order labels go silent exactly when the
        position exists. A missing/unreadable file, or a symbol outside
        :data:`allocation_policy.SLEEVE_SAFE_SYMBOLS`, yields nothing --
        the main bot is then identical to main (BIL stays unattributed,
        untouchable and budget-counted). Attribution is further capped at
        the broker qty in :func:`classify_positions`.

        Staleness (GFCASH-BIL): the file must carry a ``day`` (trading
        date) no older than 5 calendar days; a missing or stale ``day``
        is treated as no file (0 sleeve BIL), which neutralizes the last
        value left behind after the flag is turned off.
        """
        try:
            qty, status = allocation_policy.read_sleeve_cash_state_with_status()
        except Exception as e:
            self._warn_sleeve_state_once(
                f"⚠️ Allocation: sleeve attribution skipped ({e})")
            return {}
        # GFCASH-BIL-LOGFIX: no file is the NORMAL flag-OFF state, so it is
        # silent; only an existing-but-corrupt file warns, once per process.
        if status == allocation_policy.SLEEVE_STATE_CORRUPT:
            self._warn_sleeve_state_once(
                "⚠️ Allocation: sleeve cash state unreadable "
                f"({allocation_policy.sleeve_cash_state_path()}); "
                "treating as no sleeve evidence")
        return qty

    def _warn_sleeve_state_once(self, message: str) -> None:
        """Rate-limit the (rare) sleeve-state warning to once per process."""
        if getattr(SmartTradingBot, "_sleeve_state_warning_emitted", False):
            return
        SmartTradingBot._sleeve_state_warning_emitted = True
        logging.warning(message)

    def get_position_ownership(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Classify every broker position: own / swing / unattributed / sleeve."""
        swing_symbols = self.get_swing_runner_symbols(force_refresh=force_refresh)
        own_net = self._ledger_own_net_qty(force_refresh=force_refresh)
        try:
            positions = list(self.trading_client.get_all_positions())
        except Exception as e:
            logging.warning(f"⚠️ Allocation: could not read positions: {e}")
            return {"by_symbol": {}, "own_mv": 0.0, "swing_mv": 0.0,
                    "unattributed_mv": 0.0, "sleeve_mv": 0.0,
                    "long_term_book_mv": 0.0}
        sleeve_qty = self.get_sleeve_cash_qty()
        return allocation_policy.classify_positions(
            positions, own_net, swing_symbols, sleeve_qty=sleeve_qty)

    def get_allocation_budget_view(self) -> Optional[Dict[str, Any]]:
        """Snapshot of the REBAL-40-50-10 budget math (read-only).

        Returns None when the account cannot be read; BUY callers must
        treat that as fail-closed (block), never fall back to a
        fabricated equity.
        """
        try:
            account = self.trading_client.get_account()
            equity = float(account.portfolio_value)
            cash = float(account.cash)
        except Exception as e:
            logging.warning(
                f"⚠️ Allocation: account read failed ({e}); budget view unavailable"
            )
            return None
        ownership = self.get_position_ownership()
        book_mv = ownership.get("long_term_book_mv", 0.0)
        budget = allocation_policy.long_term_budget(equity, self.long_term_budget_pct)
        floor = allocation_policy.cash_floor_amount(equity, self.cash_floor_pct)
        room = allocation_policy.budget_room(
            equity, self.long_term_budget_pct, book_mv
        )
        return {
            "equity": equity,
            "cash": cash,
            "budget_pct": float(self.long_term_budget_pct),
            "cash_floor_pct": float(self.cash_floor_pct),
            "long_term_budget": budget,
            "cash_floor": floor,
            "long_term_book_mv": book_mv,
            "own_mv": ownership.get("own_mv", 0.0),
            "swing_mv": ownership.get("swing_mv", 0.0),
            "unattributed_mv": ownership.get("unattributed_mv", 0.0),
            "budget_room": room,
            "max_buy_cost": allocation_policy.max_buy_cost(
                cash, equity, self.cash_floor_pct, room
            ),
            "by_symbol": ownership.get("by_symbol", {}),
        }

    def calculate_position_size(self, symbol: str, signal_strength: str, price: float, portfolio_value: float) -> int:
        """
        Calculate position size using ATR-based volatility sizing.

        ATR-based sizing normalizes risk across different stocks:
        - High volatility stocks get smaller positions
        - Low volatility stocks get larger positions
        - All positions risk the same percentage of portfolio
        """

        # Get ATR for volatility calculation
        atr_pct = None
        try:
            df = self.get_market_data(symbol)
            if df is not None and len(df) >= 14:
                df = self.calculate_indicators(df)
                atr_pct = df['ATR_pct'].iloc[-1]
        except Exception as e:
            logging.debug(f"Could not get ATR for {symbol}: {e}")

        if self.enable_atr_sizing and atr_pct and atr_pct > 0:
            # ATR-based sizing: risk same % on each trade regardless of volatility
            # Position size = (Risk Amount / ATR%) * (1 / Price)
            risk_amount = portfolio_value * self.risk_per_trade

            # Calculate quantity based on ATR risk
            # If stock moves ATR% against us, we lose risk_per_trade %
            quantity = int(risk_amount / (price * (atr_pct / 100)))

            logging.debug(f"📊 {symbol} ATR: {atr_pct:.2f}% → Quantity: {quantity} (risk: {self.risk_per_trade*100:.1f}%)")
        else:
            # Fallback: use signal strength allocation if ATR unavailable
            allocation_map = {
                'AI_ENHANCED': 0.025,    # 2.5% for AI enhanced signals
                'STRONG': 0.02,          # 2.0% for strong signals
                'MEDIUM': 0.015,         # 1.5% for medium signals
                'WEAK': 0.01,            # 1.0% for weak signals
                'CONFLICTED': 0.005      # 0.5% for conflicted signals
            }

            base_allocation = allocation_map.get(signal_strength, 0.01)
            target_value = portfolio_value * base_allocation
            quantity = int(target_value / price)
            logging.debug(f"📊 {symbol} Fallback sizing → Quantity: {quantity} (allocation: {base_allocation*100:.1f}%)")

        # Minimum and maximum constraints
        min_quantity = 1
        max_quantity = int(portfolio_value * self.max_position_pct / price)  # Max X% of portfolio
        quantity = max(min_quantity, min(quantity, max_quantity))

        # VIX volatility regime: reduce position size in HIGH / EXTREME vol environments
        try:
            vix_info = self.get_vix_regime()
            if vix_info.get('should_reduce_sizing'):
                vix_mult = vix_info.get('size_multiplier', 1.0)
                quantity = max(min_quantity, int(quantity * vix_mult))
                logging.debug(
                    f"VIX={vix_info['vix_level']} ({vix_info['regime']}): "
                    f"Reduced {symbol} size by {(1 - vix_mult) * 100:.0f}%"
                )
        except Exception:
            pass

        # Apply per-symbol size multiplier from adaptive learning
        if hasattr(self, '_symbol_size_multipliers') and symbol in self._symbol_size_multipliers:
            multiplier = self._symbol_size_multipliers[symbol]
            quantity = max(min_quantity, int(quantity * multiplier))
            logging.debug(f"Applied learned size multiplier {multiplier:.2f}x for {symbol}")

        return quantity

    def check_position_limits(self, symbol: str, new_quantity: int, price: float, portfolio_value: float) -> tuple:
        """Check if adding position would exceed concentration limits"""
        current_value = self.get_current_position_value(symbol)
        new_trade_value = new_quantity * price
        total_position_value = current_value + new_trade_value

        # Calculate percentage of portfolio this position would represent
        position_percentage = (total_position_value / portfolio_value) * 100

        # Set maximum position size per ticker (e.g., 10% of portfolio)
        max_position_percentage = 10.0

        if position_percentage > max_position_percentage:
            # Calculate maximum allowed additional quantity
            max_total_value = portfolio_value * (max_position_percentage / 100)
            max_additional_value = max_total_value - current_value
            max_additional_quantity = int(max_additional_value / price) if max_additional_value > 0 else 0

            return False, max_additional_quantity, position_percentage

        return True, new_quantity, position_percentage

    def is_in_cooldown(self, symbol: str, cooldown_minutes: int = 30) -> bool:
        """Check if a symbol is in cooldown period to prevent excessive repeat trades (using database if available)"""
        # Try database first
        if self.db.is_available():
            last_trade_time = self.db.get_trade_cooldown(symbol)
            if last_trade_time is None:
                return False
            cooldown_period = timedelta(minutes=cooldown_minutes)
            return datetime.utcnow() - last_trade_time.replace(tzinfo=None) < cooldown_period

        # Fallback to in-memory
        if symbol not in self.recent_trades:
            return False

        last_trade_time = self.recent_trades[symbol]
        cooldown_period = timedelta(minutes=cooldown_minutes)

        return datetime.now() - last_trade_time < cooldown_period

    def is_position_sell_in_cooldown(self, symbol: str, cooldown_minutes: int = 30) -> bool:
        """Check if a position's sell analysis is in cooldown period (using database if available)"""
        # Try database first
        if self.db.is_available():
            last_analysis_time = self.db.get_position_sell_cooldown(symbol)
            if last_analysis_time is None:
                return False
            cooldown_period = timedelta(minutes=cooldown_minutes)
            return datetime.utcnow() - last_analysis_time.replace(tzinfo=None) < cooldown_period

        # Fallback to in-memory
        if symbol not in self.position_sell_analysis_times:
            return False

        last_analysis_time = self.position_sell_analysis_times[symbol]
        cooldown_period = timedelta(minutes=cooldown_minutes)
        return datetime.now() - last_analysis_time < cooldown_period

    def is_in_research_cooldown(self, symbol: str, cooldown_minutes: int = 15) -> bool:
        """Check if a symbol is in research cooldown period (using database if available)"""
        # Try database first
        if self.db.is_available():
            last_research_time = self.db.get_research_cooldown(symbol)
            if last_research_time is None:
                return False
            cooldown_period = timedelta(minutes=cooldown_minutes)
            return datetime.utcnow() - last_research_time.replace(tzinfo=None) < cooldown_period

        # Fallback to in-memory
        if symbol not in self.research_times:
            return False

        last_research_time = self.research_times[symbol]
        cooldown_period = timedelta(minutes=cooldown_minutes)

        return datetime.now() - last_research_time < cooldown_period

    def filter_tickers_by_cooldown(self, tickers: List[str], cooldown_minutes: int = 15) -> List[str]:
        """Filter out tickers that are in research cooldown period"""
        filtered_tickers = []
        skipped_count = 0

        for ticker in tickers:
            if not self.is_in_research_cooldown(ticker, cooldown_minutes):
                filtered_tickers.append(ticker)
            else:
                skipped_count += 1

        if skipped_count > 0:
            logging.info(f"⏰ Filtered out {skipped_count} tickers in {cooldown_minutes}-minute research cooldown")

        return filtered_tickers

    def get_recently_researched_tickers(self, cooldown_minutes: int = 15) -> List[str]:
        """Get list of tickers researched within the cooldown period (from database if available)"""
        recently_researched = []
        cutoff_time = datetime.utcnow() - timedelta(minutes=cooldown_minutes)

        # Try to get from database first
        if self.db.is_available():
            try:
                headers = {
                    "apikey": self.db.api_key,
                    "Authorization": f"Bearer {self.db.api_key}",
                    "Content-Type": "application/json"
                }

                # Query all research cooldowns within the time window
                cutoff_iso = cutoff_time.isoformat()
                print(f"   🔍 Querying database for tickers researched after {cutoff_time.strftime('%H:%M:%S')} UTC...")

                response = requests.get(
                    f"{self.db.rest_url}/research_cooldowns?last_research_time=gte.{cutoff_iso}&select=symbol",
                    headers=headers,
                    timeout=5
                )

                if response.status_code == 200:
                    data = response.json()
                    recently_researched = [item['symbol'] for item in data]
                    print(f"   📊 Database returned {len(recently_researched)} tickers in cooldown period")
                    logging.debug(f"Retrieved {len(recently_researched)} recently researched tickers from database")
                    return recently_researched
                else:
                    print(f"   ⚠️  Database query failed with status {response.status_code}, using memory fallback")
                    logging.debug(f"Failed to query research cooldowns from database: {response.status_code}")
            except Exception as e:
                print(f"   ⚠️  Database error: {str(e)[:50]}, using memory fallback")
                logging.debug(f"Error querying research cooldowns from database: {e}")
        else:
            print(f"   i️  Database not available, checking in-memory cooldowns only")

        # Fallback to in-memory if database unavailable
        if not hasattr(self, 'research_times'):
            return []

        cutoff_time_local = datetime.now() - timedelta(minutes=cooldown_minutes)
        for ticker, research_time in self.research_times.items():
            if research_time > cutoff_time_local:
                recently_researched.append(ticker)

        if recently_researched:
            print(f"   📝 Found {len(recently_researched)} tickers in memory cooldown")

        return recently_researched

    def mark_position_sell_analysis(self, symbol: str):
        """Mark that we've analyzed this position for selling (using database if available)"""
        analysis_time = datetime.now()

        # Store in database if available
        if self.db.is_available():
            success = self.db.set_position_sell_cooldown(symbol, analysis_time)
            if success:
                logging.debug(f"✅ Stored position sell cooldown for {symbol} in database")
            else:
                logging.debug(f"⚠️ Failed to store position sell cooldown for {symbol}, using memory")
                # Fallback to memory
                self.position_sell_analysis_times[symbol] = analysis_time
        else:
            # Use in-memory storage
            self.position_sell_analysis_times[symbol] = analysis_time

    def mark_recent_trade(self, symbol: str, trade_type: str = None):
        """Mark a symbol as recently traded (using database if available)"""
        from datetime import datetime
        trade_time = datetime.now()

        # Store in database if available
        if self.db.is_available():
            success = self.db.set_trade_cooldown(symbol, trade_time, trade_type)
            if success:
                logging.debug(f"✅ Stored trade cooldown for {symbol} in database")
            else:
                logging.debug(f"⚠️ Failed to store trade cooldown for {symbol}, using memory")
                # Fallback to memory
                self.recent_trades[symbol] = trade_time
                self.trade_times[symbol] = trade_time
        else:
            # Use in-memory storage
            self.recent_trades[symbol] = trade_time
            self.trade_times[symbol] = trade_time

    def mark_recent_research(self, symbol: str):
        """Mark a symbol as recently researched for ticker variety (using database if available)"""
        from datetime import datetime
        research_time = datetime.utcnow()  # Use UTC to match database timestamps

        logging.debug(f"   🔖 Marking {symbol} as researched ({research_time.strftime('%H:%M:%S')} UTC)")

        # Store in database if available
        if self.db.is_available():
            success = self.db.set_research_cooldown(symbol, research_time)
            if success:
                logging.debug(f"✅ Stored research cooldown for {symbol} in database")
            else:
                print(f"   ⚠️  Failed to store {symbol} cooldown in database")
                logging.debug(f"⚠️ Failed to store research cooldown for {symbol}, using memory")
                # Fallback to memory
                self.research_times[symbol] = research_time
        else:
            # Use in-memory storage
            self.research_times[symbol] = research_time

        # NOBUY-FIX-001 FIX 4: gate cleanup on a real write counter and a
        # wall-clock floor, not on len(self.research_times) (which is empty
        # whenever the DB is the cooldown store, so 0 % 100 == 0 fired on
        # every symbol call).
        self._maybe_cleanup_cooldowns()

    def _cooldown_cleanup_due(self, now: Optional[datetime] = None) -> bool:
        """True when the write counter or the hour floor says cleanup is due."""
        if self._research_writes_since_cleanup < self.cooldown_cleanup_interval_writes:
            # Also allow a time-based run so a low-traffic day still cleans.
            last = self._last_cooldown_cleanup_at
            if last is None or self._research_writes_since_cleanup <= 0:
                return False
            now = now or datetime.now()
            return (now - last).total_seconds() >= self.cooldown_cleanup_interval_seconds
        return True

    def _maybe_cleanup_cooldowns(self) -> None:
        """Run cooldown cleanup at most once per 100 writes or per hour."""
        self._research_writes_since_cleanup += 1
        if not self._cooldown_cleanup_due():
            return
        self._research_writes_since_cleanup = 0
        self._last_cooldown_cleanup_at = datetime.now()
        if self.db.is_available():
            # Clean up database entries older than 7 days. INFO only when
            # rows were actually deleted (see cleanup_old_cooldowns).
            self.db.cleanup_old_cooldowns(days_old=7)
        else:
            # Clean up in-memory entries older than 24 hours
            cutoff_time = datetime.now() - timedelta(hours=24)
            old_entries = [k for k, v in self.research_times.items() if v < cutoff_time]
            for old_symbol in old_entries:
                del self.research_times[old_symbol]
            if old_entries:
                logging.info(f"🧹 Cleaned up {len(old_entries)} old research entries (>24h)")
            else:
                logging.debug("Research cooldown cleanup ran; nothing to delete")

    def _get_fresh_ticker_list(self, target_count: int = 30) -> List[str]:
        """Generate a fresh list of tickers excluding cooldown, orders, and portfolio positions"""
        try:
            # Get all available symbols
            all_symbols = self.get_all_us_symbols()
            if not all_symbols:
                logging.error("❌ No symbols available from API")
                return []

            # Get exclusion lists
            recently_researched = self.get_recently_researched_tickers(cooldown_minutes=240)

            # Get current portfolio positions
            portfolio_symbols = set()
            try:
                positions = self.trading_client.get_all_positions()
                portfolio_symbols = {p.symbol for p in positions if float(p.qty) > 0}
            except Exception as e:
                logging.debug(f"Could not get portfolio positions: {e}")

            # Get symbols with pending orders
            pending_order_symbols = set()
            try:
                orders = list(self.trading_client.get_orders())
                open_statuses = {
                    OrderStatus.NEW, OrderStatus.ACCEPTED, OrderStatus.PENDING_NEW,
                    OrderStatus.PARTIALLY_FILLED, OrderStatus.PENDING_CANCEL,
                    OrderStatus.PENDING_REPLACE, OrderStatus.PENDING_REVIEW
                }
                pending_order_symbols = {order.symbol for order in orders if order.status in open_statuses}
            except Exception as e:
                logging.debug(f"Could not get pending orders: {e}")

            # Create exclusion set
            excluded_symbols = set(recently_researched) | portfolio_symbols | pending_order_symbols

            # Filter symbols
            fresh_symbols = [symbol for symbol in all_symbols if symbol not in excluded_symbols]

            # Prioritize quality symbols (large caps, well-known tickers)
            quality_symbols = [
                # Mega caps
                'AAPL', 'MSFT', 'GOOGL', 'GOOG', 'AMZN', 'NVDA', 'TSLA', 'META', 'BRK.A', 'BRK.B',
                # Large cap tech
                'NFLX', 'ADBE', 'CRM', 'ORCL', 'CSCO', 'INTC', 'AMD', 'QCOM', 'AVGO', 'TXN',
                # Financials
                'JPM', 'BAC', 'WFC', 'GS', 'MS', 'C', 'AXP', 'V', 'MA', 'PYPL',
                # Healthcare
                'JNJ', 'PFE', 'MRK', 'ABT', 'TMO', 'UNH', 'CVS', 'ABBV', 'BMY', 'LLY',
                # Consumer
                'PG', 'KO', 'PEP', 'WMT', 'HD', 'MCD', 'SBUX', 'NKE', 'DIS', 'COST',
                # Industrials
                'BA', 'CAT', 'GE', 'MMM', 'HON', 'UPS', 'RTX', 'LMT', 'NOC', 'GD',
                # Energy
                'XOM', 'CVX', 'COP', 'EOG', 'SLB', 'MPC', 'VLO', 'PSX', 'OXY', 'WMB',
                # REITs
                'AMT', 'CCI', 'EQIX', 'PLD', 'PSA', 'WELL', 'VTR', 'ARE', 'DLR', 'IRM',
                # ETFs
                'SPY', 'QQQ', 'IWM', 'VTI', 'VOO', 'VEA', 'VWO', 'BND', 'AGG', 'GLD'
            ]

            # Filter quality symbols and add to front of list
            available_quality = [symbol for symbol in quality_symbols if symbol in fresh_symbols]
            remaining_fresh = [symbol for symbol in fresh_symbols if symbol not in quality_symbols]

            # Combine: quality first, then random selection from remaining
            final_list = available_quality[:target_count//2]  # Use half target for quality
            if len(final_list) < target_count:
                remaining_needed = target_count - len(final_list)
                # Add random selection from remaining symbols
                import random
                if len(remaining_fresh) > remaining_needed:
                    final_list.extend(random.sample(remaining_fresh, remaining_needed))
                else:
                    final_list.extend(remaining_fresh)

            logging.info(f"🔄 Generated fresh ticker list:")
            logging.info(f"   📊 Total symbols available: {len(all_symbols)}")
            logging.info(f"   ⏰ Recently researched (excluded): {len(recently_researched)}")
            logging.info(f"   💼 Portfolio positions (excluded): {len(portfolio_symbols)}")
            logging.info(f"   📋 Pending orders (excluded): {len(pending_order_symbols)}")
            logging.info(f"   ✅ Fresh symbols available: {len(fresh_symbols)}")
            logging.info(f"   🎯 Selected for analysis: {len(final_list)}")

            return final_list[:target_count]

        except Exception as e:
            logging.error(f"❌ Failed to generate fresh ticker list: {e}")
            # Fallback to basic list
            basic_fallback = ['SPY', 'QQQ', 'IWM', 'VTI', 'VOO', 'AAPL', 'MSFT', 'GOOGL', 'AMZN', 'NVDA']
            return basic_fallback

    def _get_safe_timestamp(self, timestamp):
        """Safely convert timestamp to ISO format"""
        if timestamp is None:
            return datetime.now(timezone.utc).isoformat()

        try:
            if isinstance(timestamp, str):
                # Handle various string formats
                return datetime.fromisoformat(str(timestamp).replace('Z', '+00:00')).isoformat()
            elif hasattr(timestamp, 'isoformat'):
                # Handle datetime objects
                return timestamp.isoformat()
            else:
                # Fallback to current time
                return datetime.now(timezone.utc).isoformat()
        except Exception:
            # If all else fails, use current time
            return datetime.now(timezone.utc).isoformat()

    def get_sector_allocation(self, use_cache: bool = True) -> dict:
        """
        Calculate current sector allocation percentages.
        Uses only hardcoded map for performance - doesn't do Yahoo lookups.

        Args:
            use_cache: If True, uses cached allocation if available (for performance)

        Returns:
            dict of {sector_etf: percentage_of_portfolio}
        """
        # Use cached allocation if available
        if use_cache and hasattr(self, '_sector_allocation_cache') and self._sector_allocation_cache is not None:
            return self._sector_allocation_cache

        try:
            positions = self.trading_client.get_all_positions()
            portfolio_value = self.get_portfolio_total_value()

            if portfolio_value <= 0:
                return {}

            sector_values = {}

            for position in positions:
                symbol = position.symbol
                market_value = abs(float(position.market_value))

                # Use ONLY hardcoded map for allocation (fast, no API calls)
                sector = self.stock_sector_map.get(symbol)
                if sector:
                    sector_values[sector] = sector_values.get(sector, 0) + market_value

            # Cache the result
            self._sector_allocation_cache = {sector: value / portfolio_value for sector, value in sector_values.items()}
            return self._sector_allocation_cache

        except Exception as e:
            logging.debug(f"Error calculating sector allocation: {e}")
            return {}

    def get_sector_for_symbol(self, symbol: str) -> str:
        """
        Get sector ETF for a symbol, using hardcoded map first, then Yahoo Finance.

        Returns:
            Sector ETF code (XLK, XLF, etc.) or None if unavailable
        """
        # First check hardcoded map
        sector = self.stock_sector_map.get(symbol)
        if sector:
            return sector

        # Check cache
        if symbol in self._sector_cache:
            return self._sector_cache[symbol]

        # Try Yahoo Finance for unmapped stocks (with timeout)
        try:

            # Create a timer to timeout the Yahoo lookup
            result = {'sector': None}

            def lookup():
                try:
                    ticker = yf.Ticker(symbol)
                    info = ticker.info
                    result['sector'] = info.get('sector')
                except:
                    pass

            t = Timer(3.0, lookup)  # 3 second timeout
            t.start()
            t.join()

            yahoo_sector = result['sector']

            if yahoo_sector:
                # Map Yahoo sector name to our ETF
                sector = self.yahoo_sector_to_etf.get(yahoo_sector)
                if sector:
                    self._sector_cache[symbol] = sector
                    logging.debug(f"📊 {symbol}: Mapped via Yahoo Finance -> {yahoo_sector} -> {sector}")
                    return sector

        except Exception as e:
            logging.debug(f"Failed to get sector from Yahoo Finance for {symbol}: {e}")

        # Cache the negative result too
        self._sector_cache[symbol] = None
        return None

    def invalidate_sector_cache(self):
        """Clear sector allocation cache after a trade."""
        self._sector_allocation_cache = None

    def check_sector_concentration(self, symbol: str, position_size_dollars: float) -> tuple:
        """
        Check if adding this position would exceed sector concentration limit.

        Args:
            symbol: Stock symbol to check
            position_size_dollars: Dollar value of new position

        Returns:
            (passes: bool, current_pct: float, projected_pct: float, reason: str)
        """
        try:
            portfolio_value = self.get_portfolio_total_value()
            if portfolio_value <= 0:
                return (True, 0, 0, "No portfolio value")

            # Get sector for this symbol (uses hardcoded map first, then Yahoo Finance)
            sector = self.get_sector_for_symbol(symbol)
            if not sector:
                return (True, 0, 0, "Unknown sector - allowing")

            # Get current sector allocation
            sector_alloc = self.get_sector_allocation()
            current_pct = sector_alloc.get(sector, 0)

            # Calculate projected allocation
            projected_value = position_size_dollars
            projected_pct = (projected_value / portfolio_value) + current_pct

            # Check against limit
            if projected_pct > self.max_sector_concentration:
                return (False, current_pct * 100, projected_pct * 100,
                        f"Sector {self.SECTOR_ETFS.get(sector, sector)} at {current_pct*100:.1f}% → would be {projected_pct*100:.1f}% (limit: {self.max_sector_concentration*100:.0f}%)")

            return (True, current_pct * 100, projected_pct * 100, "Passes concentration check")

        except Exception as e:
            logging.debug(f"Sector concentration check failed: {e}")
            return (True, 0, 0, "Check failed - allowing")

    def check_correlation_risk(self, symbol: str) -> tuple:
        """
        Check correlation with existing positions.

        Returns:
            (passes: bool, max_correlation: float, correlated_symbols: list, reason: str)
        """
        try:
            # Get historical data for the candidate symbol
            df_candidate = self.get_market_data(symbol)
            if df_candidate is None or len(df_candidate) < 30:
                return (True, 0, [], "Insufficient data for correlation check")

            # Get recent returns
            candidate_returns = df_candidate['close'].pct_change().dropna().tail(30)

            # Get existing positions
            positions = self.trading_client.get_all_positions()

            max_corr = 0
            correlated = []

            for position in positions:
                pos_symbol = position.symbol
                if pos_symbol == symbol:
                    continue

                # Skip if too small
                if abs(float(position.market_value)) < 1000:
                    continue

                # Get historical data for existing position
                df_pos = self.get_market_data(pos_symbol)
                if df_pos is None or len(df_pos) < 30:
                    continue

                pos_returns = df_pos['close'].pct_change().dropna().tail(30)

                # Align the series
                if len(candidate_returns) != len(pos_returns):
                    continue

                # Calculate correlation
                corr = candidate_returns.corr(pos_returns)

                if pd.notna(corr) and abs(corr) > max_corr:
                    max_corr = abs(corr)
                    if max_corr > self.max_correlation:
                        correlated.append((pos_symbol, corr))

            if max_corr > self.max_correlation:
                corr_str = ", ".join([f"{s}({c:.2f})" for s, c in correlated[:3]])
                return (False, max_corr, correlated,
                        f"High correlation with {corr_str} (max: {max_corr:.2f} > {self.max_correlation})")

            return (True, max_corr, [], f"Correlation check passed (max: {max_corr:.2f})")

        except Exception as e:
            logging.debug(f"Correlation check failed: {e}")
            return (True, 0, [], "Check failed - allowing")

    def get_portfolio_beta(self) -> float:
        """
        Calculate portfolio beta relative to SPY.

        Returns:
            Portfolio beta (weighted by position size)
        """
        # Use cached value if available
        if self._portfolio_beta_cache is not None:
            return self._portfolio_beta_cache

        try:
            # Get SPY data
            df_spy = self.get_market_data('SPY')
            if df_spy is None or len(df_spy) < 30:
                return 1.0  # Default to beta 1 if no data

            spy_returns = df_spy['close'].pct_change().dropna().tail(30)

            # Get positions
            positions = self.trading_client.get_all_positions()
            portfolio_value = self.get_portfolio_total_value()

            if portfolio_value <= 0:
                return 1.0

            weighted_beta = 0

            for position in positions:
                symbol = position.symbol
                market_value = abs(float(position.market_value))
                weight = market_value / portfolio_value

                # Get stock data
                df_stock = self.get_market_data(symbol)
                if df_stock is None or len(df_stock) < 30:
                    continue

                stock_returns = df_stock['close'].pct_change().dropna().tail(30)

                # Align with SPY returns
                if len(stock_returns) != len(spy_returns):
                    continue

                # Calculate beta (covariance / variance)
                covariance = stock_returns.cov(spy_returns)
                spy_variance = spy_returns.var()

                if spy_variance > 0:
                    beta = covariance / spy_variance
                    if pd.notna(beta):
                        weighted_beta += weight * beta

            self._portfolio_beta_cache = weighted_beta
            return weighted_beta

        except Exception as e:
            logging.debug(f"Portfolio beta calculation failed: {e}")
            return 1.0

    def check_beta_exposure(self) -> tuple:
        """
        Check if portfolio beta exceeds limit.

        Returns:
            (passes: bool, current_beta: float, reason: str)
        """
        portfolio_beta = self.get_portfolio_beta()

        if portfolio_beta > self.max_portfolio_beta:
            return (False, portfolio_beta,
                    f"Portfolio beta {portfolio_beta:.2f} exceeds limit {self.max_portfolio_beta}")

        return (True, portfolio_beta, f"Portfolio beta {portfolio_beta:.2f} within limits")

    def get_regime_classifier(self):
        """Get or create the market regime classifier."""
        if self._regime_classifier is None:
            from src.analysis.market_regime import MarketRegimeClassifier
            self._regime_classifier = MarketRegimeClassifier(
                db=self.db,
                regime_symbol=self.regime_symbol,
                adx_period=self.adx_period,
                trend_threshold=self.trend_threshold,
                range_threshold=self.range_threshold
            )
        return self._regime_classifier

    def get_current_market_regime(self, force_refresh: bool = False) -> Dict:
        """
        Get current market regime.

        Returns:
            Dict with regime, adx, plus_di, minus_di, etc.
        """
        if self._forced_regime:
            # Return forced regime for testing
            classifier = self.get_regime_classifier()
            mods = classifier.get_strategy_modifiers(self._forced_regime)
            return {
                'regime': self._forced_regime,
                'adx': 0,
                'plus_di': 0,
                'minus_di': 0,
                'symbol': self.regime_symbol,
                'timestamp': datetime.now(timezone.utc),
                'modifiers': mods,
                'forced': True
            }

        if not self.enable_regime_filter:
            # Return neutral if disabled
            return {
                'regime': 'TRANSITIONING',
                'adx': 22,  # Middle value
                'plus_di': 0,
                'minus_di': 0,
                'symbol': self.regime_symbol,
                'timestamp': datetime.now(timezone.utc),
                'modifiers': {
                    'rsi_buy_threshold': 30,
                    'rsi_sell_threshold': 70,
                    'position_size_multiplier': 1.0,
                    'stop_loss_multiplier': 1.0
                }
            }

        classifier = self.get_regime_classifier()
        result = classifier.calculate_current_regime()
        result['modifiers'] = classifier.get_strategy_modifiers(result['regime'])
        self._current_regime = result
        return result

    def execute_trade(self, analysis: Dict) -> bool:
        """Execute trade based on analysis with comprehensive position and risk management.

        OBS-001 Phase A: this function records the ACTUAL check sequence
        into the OBS-001 trace collector via _obs_001_trace_record(...)
        at the EXACT location of each real check. The trace is a passive
        observation of the existing trading path; it does NOT alter
        short-circuit behavior, check ordering, check count, or the
        values used by the actual decision. Checks that the real code
        short-circuits past are recorded by _obs_001_finalize_attempt
        AFTER this function returns — those records carry applied=False
        and reason="NOT RUN: real execute_trade short-circuited ..."
        """
        try:
            symbol = analysis['symbol']
            signal = analysis['signal']
            price = analysis['price']
            signal_strength = analysis.get('signal_strength', 'WEAK')

            if signal not in {'BUY', 'SELL'}:
                logging.info(f"🚫 Cannot execute {symbol}: Unsupported signal {signal!r}")
                # OBS-001: record the unsupported-signal gate failure at
                # this exact point. The check WAS performed and
                # rejected the input; applied=True / passed=False so
                # the test sees the actual check (not a NOT RUN slot).
                _obs_001_trace_record(
                    "margin_check",
                    applied=True,
                    passed=False,
                    reason=f"Signal {signal!r} not in {{'BUY','SELL'}} — execute_trade returned immediately",
                )
                return False

            # STRICT: Block all trades if using margin (cash negative)
            try:
                account = self.trading_client.get_account()
                cash = float(account.cash)
                # OBS-001: record actual margin check values used by real code
                if cash < 0:
                    _obs_001_trace_record(
                        "margin_check",
                        applied=True,
                        passed=False,
                        observed_value=cash,
                        threshold_value=0.0,
                        reason=f"MARGIN DETECTED - Cash ${cash:.2f}; blocking all trades",
                        gap_note=(
                            "Real check: account.cash < 0 → block."
                            " Uses trading_client.get_account(); whether cash is"
                            " reserved after submit_order is NOT empirically tested."
                        ),
                    )
                    logging.warning(f"🚫 MARGIN DETECTED - Cash: ${cash:.2f}. Blocking all trades until cash is positive.")
                    return False
                else:
                    _obs_001_trace_record(
                        "margin_check",
                        applied=True,
                        passed=True,
                        observed_value=cash,
                        threshold_value=0.0,
                        reason=f"Cash ${cash:.2f} >= 0",
                        gap_note=(
                            "Real check: account.cash >= 0 → pass."
                            " Uses trading_client.get_account() at the EXACT"
                            " moment the real code reads it."
                        ),
                    )
            except Exception as e:
                # Real code does NOT block on margin-check exception;
                # it just logs and proceeds. OBS-001 records the
                # exception so the snapshot reflects reality.
                _obs_001_trace_record(
                    "margin_check",
                    applied=True,
                    passed=None,
                    observed_value=None,
                    threshold_value=0.0,
                    reason=f"Could not read account.cash: {e}; real code proceeds",
                    gap_note=(
                        "Real code does not block on this exception;"
                        " it logs and continues. OBS-001 mirrors that."
                    ),
                )
                logging.debug(f"Could not check account cash: {e}")

            # Get portfolio value for percentage-based calculations
            portfolio_value = self.get_portfolio_total_value()

            # Check for pending orders first
            has_pending = self.has_pending_orders(symbol)
            # OBS-001: record actual pending-order check values used by real code
            _obs_001_trace_record(
                "pending_order_check",
                applied=True,
                passed=(not has_pending),
                observed_value=has_pending,
                threshold_value=False,
                reason=(
                    f"Pending order exists for {symbol}" if has_pending
                    else f"No pending orders for {symbol}"
                ),
                gap_note=(
                    "Reads trading_client.get_orders() at the EXACT moment"
                    " the real code reads it; observes orders submitted by"
                    " earlier candidates in this cycle immediately."
                ),
            )
            if has_pending:
                logging.info(f"🚫 Skipping {symbol}: Pending order exists")
                return False

            # Check cooldown period for BUY signals to prevent excessive repeat trades
            if signal == 'BUY':
                in_cooldown = self.is_in_cooldown(symbol, cooldown_minutes=240)
                # OBS-001: record actual cooldown check
                minutes_remaining = None
                if in_cooldown:
                    try:
                        last_trade_time = (
                            self.db.get_trade_cooldown(symbol)
                            if self.db.is_available() else None
                        )
                        if last_trade_time is not None:
                            elapsed = (
                                datetime.utcnow() - last_trade_time.replace(tzinfo=None)
                            ).total_seconds() / 60.0
                            minutes_remaining = max(0.0, 240.0 - elapsed)
                    except Exception:
                        pass
                _obs_001_trace_record(
                    "cooldown_check",
                    applied=True,
                    passed=(not in_cooldown),
                    observed_value=minutes_remaining if minutes_remaining is not None else (0.0 if not in_cooldown else None),
                    threshold_value=240.0,
                    reason=(
                        f"Cooldown active; {minutes_remaining:.1f} min remaining"
                        if minutes_remaining is not None
                        else ("Cooldown active; minutes unknown" if in_cooldown
                              else "Cooldown not active")
                    ),
                    gap_note=(
                        "Reads trade_cooldowns DB live; immediately observes"
                        " cooldowns set by mark_recent_trade after earlier"
                        " candidates' successful submits."
                    ),
                )
                if in_cooldown:
                    logging.info(f"⏰ Skipping {symbol}: In 15-minute cooldown period")
                    return False

            # For SELL signals, check if we actually own the stock
            if signal == 'SELL':
                try:
                    position = self.trading_client.get_open_position(symbol)
                    if not position or float(position.qty) <= 0:
                        # OBS-001: record the SELL-only position existence
                        # check at this exact point.
                        _obs_001_trace_record(
                            OBS_001_SELL_ONLY_CHECK,
                            applied=True,
                            passed=False,
                            observed_value=float(position.qty) if position else 0.0,
                            threshold_value=0.0,
                            reason=(
                                f"No position for {symbol}"
                                f" (qty: {float(position.qty) if position else 0})"
                            ),
                            gap_note=(
                                "SELL-only check: get_open_position(symbol).qty > 0."
                                " Reads live, before submit_order."
                            ),
                        )
                        logging.info(f"🚫 Cannot SELL {symbol}: No position found (qty: {float(position.qty) if position else 0})")
                        return False
                    # SELL passes the position existence check; record it.
                    _obs_001_trace_record(
                        OBS_001_SELL_ONLY_CHECK,
                        applied=True,
                        passed=True,
                        observed_value=float(position.qty),
                        threshold_value=0.0,
                        reason=f"Position qty {float(position.qty)} > 0",
                        gap_note=(
                            "SELL-only check: get_open_position(symbol).qty > 0."
                        ),
                    )
                    # ── REBAL-40-50-10: ownership gate (FAIL CLOSED) ──
                    # The broker reports ONE position per symbol across
                    # sleeves: this bot and the external swing runners
                    # share the same paper account. A position that
                    # cannot be PROVEN to belong to this bot (attributed
                    # to a swing runner, or absent from this bot's own
                    # FILLED ledger rows) must never be sold by it.
                    #
                    # Fail closed: if ownership cannot be established,
                    # the SELL is refused (the bot under-trades instead
                    # of selling a position it does not own).
                    if self._is_foreign_or_unproven_position(symbol):
                        _obs_001_trace_record(
                            OBS_001_SELL_OWNERSHIP_CHECK,
                            applied=True,
                            passed=False,
                            observed_value=None,
                            threshold_value=None,
                            reason=(
                                f"Cannot SELL {symbol}: position is not "
                                f"provably owned by this bot (swing-runner "
                                f"attributed or absent from this bot's own "
                                f"FILLED ledger rows)"
                            ),
                            gap_note=(
                                "Real check: _is_foreign_or_unproven_position"
                                "(symbol) - swing-runner attribution (broker "
                                "order labels + runner DBs) and this bot's own "
                                "FILLED ledger rows. Unproven ownership fails "
                                "CLOSED: the SELL is refused."
                            ),
                        )
                        logging.info(
                            f"🚫 Cannot SELL {symbol}: position is not provably "
                            f"owned by this bot (swing-owned or unproven) - "
                            f"refusing to sell"
                        )
                        return False
                    own_qty = float(
                        self._ledger_own_net_qty().get(str(symbol).upper(), 0.0)
                    )
                    # The sellable amount is capped by the LEDGER-PROVEN
                    # own quantity, never by the raw broker quantity: the
                    # broker position may include shares owned by another
                    # sleeve.
                    max_sellable = int(min(float(position.qty), own_qty))
                    _obs_001_trace_record(
                        OBS_001_SELL_OWNERSHIP_CHECK,
                        applied=True,
                        passed=True,
                        observed_value=own_qty,
                        threshold_value=float(position.qty),
                        reason=(
                            f"Ledger-proven own qty {own_qty:g} for {symbol}; "
                            f"sellable capped to {max_sellable} shares"
                        ),
                        gap_note=(
                            "Real check: _is_foreign_or_unproven_position() "
                            "passed, and the SELL quantity is capped to the "
                            "ledger-proven own qty (own_net_qty_from_ledger_"
                            "rows: FILLED rows only)."
                        ),
                    )
                    if max_sellable <= 0:
                        logging.info(
                            f"🚫 Cannot SELL {symbol}: no ledger-proven "
                            f"sellable quantity (own qty {own_qty:g})"
                        )
                        return False
                    # For sells, use actual position quantity (or portion of it)
                    desired_quantity = int(self.trade_amount / price)
                    # Check if this is a position sell with specific quantity
                    if analysis.get('position_sell_qty'):
                        quantity = min(analysis['position_sell_qty'], max_sellable)
                    else:
                        quantity = min(desired_quantity, max_sellable)
                except Exception as e:
                    # Real code returns False on this exception.
                    _obs_001_trace_record(
                        OBS_001_SELL_ONLY_CHECK,
                        applied=True,
                        passed=False,
                        observed_value=None,
                        threshold_value=0.0,
                        reason=f"Position check raised: {e}",
                        gap_note="SELL-only check raised an exception.",
                    )
                    logging.info(f"🚫 Cannot SELL {symbol}: Position check failed - {e}")
                    return False
            else:
                # For BUY signals, use intelligent position sizing
                current_position_qty = self.get_current_position_size(symbol)

                # Calculate intelligent quantity based on signal strength and portfolio percentage
                quantity = self.calculate_position_size(symbol, signal_strength, price, portfolio_value)

                # Check position concentration limits
                within_limits, adjusted_quantity, position_percentage = self.check_position_limits(
                    symbol, quantity, price, portfolio_value
                )

                if not within_limits:
                    if adjusted_quantity <= 0:
                        # OBS-001: record actual position concentration block
                        _obs_001_trace_record(
                            "position_concentration_check",
                            applied=True,
                            passed=False,
                            observed_value=position_percentage,
                            threshold_value=10.0,
                            reason=f"Would exceed 10% position limit (currently {position_percentage:.1f}%)",
                            gap_note=(
                                "Reads get_open_position(symbol).market_value; does"
                                " NOT include pending adds from earlier candidates"
                                " in this cycle. CURRENT BEHAVIOR GAP."
                            ),
                        )
                        logging.info(f"🚫 Skipping {symbol}: Would exceed 10% position limit (currently {position_percentage:.1f}%)")
                        return False
                    else:
                        # OBS-001: position limit passed with reduced quantity
                        _obs_001_trace_record(
                            "position_concentration_check",
                            applied=True,
                            passed=True,
                            observed_value=position_percentage,
                            threshold_value=10.0,
                            reason=f"Reduced quantity from {quantity} to {adjusted_quantity} to fit 10% cap",
                            gap_note=(
                                "Reads get_open_position(symbol).market_value; does"
                                " NOT include pending adds from earlier candidates"
                                " in this cycle. CURRENT BEHAVIOR GAP."
                            ),
                        )
                        logging.info(f"⚠️ Reducing {symbol} quantity from {quantity} to {adjusted_quantity} shares (position limit: {position_percentage:.1f}%)")
                        quantity = adjusted_quantity
                else:
                    _obs_001_trace_record(
                        "position_concentration_check",
                        applied=True,
                        passed=True,
                        observed_value=position_percentage,
                        threshold_value=10.0,
                        reason=f"Projected position {position_percentage:.1f}% <= 10% cap",
                        gap_note=(
                            "Reads get_open_position(symbol).market_value; does"
                            " NOT include pending adds from earlier candidates"
                            " in this cycle. CURRENT BEHAVIOR GAP."
                        ),
                    )

                # ── REBAL-40-50-10: swing-runner symbol guard ──
                # The external swing runners manage their own positions.
                # The broker reports ONE position per symbol across
                # sleeves, so a main-bot BUY would silently change the
                # runner's risk. The main bot must therefore never ADD
                # to a symbol attributed to a swing runner.
                #
                # Attribution evidence failures are FAIL-OPEN here (the
                # swing-symbol set degrades to fewer sources, never
                # raises): this guard must not block a legitimate BUY
                # because an attribution read failed. Sell-side safety
                # does not depend on it — that is enforced separately by
                # the ledger-proven ownership gate on the SELL path.
                swing_symbols = set()
                _swing_fn = getattr(self, "get_swing_runner_symbols", None)
                if _swing_fn is not None:
                    try:
                        swing_symbols = {
                            str(s).upper() for s in (_swing_fn() or ())
                        }
                    except Exception as e:
                        logging.warning(
                            f"⚠️ Swing guard: could not read swing symbols "
                            f"for {symbol} ({e}) - not blocking the BUY"
                        )
                        swing_symbols = set()
                if str(symbol).upper() in swing_symbols:
                    _obs_001_trace_record(
                        "swing_symbol_check",
                        applied=True,
                        passed=False,
                        observed_value=1.0,
                        threshold_value=0.0,
                        reason=(
                            f"{symbol} is attributed to an external swing "
                            f"runner; the main bot must not add to it"
                        ),
                        gap_note=(
                            "Real check: get_swing_runner_symbols() evidence "
                            "(broker order labels + runner DBs). Attribution "
                            "failures degrade to fewer evidence sources."
                        ),
                    )
                    logging.info(
                        f"🚫 Skipping {symbol}: held by an external swing "
                        f"runner — the main bot must not add to it"
                    )
                    return False
                _obs_001_trace_record(
                    "swing_symbol_check",
                    applied=True,
                    passed=True,
                    observed_value=0.0,
                    threshold_value=0.0,
                    reason=(
                        f"{symbol} is not attributed to an external swing "
                        f"runner"
                    ),
                    gap_note=(
                        "Real check: get_swing_runner_symbols() evidence "
                        "(broker order labels + runner DBs)."
                    ),
                )

                # ── REBAL-40-50-10: allocation budget + cash-floor check ──
                # ALLOCATION constraint only (where money may go), NOT an
                # entry-rule change: eligibility/ranking/concentration above
                # are untouched, and this can only CAP the quantity down,
                # never loosen any threshold.
                alloc_view = self.get_allocation_budget_view()
                if alloc_view is None:
                    _obs_001_trace_record(
                        "allocation_budget_check",
                        applied=True,
                        passed=False,
                        observed_value=None,
                        threshold_value=None,
                        reason=(
                            "Account unreadable; BUY blocked fail-closed "
                            "(REBAL-40-50-10)"
                        ),
                        gap_note=(
                            "Real check: get_allocation_budget_view() returned"
                            " None (account read failed); real code blocks"
                            " the BUY and retries next cycle."
                        ),
                    )
                    logging.info(
                        f"🚫 Skipping {symbol}: allocation budget unverifiable "
                        f"(account read failed) — retry next cycle"
                    )
                    return False
                allowed_cost = alloc_view["max_buy_cost"]
                _obs_001_trace_record(
                    "allocation_budget_check",
                    applied=True,
                    passed=(allowed_cost >= price),
                    observed_value=round(allowed_cost, 2),
                    threshold_value=round(price, 2),
                    reason=(
                        f"Max allowed BUY cost ${allowed_cost:,.2f} "
                        f"(budget room ${alloc_view['budget_room']:,.2f}, "
                        f"cash floor ${alloc_view['cash_floor']:,.2f}) "
                        f"vs 1-share price ${price:,.2f}"
                    ),
                    gap_note=(
                        "Real check: BUY cost must fit min(long-term budget"
                        " headroom, cash minus cash floor); quantity is then"
                        " capped to fit. Does NOT include pending adds from"
                        " earlier candidates in this cycle. CURRENT"
                        " BEHAVIOR GAP."
                    ),
                )
                if allowed_cost < price:
                    logging.info(
                        f"🚫 Skipping {symbol}: allocation budget — max allowed "
                        f"cost ${allowed_cost:,.2f} < one share (${price:,.2f}) "
                        f"(budget room ${alloc_view['budget_room']:,.2f}, "
                        f"cash floor ${alloc_view['cash_floor']:,.2f})"
                    )
                    return False
                budget_capped_qty = allocation_policy.cap_quantity_for_cost(
                    quantity, price, allowed_cost
                )
                if budget_capped_qty < quantity:
                    logging.info(
                        f"⚠️ {symbol}: allocation budget cap ${allowed_cost:,.2f} "
                        f"reduces quantity {quantity} → {budget_capped_qty}"
                    )
                    quantity = budget_capped_qty

                # Check sector concentration limits (Phase 3.1)
                position_size_dollars = quantity * price
                passes_sector_check, current_pct, projected_pct, sector_reason = self.check_sector_concentration(
                    symbol, position_size_dollars
                )

                if not passes_sector_check:
                    # OBS-001: record actual sector concentration block
                    _obs_001_trace_record(
                        "sector_concentration_check",
                        applied=True,
                        passed=False,
                        observed_value=projected_pct,
                        threshold_value=getattr(self, "max_sector_concentration", 0.30) * 100,
                        reason=sector_reason,
                        gap_note=(
                            "Reads get_all_positions() via get_sector_allocation();"
                            " does NOT include pending exposure from earlier"
                            " candidates in this cycle. CURRENT BEHAVIOR GAP."
                        ),
                    )
                    logging.info(f"🚫 Skipping {symbol}: {sector_reason}")
                    # Log this for visibility
                    return False
                _obs_001_trace_record(
                    "sector_concentration_check",
                    applied=True,
                    passed=True,
                    observed_value=projected_pct,
                    threshold_value=getattr(self, "max_sector_concentration", 0.30) * 100,
                    reason=sector_reason or "Sector check passed",
                    gap_note=(
                        "Reads get_all_positions() via get_sector_allocation();"
                        " does NOT include pending exposure from earlier"
                        " candidates in this cycle. CURRENT BEHAVIOR GAP."
                    ),
                )

                # Check correlation with existing positions (Phase 3.2)
                passes_corr, max_corr, correlated, corr_reason = self.check_correlation_risk(symbol)
                if not passes_corr:
                    # OBS-001: record actual correlation block
                    _obs_001_trace_record(
                        "correlation_check",
                        applied=True,
                        passed=False,
                        observed_value=max_corr,
                        threshold_value=getattr(self, "max_correlation", 0.85),
                        reason=corr_reason,
                        gap_note=(
                            "Reads get_all_positions(); does NOT include pending"
                            " exposure. CURRENT BEHAVIOR GAP."
                        ),
                    )
                    logging.info(f"🚫 Skipping {symbol}: {corr_reason}")
                    return False
                _obs_001_trace_record(
                    "correlation_check",
                    applied=True,
                    passed=True,
                    observed_value=max_corr,
                    threshold_value=getattr(self, "max_correlation", 0.85),
                    reason=corr_reason or "Correlation check passed",
                    gap_note=(
                        "Reads get_all_positions(); does NOT include pending"
                        " exposure. CURRENT BEHAVIOR GAP."
                    ),
                )

                # Check portfolio beta exposure (Phase 3.3)
                passes_beta, current_beta, beta_reason = self.check_beta_exposure()
                if not passes_beta:
                    # OBS-001: record actual beta block
                    _obs_001_trace_record(
                        "beta_check",
                        applied=True,
                        passed=False,
                        observed_value=current_beta,
                        threshold_value=getattr(self, "max_portfolio_beta", 1.5),
                        reason=beta_reason,
                        gap_note=(
                            "Reads get_all_positions() via get_portfolio_beta();"
                            " does NOT include pending exposure. CURRENT BEHAVIOR GAP."
                        ),
                    )
                    # Log prominently - this is a risk management block
                    logging.warning(f"🛑 BLOCKED BY BETA RULE: {symbol} - {beta_reason}")
                    return False
                _obs_001_trace_record(
                    "beta_check",
                    applied=True,
                    passed=True,
                    observed_value=current_beta,
                    threshold_value=getattr(self, "max_portfolio_beta", 1.5),
                    reason=beta_reason or "Beta check passed",
                    gap_note=(
                        "Reads get_all_positions() via get_portfolio_beta();"
                        " does NOT include pending exposure. CURRENT BEHAVIOR GAP."
                    ),
                )

                # Add position size context to logging
                if current_position_qty > 0:
                    new_total_qty = current_position_qty + quantity
                    logging.info(f"📊 {symbol} Position: Currently {current_position_qty} shares, adding {quantity} → {new_total_qty} total")

                # Position scaling: split into entry tranches and only buy Tranche 1 now
                if quantity >= 3:
                    try:
                        from analysis.position_scaling.position_scaling import calculate_entry_tranches
                        total_score = analysis.get('total_score', 75)
                        tranche_plan = calculate_entry_tranches(symbol, quantity, signal_strength=int(total_score))
                        tranche_1 = tranche_plan['tranches'][0]
                        quantity = tranche_1['qty']  # Only execute first tranche immediately
                        # Store remaining tranches for deferred execution
                        tranche_plan['entry_price'] = price
                        tranche_plan['created_at'] = datetime.now(timezone.utc)
                        # Mark tranche 1 as pending-fill (will be marked filled after order)
                        self._pending_entry_tranches[symbol] = tranche_plan
                        logging.info(
                            f"Tranche entry: buying {quantity}/{tranche_plan['total_qty']} shares now "
                            f"(remaining tranches deferred)"
                        )
                    except Exception as e:
                        logging.debug(f"Position scaling failed for {symbol}: {e}")

            # OBS-001: implicit final quantity check before submit_order.
            # The real code path returns False when quantity <= 0.
            if quantity <= 0:
                _obs_001_trace_record(
                    "quantity_post_sizing_check",
                    applied=True,
                    passed=False,
                    observed_value=quantity,
                    threshold_value=1,
                    reason=f"Quantity {quantity} <= 0 after sizing",
                    gap_note=(
                        "Implicit final check: quantity must be > 0 to proceed"
                        " to submit_order."
                    ),
                )
                return False
            _obs_001_trace_record(
                "quantity_post_sizing_check",
                applied=True,
                passed=True,
                observed_value=quantity,
                threshold_value=1,
                reason=f"Post-sizing quantity {quantity} > 0",
                gap_note=(
                    "Implicit final check: quantity must be > 0 to proceed"
                    " to submit_order."
                ),
            )

            side = OrderSide.BUY if signal == 'BUY' else OrderSide.SELL

            market_order_data = MarketOrderRequest(
                symbol=symbol,
                qty=quantity,
                side=side,
                time_in_force=TimeInForce.DAY
            )

            order = self.trading_client.submit_order(order_data=market_order_data)

            # EXEC-003.1: persist a SUBMITTED order-lifecycle event.
            # The dict keys here MUST match the current `trades`
            # schema exactly. log_trade refuses to INSERT a row with
            # non-schema columns (raises sqlite3.OperationalError).
            # SUBMITTED != FILLED is the hard invariant: this row
            # proves only that the broker accepted the order. PnL is
            # left NULL until fill confirmation exists (NOT set in
            # this PR; deferred per authorization). Any consumer that
            # treats a trades row as a completed trade MUST filter
            # on `pnl IS NOT NULL AND status = 'FILLED'` — see the
            # dashboard win-rate filter for the canonical example.
            if self.db.is_available() and self.session_id:
                trade_data = {
                    'session_id': self.session_id,
                    'symbol': symbol,
                    'side': side.upper(),
                    'qty': quantity,
                    'price': price,
                    'pnl': None,  # EXEC-003.1: NULL until fill confirmed.
                    'signal': signal,
                    'rsi': analysis['rsi'],
                    'order_time': datetime.now(timezone.utc).isoformat(),
                    'status': 'SUBMITTED',
                    'broker_order_id': str(order.id) if order.id else None,
                    # SLEEVE-P1: every ledger write path tags its
                    # sleeve; the current SmartBot is Sleeve S.
                    'sleeve': 'S',
                }
                # EXEC-003.1 review: capture the return value so a
                # persistence failure surfaces as an explicit ERROR-level
                # log. We do NOT roll back the broker submission:
                # broker fill (or non-fill) remains authoritative; the
                # application DB is a downstream audit log.
                persisted = self.db.log_trade(self.session_id, trade_data)
                if not persisted:
                    logging.error(
                        f"PERSISTENCE FAILURE: broker accepted order "
                        f"for {signal} {quantity} {symbol} "
                        f"(broker_order_id={order.id}) but the trades "
                        f"row was NOT persisted. The broker-side order "
                        f"remains authoritative; do NOT re-submit. "
                        f"Inspect trading_bot.db for the missing row."
                    )

            # Mark tranche 1 as filled now that the order is submitted
            if signal == 'BUY' and symbol in self._pending_entry_tranches:
                plan = self._pending_entry_tranches[symbol]
                tranches = plan.get('tranches', [])
                if tranches:
                    tranches[0]['status'] = 'filled'
                    tranches[0]['filled_price'] = price

            # Send email notification
            self.send_trade_notification(
                trade_type=signal,
                symbol=symbol,
                quantity=quantity,
                price=price,
                side=side.name,
                analysis=analysis
            )

            self.trades_executed += 1

            # Invalidate sector allocation cache after trade
            self.invalidate_sector_cache()
            self._portfolio_beta_cache = None  # Invalidate beta cache after trade

            # Mark trade for cooldown tracking
            self.mark_recent_trade(symbol, signal)

            # Store trade details for session summary (access parent scope)
            if hasattr(self, '_current_trades_details'):
                trade_detail = {
                    'symbol': symbol,
                    'action': signal,
                    'quantity': quantity,
                    'price': price,
                    'total_value': price * quantity,
                    'rsi': analysis['rsi'],
                    'signal_strength': analysis['signal_strength'],
                    'ai_insight': analysis.get('ai_insight', '')
                }
                self._current_trades_details.append(trade_detail)

            # Print prominent trade execution summary
            print("\n" + "✅"*20 + " TRADE EXECUTED " + "✅"*20)
            print(f"💰 ACTION: {signal} {quantity} shares of {symbol}")
            print(f"💵 PRICE: ${price:.2f} per share")
            print(f"📊 TOTAL VALUE: ${price * quantity:,.2f}")

            # Show position sizing context for buys
            if signal == 'BUY':
                trade_percentage = (price * quantity / portfolio_value) * 100
                print(f"📊 POSITION SIZING: {trade_percentage:.2f}% of portfolio (${portfolio_value:,.0f})")
                current_pos_qty = self.get_current_position_size(symbol)
                if current_pos_qty > 0:
                    new_total = current_pos_qty + quantity
                    total_value = new_total * price
                    total_percentage = (total_value / portfolio_value) * 100
                    print(f"📈 TOTAL POSITION: {new_total} shares = {total_percentage:.2f}% of portfolio")

            print(f"\n📈 TECHNICAL ANALYSIS:")
            print(f"   RSI: {analysis['rsi']:.1f} | SMA Fast: ${analysis['sma_fast']:.2f} | SMA Slow: ${analysis['sma_slow']:.2f}")
            print(f"   Signal Strength: {analysis['signal_strength']}")

            # Show position validation for sells
            if signal == 'SELL':
                try:
                    position = self.trading_client.get_open_position(symbol)
                    remaining_shares = float(position.qty) - quantity
                    print(f"📊 POSITION: Had {float(position.qty)} shares, selling {quantity}, keeping {remaining_shares}")
                except:
                    pass
            if 'ai_insight' in analysis:
                print(f"   🧠 AI Insight: {analysis['ai_insight']}")
            print(f"\n🎯 WHY THIS TRADE:")
            if signal == 'BUY':
                print(f"   • BULLISH: Price (${price:.2f}) above short-term average (${analysis['sma_fast']:.2f})")
                print(f"   • RSI ({analysis['rsi']:.1f}): {'OVERSOLD - Good entry point' if analysis['rsi'] < 30 else 'NEUTRAL - Momentum building' if analysis['rsi'] < 70 else 'STRONG MOMENTUM'}")

                # Explain position sizing logic
                allocation_map = {'AI_ENHANCED': '2.5%', 'STRONG': '2.0%', 'MEDIUM': '1.5%', 'WEAK': '1.0%', 'CONFLICTED': '0.5%'}
                target_allocation = allocation_map.get(signal_strength, '1.0%')
                print(f"   • SIZING: {signal_strength} signal → {target_allocation} portfolio allocation")

                if self.get_current_position_size(symbol) > 0:
                    print(f"   • POSITION: Adding to existing position (concentration managed)")
            else:
                print(f"   • BEARISH: Price (${price:.2f}) below short-term average (${analysis['sma_fast']:.2f})")
                print(f"   • RSI ({analysis['rsi']:.1f}): {'OVERBOUGHT - Good exit point' if analysis['rsi'] > 70 else 'NEUTRAL - Weakness showing' if analysis['rsi'] > 30 else 'OVERSOLD'}")
            print(f"\n💼 Order ID: {order.id}")
            print("✅" + "="*58 + "✅")

            # Also log for database
            logging.info(f"✅ TRADE: {signal} {quantity} {symbol} @ ${price:.2f} (${price * quantity:,.2f}) - Order: {order.id}")

            return True

        except Exception as e:
            # OBS-001: the real execute_trade path catches submit_order
            # and other exceptions here, logs, increments errors_count,
            # and returns False. We do NOT alter that behavior; we only
            # record the failure for the OBS-001 trace so the snapshot
            # reflects the real outcome. The exception is NOT itself
            # an "execution_check"; no execution_check is recorded for
            # this path. _obs_001_finalize_attempt back-fills any
            # 9-check entries not yet recorded as NOT RUN.
            _obs_001_trace_record(
                "submit_order_failure",
                applied=True,
                passed=False,
                observed_value=str(e),
                reason=f"submit_order raised: {e}; real execute_trade returns False",
            )
            logging.error(f"❌ Trade failed for {analysis['symbol']}: {e}")
            self.errors_count += 1
            return False

    # ------------------------------------------------------------------
    # EXEC-003 SHOULD-FIX #1: order fill confirmation (bookkeeping only)
    # ------------------------------------------------------------------

    def poll_order_fills(self) -> Dict[str, int]:
        """Poll broker status for outstanding trades rows and persist
        confirmed lifecycle transitions.

        Contract (extends the merged EXEC-003.1 PR #100 contract):

        - Reads only rows with status IN (SUBMITTED, ACCEPTED,
          PARTIALLY_FILLED, UNKNOWN) AND a broker_order_id. Terminal
          rows are never re-polled; rows without a broker id stay
          explicitly unresolved (never fabricated).
        - A row is marked FILLED only when the broker confirms it
          (raw status 'filled' / cumulative filled_qty >= ordered qty).
          Submission is NEVER classified as a confirmed fill.
        - Repeated polls of the same state are idempotent: filled_qty
          is cumulative and monotonic, avg_fill_price moves only when
          filled_qty advances (no double counting), and stale /
          out-of-order broker responses are ignored by
          order_lifecycle.reconcile.
        - This method performs ZERO trading actions: it does not
          submit, cancel, replace, or size anything, and does not
          touch trades_executed / slot accounting
          (OBS_001_SLOT_SEMANTICS_VERSION remains 1).
        - Broker fetch failures leave the row SUBMITTED and record an
          explicitly-unresolved audit event. Missing confirmation is
          persisted AS unresolved — never guessed. Every unresolved
          poll (unreachable broker, unrecognized status, reconcile
          exception) is AUDITED with an order_events row carrying
          unresolved = 1, and leaves the trades row untouched (see the
          next bullet for when a new row is actually written).
        - An unresolved poll repeats on every analysis loop (~10-17 s).
          The audit row is written ONLY when the OUTCOME CHANGED for
          that order: the deterministic outcome class
          (broker-unreachable / unrecognized-status:<raw> /
          reconcile-exception, stored in order_events.event_note) is
          compared against the order's most recent order_events row,
          read from the DB so the decision survives a restart.
          Repeated identical outcomes write NO new row. Resolved
          transitions are still recorded exactly as before.

        Returns a small summary dict for tests/telemetry. Never raises.
        """
        summary = {
            "polled": 0,
            "updated": 0,
            "unresolved": 0,
            "errors": 0,
        }
        try:
            db = getattr(self, "db", None)
            if db is None or not db.is_available():
                return summary
            pending = db.get_pending_fill_trades()
            if not pending:
                return summary
            fetch_order = getattr(self.trading_client, "get_order_by_id", None)
            for row in pending:
                broker_order_id = row.get("broker_order_id")
                if not broker_order_id:
                    continue  # defensive; get_pending_fill_trades filters
                summary["polled"] += 1
                broker_event = None
                fetch_failed = False
                try:
                    if callable(fetch_order):
                        broker_event = order_lifecycle.extract_broker_event(
                            fetch_order(broker_order_id)
                        )
                    else:
                        # Broker client without a single-order fetch API:
                        # explicitly unresolved, never fabricated.
                        broker_event = None
                except Exception as e:
                    summary["errors"] += 1
                    fetch_failed = True
                    logging.warning(
                        f"EXEC-003 fill poll: broker fetch failed for "
                        f"order {broker_order_id} (trade_id={row.get('id')}): {e}"
                    )
                    broker_event = None
                try:
                    result = order_lifecycle.reconcile(row, broker_event)
                except Exception as e:
                    summary["errors"] += 1
                    logging.warning(
                        f"EXEC-003 fill poll: reconcile failed for "
                        f"trade_id={row.get('id')}: {e}"
                    )
                    # EXEC-003 SHOULD-FIX #1 (2026-10-20 review fix): a
                    # reconcile failure is an unresolved outcome — record
                    # a durable audit event instead of silently dropping it.
                    _record_unresolved_event(
                        db,
                        row,
                        broker_order_id,
                        (broker_event or {}).get("raw_status"),
                        OUTCOME_RECONCILE_EXCEPTION,
                    )
                    continue
                if result["unresolved"]:
                    summary["unresolved"] += 1
                    # EXEC-003 SHOULD-FIX #1 (2026-10-20 review fix): an
                    # unresolved poll MUST leave a durable audit trail.
                    # The trades row is deliberately NOT modified — the
                    # append-only order_events row is the record.
                    #
                    # EXEC-003 SHOULD-FIX #1 follow-up (2026-10-28): an
                    # unresolved poll repeats every loop (~10-17 s). The
                    # audit row is written ONLY when the outcome class
                    # CHANGED for this order (compared against the
                    # order's most recent order_events row, read from the
                    # DB so the decision survives a restart).
                    _record_unresolved_event(
                        db,
                        row,
                        broker_order_id,
                        (broker_event or {}).get("raw_status"),
                        _unresolved_outcome_class(broker_event, fetch_failed),
                    )
                    # An unresolved outcome never changes lifecycle state.
                    continue
                if not result["changed"]:
                    continue
                ok = db.update_trade_lifecycle(
                    trade_id=row["id"],
                    status=result["status"],
                    filled_qty=result["filled_qty"],
                    avg_fill_price=result["avg_fill_price"],
                    broker_order_id=broker_order_id,
                    raw_status=(broker_event or {}).get("raw_status"),
                    note=result.get("note"),
                    unresolved=result["unresolved"],
                )
                if ok:
                    summary["updated"] += 1
                    log_fn = logging.info
                    if result["status"] == "FILLED":
                        log_fn = logging.warning  # confirmed fills are rare; surface
                    log_fn(
                        f"EXEC-003 lifecycle: trade_id={row['id']} "
                        f"{row.get('symbol')} {result['note']} "
                        f"(filled_qty={result['filled_qty']}, "
                        f"avg_fill_price={result['avg_fill_price']})"
                    )
                else:
                    summary["errors"] += 1
            return summary
        except Exception as e:
            # Bookkeeping must never break the analysis cycle.
            logging.warning(f"EXEC-003 fill poll failed (non-fatal): {e}")
            return summary

    def _tranche_risk_gate(self, symbol: str, quantity: int, price: float,
                           own_order_ids=None):
        """EXEC-004: apply the SAME risk checks to entry tranches 2/3 that
        ``execute_trade`` applies to an initial BUY.

        Checks (mirroring the execute_trade BUY path, same order):
          1. margin      — block all buys when account cash < 0;
          2. open BUY orders for the symbol (duplicate-entry guard);
          3. position concentration (10% cap) — with quantity adjustment;
          4. swing-runner symbol guard (REBAL-40-50-10) — the main bot must
             never ADD to a symbol attributed to an external swing runner
             (same rule as the initial-BUY path);
          5. allocation budget + cash floor (REBAL-40-50-10) — the tranche
             BUY must fit the long-term budget headroom AND leave the cash
             floor intact; the budget view is consulted live and an
             unavailable view FAILS CLOSED (the tranche is blocked);
          6. sector concentration;
          7. correlation risk;
          8. portfolio beta exposure.

        Deliberate deviations, both documented and fail-safe:
          - NO BUY cooldown: a tranche is a continuation of an entry plan
            that already passed the full gate; ``mark_recent_trade`` sets a
            240-minute cooldown after tranche 1, so applying the cooldown
            here would silently disable position scaling entirely.
          - The pending-order check considers only open BUY orders for the
            same symbol: held positions normally carry an open stop-loss
            SELL order, which must not block a tranche BUY.
          - The plan's OWN earlier tranche orders (``own_order_ids``) are
            excluded from the duplicate check: tranche 1 is often still
            NEW/PARTIALLY_FILLED when tranche 2 fires, and treating our own
            order as a duplicate would silently kill position scaling.
          - The swing-symbol guard is FAIL-OPEN on an attribution READ
            failure (exactly like the initial-BUY path): attribution
            evidence only degrades to fewer sources, so a failed read
            never blocks a legitimate tranche. Sell-side safety does NOT
            depend on it — that is enforced by the ledger-proven
            ownership gate on the SELL path.

        Returns ``(allowed, adjusted_quantity, reason)``. NEVER raises —
        any unexpected error fails CLOSED (the tranche is blocked), because
        a broker order is irreversible. Two deliberate fail-OPEN reads remain,
        each matching the equivalent execute_trade behaviour: the account-cash
        read (execute_trade logs and continues) and the account/portfolio
        value reads. The open-orders read, by contrast, FAILS CLOSED, because
        execute_trade's ``has_pending_orders`` blocks when it cannot read
        open orders.
        """
        try:
            # 1. margin — same rule as execute_trade: block all buys if cash < 0.
            try:
                account = self.trading_client.get_account()
                cash = float(getattr(account, "cash", 0.0) or 0.0)
                if cash < 0:
                    return False, 0, f"margin: cash ${cash:.2f} < 0"
            except Exception as e:
                # Same as execute_trade: log and continue on a read failure.
                logging.warning(
                    f"Tranche risk gate: could not read account cash for "
                    f"{symbol} ({e}) - continuing (matches execute_trade)"
                )

            # 2. open BUY orders for the same symbol (duplicate-entry guard).
            #
            # NOTE (EXEC-004 review fix): Alpaca's OrderSide is a str-mixin
            # enum whose str() is "OrderSide.BUY" — comparing str(side) to
            # "buy" NEVER matches a real broker order. Compare the enum
            # itself (or its .value), exactly like the rest of the codebase.
            #
            # The plan's OWN earlier tranche orders are excluded: tranche 1
            # is often still NEW/PARTIALLY_FILLED when tranche 2 fires, and
            # treating our own order as a duplicate would silently kill
            # position scaling (and, because a blocked tranche is terminal,
            # the whole plan with it).
            own_order_ids = {
                str(oid)
                for oid in (own_order_ids or [])
                if oid
            }
            try:
                from alpaca.trading.enums import OrderSide, OrderStatus
                open_statuses = {
                    OrderStatus.NEW, OrderStatus.ACCEPTED, OrderStatus.PENDING_NEW,
                    OrderStatus.PARTIALLY_FILLED, OrderStatus.PENDING_CANCEL,
                    OrderStatus.PENDING_REPLACE, OrderStatus.PENDING_REVIEW,
                }
                for o in self.trading_client.get_orders():
                    if (
                        str(getattr(o, "symbol", "")).upper() == symbol.upper()
                        and getattr(o, "status", None) in open_statuses
                        and getattr(o, "side", None) == OrderSide.BUY
                        and str(getattr(o, "id", "")) not in own_order_ids
                    ):
                        return False, 0, (
                            f"pending BUY order {getattr(o, 'id', '?')} "
                            f"already open for {symbol}"
                        )
            except Exception as e:
                # FAIL CLOSED: execute_trade's equivalent (has_pending_orders)
                # blocks when the open-orders read fails. Matching that
                # behaviour here keeps the tranche path strictly no more
                # permissive than the initial-entry path.
                logging.warning(
                    f"Tranche risk gate: could not read open orders for {symbol} "
                    f"({e}) - blocking the tranche (fail-closed)"
                )
                return False, 0, (
                    f"open-orders read failed (fail-closed): {e}"
                )

            # 3. position concentration (10% cap), with quantity adjustment.
            portfolio_value = self.get_portfolio_total_value()
            within_limits, adjusted_quantity, position_percentage = (
                self.check_position_limits(symbol, quantity, price, portfolio_value)
            )
            if adjusted_quantity <= 0:
                return False, 0, (
                    f"position limit: projected {position_percentage:.1f}% "
                    f"exceeds the 10% cap"
                )
            quantity = min(quantity, adjusted_quantity)

            # 4. REBAL-40-50-10: swing-runner symbol guard.
            #
            # A tranche is a continuation BUY of an entry plan, so it must
            # obey the SAME rule as the initial BUY: the main bot must
            # never ADD to a symbol attributed to an external swing
            # runner (the broker reports ONE position per symbol across
            # sleeves, so a tranche would silently change the runner's
            # risk).
            #
            # FAIL-OPEN on an attribution READ failure, exactly like the
            # initial-BUY path: the swing-symbol set only ever degrades
            # to fewer evidence sources, so a failed read must not block
            # a legitimate tranche. Sell-side safety does NOT depend on
            # this guard (the ledger-proven ownership gate on the SELL
            # path provides that).
            _swing_fn = getattr(self, "get_swing_runner_symbols", None)
            if _swing_fn is not None:
                try:
                    _swing_symbols = {
                        str(s).upper() for s in (_swing_fn() or ())
                    }
                except Exception as e:
                    logging.warning(
                        f"⚠️ Tranche risk gate: could not read swing symbols "
                        f"for {symbol} ({e}) - not blocking the tranche"
                    )
                    _swing_symbols = set()
                if str(symbol).upper() in _swing_symbols:
                    return False, 0, (
                        f"swing-runner guard: {symbol} is attributed to an "
                        f"external swing runner; the main bot must not add "
                        f"to it"
                    )

            # 5. REBAL-40-50-10: allocation budget + cash floor.
            #
            # A tranche is a BUY, so it is subject to the SAME money
            # constraints as the initial entry: the cost must fit the
            # long-term budget headroom AND leave the cash floor intact.
            # The budget view is consulted LIVE (not cached from the
            # initial entry) because the account changes between
            # tranche 1 and tranche 3.
            #
            # FAIL CLOSED: if the budget view is unavailable (account
            # read failed) the tranche is blocked, exactly like the
            # initial-BUY path. A broker order is irreversible, so an
            # unverifiable budget must never authorize a BUY.
            alloc_view = self.get_allocation_budget_view()
            if alloc_view is None:
                return False, 0, (
                    "allocation budget unverifiable (fail-closed): "
                    "account read failed"
                )
            allowed_cost = float(alloc_view.get("max_buy_cost", 0.0) or 0.0)
            if allowed_cost < price:
                return False, 0, (
                    f"allocation budget: max allowed cost "
                    f"${allowed_cost:,.2f} < one share (${price:,.2f}) "
                    f"(budget room ${alloc_view.get('budget_room', 0.0):,.2f}, "
                    f"cash floor ${alloc_view.get('cash_floor', 0.0):,.2f})"
                )
            budget_capped_qty = allocation_policy.cap_quantity_for_cost(
                quantity, price, allowed_cost
            )
            if budget_capped_qty < quantity:
                logging.info(
                    f"⚠️ Tranche {symbol}: allocation budget cap "
                    f"${allowed_cost:,.2f} reduces quantity "
                    f"{quantity} → {budget_capped_qty}"
                )
                quantity = budget_capped_qty
            if quantity < 1:
                return False, 0, (
                    f"allocation budget: quantity reduced to {quantity} "
                    f"(< 1 share) by the ${allowed_cost:,.2f} cost cap"
                )
            # The cash floor is a hard constraint: cash - cost must stay
            # at or above the floor after the tranche BUY.
            if not allocation_policy.buy_respects_cash_floor(
                float(alloc_view.get("cash", 0.0) or 0.0),
                quantity * price,
                float(alloc_view.get("equity", 0.0) or 0.0),
                float(alloc_view.get("cash_floor_pct", 0.0) or 0.0),
            ):
                return False, 0, (
                    "allocation budget: this BUY would break the cash floor "
                    f"(cash ${alloc_view.get('cash', 0.0):,.2f}, "
                    f"floor ${alloc_view.get('cash_floor', 0.0):,.2f})"
                )

            # 6. sector concentration.
            passes_sector, _cur, _proj, sector_reason = (
                self.check_sector_concentration(symbol, quantity * price)
            )
            if not passes_sector:
                return False, 0, f"sector: {sector_reason}"

            # 7. correlation risk.
            passes_corr, _max_corr, _corr_syms, corr_reason = (
                self.check_correlation_risk(symbol)
            )
            if not passes_corr:
                return False, 0, f"correlation: {corr_reason}"

            # 8. portfolio beta exposure.
            passes_beta, _beta, beta_reason = self.check_beta_exposure()
            if not passes_beta:
                return False, 0, f"beta: {beta_reason}"

            return True, quantity, "passed"
        except Exception as e:
            return False, 0, f"risk-gate error (fail-closed): {e}"

    def _execute_pending_entry_tranches(self):
        """
        Check pending entry tranches (tranches 2 and 3) created by execute_trade()
        and execute any whose triggers are now satisfied.

        Called once per continuous loop iteration so it doesn't block the main
        analysis path.
        """
        if not self._pending_entry_tranches:
            return

        from analysis.position_scaling.position_scaling import check_tranche_triggers

        completed_symbols = []

        for symbol, plan in list(self._pending_entry_tranches.items()):
            try:
                df = self.get_market_data(symbol)
                if df is None:
                    continue

                df = self.calculate_indicators(df)
                latest = df.iloc[-1]

                current_price = float(latest['close'])
                current_rsi = float(latest.get('RSI', 50))
                vwap = float(latest.get('vwap', current_price))
                vol_ratio = float(latest.get('volume_ratio', 1.0))

                entry_price = plan.get('entry_price', current_price)
                created_at = plan.get('created_at')
                if created_at:
                    hours_since = (
                        datetime.now(timezone.utc) - created_at
                    ).total_seconds() / 3600
                else:
                    hours_since = 0

                current_data = {
                    'price': current_price,
                    'vwap': vwap,
                    'rsi': current_rsi,
                    'volume_ratio': vol_ratio,
                    'hours_since_entry': hours_since,
                    'entry_price': entry_price,
                }

                to_execute = check_tranche_triggers(plan, current_data)

                for tranche in to_execute:
                    qty = tranche.get('qty', 0)
                    if qty < 1:
                        continue
                    try:
                        # EXEC-004: tranches 2/3 must pass the same risk
                        # checks as the initial entry before any order is
                        # submitted. A blocked tranche is terminal (it does
                        # not retry every loop) and is recorded on the plan
                        # with its block reason.
                        allowed, gated_qty, gate_reason = (
                            self._tranche_risk_gate(
                                symbol, qty, current_price,
                                own_order_ids=[
                                    str(t.get("broker_order_id"))
                                    for t in plan.get("tranches", [])
                                    if t.get("broker_order_id")
                                ],
                            )
                        )
                        if not allowed:
                            tranche['status'] = 'blocked_risk'
                            tranche['block_reason'] = gate_reason
                            logging.info(
                                f"Tranche {tranche['tranche_num']} for {symbol} "
                                f"BLOCKED by risk gate: {gate_reason}"
                            )
                            continue
                        qty = gated_qty
                        if qty < 1:
                            tranche['status'] = 'blocked_risk'
                            tranche['block_reason'] = (
                                f"risk gate adjusted quantity to {qty} < 1"
                            )
                            continue
                        order = self.trading_client.submit_order(
                            order_data=MarketOrderRequest(
                                symbol=symbol,
                                qty=qty,
                                side=OrderSide.BUY,
                                time_in_force=TimeInForce.DAY,
                            )
                        )
                        # EXEC-003 SHOULD-FIX #1 (2026-10-20 review fix):
                        # a tranche order is SUBMITTED, never 'filled'.
                        # Persist it as a SUBMITTED trades row (with the
                        # broker order id) so the fill poller reconciles
                        # it exactly like any other outstanding order.
                        _persist_tranche_submission(
                            db=getattr(self, "db", None),
                            session_id=getattr(self, "session_id", None),
                            symbol=symbol,
                            qty=qty,
                            price=current_price,
                            rsi=current_rsi,
                            tranche=tranche,
                            broker_order_id=(
                                str(order.id)
                                if getattr(order, "id", None)
                                else None
                            ),
                        )
                        tranche['status'] = 'submitted'
                        # EXEC-004 review fix: remember OUR OWN broker order
                        # id on the plan. The duplicate-BUY guard must not
                        # treat the plan's earlier (still open) tranche order
                        # as a duplicate entry - that would silently kill
                        # position scaling, and because a blocked tranche is
                        # terminal it would kill the whole plan.
                        if getattr(order, "id", None):
                            tranche['broker_order_id'] = str(order.id)
                        logging.info(
                            f"Tranche {tranche['tranche_num']} submitted: "
                            f"BUY {qty} {symbol} @ ~${current_price:.2f} "
                            f"({tranche['trigger']})"
                        )
                    except Exception as e:
                        logging.debug(f"Tranche order failed for {symbol}: {e}")

                # Remove plan if all tranches are done (filled or skipped)
                if all(t['status'] != 'pending' for t in plan.get('tranches', [])):
                    completed_symbols.append(symbol)

            except Exception as e:
                logging.debug(f"Tranche check failed for {symbol}: {e}")

        for sym in completed_symbols:
            self._pending_entry_tranches.pop(sym, None)

    def _prefetched_lookup(self, store, symbol: str):
        """Fresh prefetched bar list for ``symbol`` (basic mode only), else None.

        Entries are read, never deleted; failed-chunk symbols are absent.
        """
        if not store:
            return None
        if not _data_plan.is_basic():
            return None
        hit = store.get(symbol)
        if hit is None:
            return None
        ts, bars = hit
        if (time.monotonic() - ts) >= self._prefetch_ttl:
            return None
        return bars

    def _prefetch_cycle_bars(self, symbols) -> None:
        """ALPACA-DATA-PLAN basic mode: daily + hourly bars for the cycle.

        One multi-symbol request per chunk of <=100 symbols (daily and
        hourly, 120 h lookback). Plus mode: returns immediately, zero
        requests. Any failure only logs at debug.
        """
        if not _data_plan.is_basic():
            return
        try:
            self._prefetched_daily = {}
            self._prefetched_hourly = {}
            syms = []
            for sym in list(symbols or []) + ["SPY"]:
                if sym not in syms:
                    syms.append(sym)
            if not syms:
                return
            from data import alpaca_sdk_prefetch as _pf
            end_date = datetime.now()
            start_daily = end_date - timedelta(days=100)
            end_daily = _data_plan.clamp_end(end_date)
            kwargs = _data_plan.bars_kwargs()
            start_hourly = end_date - timedelta(hours=120)

            daily = _pf.prefetch_bars_sdk(
                self.data_client.get_stock_bars,
                lambda chunk, sd=start_daily, ed=end_daily, kw=kwargs: StockBarsRequest(
                    symbol_or_symbols=list(chunk),
                    timeframe=TimeFrame.Day,
                    start=sd, end=ed, **kw),
                syms)
            hourly = _pf.prefetch_bars_sdk(
                self.data_client.get_stock_bars,
                lambda chunk, sd=start_hourly, ed=end_daily, kw=kwargs: StockBarsRequest(
                    symbol_or_symbols=list(chunk),
                    timeframe=TimeFrame.Hour,
                    start=sd, end=ed, **kw),
                syms)
            now_m = time.monotonic()
            for store, res in ((self._prefetched_daily, daily),
                               (self._prefetched_hourly, hourly)):
                for sym, rows in (res.get("bars") or {}).items():
                    store[sym] = (now_m, rows)
            logging.debug(
                f"prefetch: {len(syms)} syms daily_err={len(daily.get('errors') or ())}"
                f" hourly_err={len(hourly.get('errors') or ())}")
        except Exception as exc:
            logging.debug(f"prefetch cycle failed: {exc}")

    def run_analysis(self, max_symbols: int = 50, max_trades: int = 3, use_ai: bool = False):
        """Run trading analysis with optional AI enhancement"""
        # Clear market data cache for fresh analysis cycle
        self._market_data_cache.clear()
        self._cycle_start_time = datetime.now(timezone.utc)

        # ── EXEC-003 SHOULD-FIX #1: poll outstanding order fills ────────────
        # Bookkeeping-only pass over previously SUBMITTED paper orders.
        # NEVER submits, cancels, or modifies orders; NEVER changes slot
        # accounting (OBS_001_SLOT_SEMANTICS_VERSION stays 1 — slots are
        # consumed on submit_order, unchanged); never raises into the
        # analysis cycle (worst case it logs a warning and continues).
        self.poll_order_fills()

        # ── REBAL-40-50-10: refresh swing-runner attribution for the cycle.
        # Read-only (broker orders + optional runner DBs); failures degrade
        # to fewer evidence sources and are logged, never raised.
        self.get_swing_runner_symbols(force_refresh=True)

        # ── OBS-001 Phase A: cycle bookkeeping (observability only) ─────────
        # cycle_id is used by decision_history and cycle_funnel to bind
        # multiple snapshots together. cycle_start is the timestamp used by
        # every per-symbol snapshot for this run.
        cycle_id = (
            f"cycle_{self.session_id or 'LOCAL'}_"
            f"{self._cycle_start_time.strftime('%Y-%m-%dT%H-%M-%S')}"
        )
        cycle_start_iso = self._cycle_start_time.isoformat()
        # Per-cycle funnel counters. These reflect CURRENT runtime behavior;
        # pre_rank_actionable_count is intentionally NOT tracked (no active
        # pre-rank gate in current code).
        obs_001_cycle_stats = {
            "analyzed_count": 0,                       # symbols that completed L1 analysis
            "strategy_eligible_count": 0,              # BUY or SELL signal produced
            "ranked_candidate_count": 0,               # added to buy_candidates
            "execution_attempt_count": 0,              # execute_trade called
            "execution_blocked_count": 0,               # execute_trade returned False
            "order_submission_attempt_count": 0,        # submit_order reached
            "order_submitted_count": 0,                 # submit_order returned an order
            "order_failed_count": 0,                   # submit_order raised/returned None
            "not_attempted_count": 0,                   # ranked but never reached execute_trade
            "not_attempted_reason": None,               # 'slots_filled' when applicable
        }
        # Snapshot accumulator. Each entry is {symbol, snapshot_dict,
        # persistence_state}. Persistence happens IMMEDIATELY in
        # run_analysis (as soon as each symbol's terminal outcome is
        # known) via _persist_obs_001_decision_snapshot, guarded by
        # UNIQUE(cycle_id, symbol).
        obs_001_pending_snapshots: Dict[str, Dict] = {}

        # OBS-001 Phase A: capture cycle-start baseline once for the
        # OBSERVED-ONLY baseline_diagnostics block. Captured here so it
        # reflects the state at cycle start (before any execute_trade
        # call for this cycle alters it). Per-symbol updates are
        # layered on top in _persist_obs_001_decision_snapshot.
        obs_001_baseline_diagnostics: Optional[Dict] = None
        try:
            baseline = self._capture_baseline_observed_state()
            obs_001_baseline_diagnostics = {
                "captured_at_cycle_start": cycle_start_iso,
                "baseline_state_id": cycle_id,
                "trade_cooldowns_active": {},
                "internal_bot_bookkeeping": {
                    "trades_executed_this_cycle": getattr(self, "_last_loop_trades", 0),
                },
                "_label":
                    "OBSERVED-ONLY: for future pre-rank analysis. "
                    "Phase A does NOT use this as a trading gate.",
                **baseline,
            }
        except Exception as e:
            logging.debug(f"OBS-001 baseline_diagnostics capture failed: {e}")

        # Log market regime at start of analysis
        if self.enable_regime_filter:
            try:
                regime = self.get_current_market_regime()
                logging.info(f"📊 Market Regime: {regime.get('regime', 'UNKNOWN')} (ADX: {regime.get('adx', 0):.1f})")
            except Exception as e:
                logging.debug(f"Could not get regime: {e}")

        # Determine AI usage: check for rate limits, then use provided parameter
        if use_ai is not None:
            # Explicit parameter provided - respect rate limits
            ai_enabled = use_ai and not self.rate_limit_detected
        else:
            # Auto-determine: try to re-enable if appropriate, otherwise use current state
            if self._should_retry_ai():
                ai_enabled = self.ai.is_configured
            else:
                ai_enabled = self.ai.is_configured and not self.rate_limit_detected

        rate_limit_status = " (RATE LIMITED)" if self.rate_limit_detected else ""
        logging.info(f"🔍 Starting analysis (max {max_symbols} symbols, max {max_trades} trades, AI: {ai_enabled}{rate_limit_status})")


        trades_executed = 0
        opportunities = 0
        ai_enhanced_trades = 0
        symbols_skipped_orders = 0
        symbols_skipped_cooldown = 0
        position_sells_executed = 0
        trades_executed_details = []  # Track trade details for summary
        self._current_trades_details = trades_executed_details  # Make accessible to execute_trade

        # SCORE-002: collect eligible BUY candidates first, then rank by
        # total_score DESC and execute only the top remaining max_trades.
        # No execution happens during the discovery/analysis loop.
        buy_candidates: List[Dict] = []

        # Track reasons for no trades
        no_trade_reasons = {
            'no_signal': 0,  # No buy/sell signal detected
            'weak_signal': 0,  # Signal too weak
            'conflicted_signal': 0,  # AI conflicts with technical analysis
            'no_data': 0,  # No market data available
            'max_trades_reached': 0,  # Already hit max trades
            'drawdown_protection': 0,  # Paused due to max drawdown
        }

        # Check max drawdown protection BEFORE trading
        if self.enable_drawdown_protection:
            should_pause, current_drawdown, peak_value = self.check_drawdown_protection()
            if should_pause:
                logging.warning(f"🛑 TRADING PAUSED: Max drawdown {current_drawdown:.1f}% exceeded (max: {self.max_drawdown_pct}%)")
                logging.warning(f"   Peak: ${peak_value:,.2f} | Current: ${self.get_portfolio_total_value():,.2f}")
                print(f"\n🛑 MAX DRAWDOWN TRIGGERED - TRADING PAUSED")
                print(f"   Current Drawdown: {current_drawdown:.1f}%")
                print(f"   Max Allowed: {self.max_drawdown_pct}%")
                print(f"   Peak Portfolio: ${peak_value:,.2f}")
                print(f"   Current Portfolio: ${self.get_portfolio_total_value():,.2f}")
                print(f"\n   ⚠️ Trading will remain paused until portfolio recovers to new peak")
                no_trade_reasons['drawdown_protection'] = 1
                # Return early - no trading allowed
                return {
                    'trades_executed': 0,
                    'opportunities': 0,
                    'reasons': no_trade_reasons,
                    'paused': True,
                    'drawdown': current_drawdown
                }
            elif current_drawdown > 0:
                logging.info(f"📉 Current Drawdown: {current_drawdown:.1f}% (Peak: ${peak_value:,.2f})")

        # Check daily loss limit BEFORE trading
        if self.enable_daily_loss_limit:
            should_pause_daily, daily_loss, starting_value = self.check_daily_loss_limit()
            if should_pause_daily:
                logging.warning(f"🛑 TRADING PAUSED: Daily loss {daily_loss:.1f}% exceeded (max: {self.daily_loss_limit_pct}%)")
                logging.warning(f"   Starting: ${starting_value:,.2f} | Current: ${self.get_portfolio_total_value():,.2f}")
                print(f"\n🛑 DAILY LOSS LIMIT TRIGGERED - TRADING PAUSED FOR TODAY")
                print(f"   Daily Loss: {daily_loss:.1f}%")
                print(f"   Max Allowed: {self.daily_loss_limit_pct}%")
                print(f"   Starting Value: ${starting_value:,.2f}")
                print(f"   Current Value: ${self.get_portfolio_total_value():,.2f}")
                print(f"\n   ⚠️ Trading will resume tomorrow")
                no_trade_reasons['drawdown_protection'] = 1
                return {
                    'trades_executed': 0,
                    'opportunities': 0,
                    'reasons': no_trade_reasons,
                    'paused': True,
                    'daily_loss': daily_loss
                }
            elif daily_loss > 0:
                logging.info(f"📊 Daily Loss: {daily_loss:.1f}% (Starting: ${starting_value:,.2f})")

        # Perform portfolio analysis before trading
        logging.info("📊 Pre-trading portfolio analysis...")
        portfolio_analysis = self.analyze_portfolio()
        if portfolio_analysis:
            self.execute_portfolio_actions(portfolio_analysis)

        # Analyze current positions for selling opportunities
        logging.info("\n🔍 Analyzing current positions for selling...")
        positions_analyzed = 0
        positions_skipped_cooldown = 0

        # Get initial position count for cooldown tracking
        try:
            all_positions = self.trading_client.get_all_positions()
            total_positions = len([p for p in all_positions if float(p.qty) > 0 and float(p.market_value) >= 50])
            positions_in_cooldown = sum(1 for p in all_positions
                                      if float(p.qty) > 0 and float(p.market_value) >= 50
                                      and self.is_position_sell_in_cooldown(p.symbol, cooldown_minutes=30))
            positions_analyzed = total_positions - positions_in_cooldown
            positions_skipped_cooldown = positions_in_cooldown

            if positions_skipped_cooldown > 0:
                logging.info(f"   ⏰ {positions_skipped_cooldown} positions in sell-analysis cooldown (30 minutes)")
        except:
            pass

        sell_candidates = self.analyze_current_positions_for_selling(use_ai=ai_enabled)

        # Execute position sells before looking for new buys
        for candidate in sell_candidates:
            if position_sells_executed >= max_trades:
                logging.info(f"   ⏹️  Max trades reached, remaining sell candidates queued")
                break

            logging.info(f"\n💰 EXECUTING POSITION SELL: {candidate['symbol']}")
            logging.info(f"   📊 Type: {candidate['sell_type']} ({candidate['sell_qty']}/{candidate['current_qty']} shares)")
            logging.info(f"   🎯 Confidence: {candidate['confidence']}%")
            logging.info(f"   💹 Current P&L: {candidate['unrealized_plpc']:+.1f}%")

            # Create sell analysis for execute_trade
            sell_analysis = {
                'symbol': candidate['symbol'],
                'signal': 'SELL',
                'signal_strength': 'STRONG' if candidate['confidence'] >= 70 else 'MEDIUM',
                'price': candidate['price'],
                'rsi': candidate['technical_analysis']['rsi'],
                'sma_fast': candidate['technical_analysis']['sma_fast'],
                'sma_slow': candidate['technical_analysis']['sma_slow'],
                'ai_insight': candidate.get('ai_reason', ''),
                'position_sell_qty': candidate['sell_qty']  # Override quantity for position sells
            }

            if self.execute_trade(sell_analysis):
                position_sells_executed += 1
                trades_executed += 1
                logging.info(f"   ✅ Position sell executed successfully")
            else:
                logging.info(f"   ❌ Position sell failed")

            time.sleep(1)  # Rate limiting

        # Update max_trades for remaining buy opportunities
        remaining_trades = max_trades - trades_executed
        if remaining_trades <= 0:
            logging.info(f"\n🏁 All {max_trades} trades used for position management")
            # Still do the final summary - no symbol analysis done
            print(f"📈 Symbols Analyzed: 0 researched, 0 skipped (pending orders), 0 skipped (cooldown)")
            if position_sells_executed > 0:
                print(f"💰 Position Management: {position_sells_executed} position sells executed")
            logging.info(f"📈 Symbols Analyzed: 0 researched, 0 skipped (pending orders), 0 skipped (cooldown)")
            if position_sells_executed > 0:
                logging.info(f"💰 Position Management: {position_sells_executed} position sells executed")

            return

        # Position Rotation: Check if we should sell weak positions to buy better opportunities
        if self.enable_rotation and remaining_trades > 0:
            try:
                # First, collect some buy candidates to compare
                temp_candidates = []
                symbols = self._get_rolling_ticker_list(20)  # Quick scan of 20 symbols

                for symbol in symbols[:20]:
                    if self.has_pending_orders(symbol):
                        continue
                    if self.is_in_research_cooldown(symbol, cooldown_minutes=240):
                        continue

                    analysis = self.analyze_symbol(symbol, use_ai=False)
                    # SCORE-002: rotation preview collects all eligible BUY
                    # candidates; the previous score-derived quick-filter
                    # was a BUY exclusion and was removed by SCORE-002.
                    # was a score-derived gate. The real rotation guard is
                    # `score_diff >= rotation_threshold` in
                    # `evaluate_rotation`, which compares total_score between
                    # candidates and positions and is preserved.
                    if analysis and analysis.get('signal') == 'BUY':
                        temp_candidates.append(analysis)

                # Evaluate rotation
                if temp_candidates:
                    rotation_sells = self.evaluate_rotation(temp_candidates)

                    if rotation_sells:
                        rotation = rotation_sells[0]
                        logging.info(f"\n🔄 ROTATION TRIGGERED: Selling {rotation['symbol']} → Buying {rotation['replace_with']}")

                        # Execute the sell
                        sell_analysis = {
                            'symbol': rotation['symbol'],
                            'signal': 'SELL',
                            'signal_strength': 'MEDIUM',
                            'price': 0,
                            'rsi': 50,
                            'sma_fast': 0,
                            'sma_slow': 0,
                            'ai_insight': rotation['reason'],
                            'position_sell_qty': rotation['sell_qty']
                        }

                        if self.execute_trade(sell_analysis):
                            trades_executed += 1
                            remaining_trades -= 1
                            logging.info(f"   ✅ Rotation sell executed")

                            # Now execute the buy
                            buy_analysis = None
                            for c in temp_candidates:
                                if c.get('symbol') == rotation['replace_with']:
                                    buy_analysis = c
                                    break

                            if buy_analysis and remaining_trades > 0:
                                if self.execute_trade(buy_analysis):
                                    trades_executed += 1
                                    logging.info(f"   ✅ Rotation buy executed")
                                remaining_trades -= 1

                            time.sleep(1)
            except Exception as e:
                logging.debug(f"Rotation evaluation failed: {e}")

        logging.info(f"\n🔍 Looking for new opportunities ({remaining_trades} trades remaining)...")
        max_trades = remaining_trades  # Update for the buy loop

        # Get tickers - use rolling list of all US symbols (no AI)
        # Filter out: portfolio positions, pending orders, and recently researched (60-min cooldown)
        logging.info(f"🔍 Ticker selection: ai_enabled={ai_enabled}, is_configured={self.ai.is_configured}, use_ai_sel={self.use_ai_for_ticker_selection}")
        if ai_enabled and self.ai.is_configured and self.use_ai_for_ticker_selection:
            # AI-based selection (rarely used now)
            logging.info("🧠 Getting AI-recommended tickers based on portfolio analysis...")
            try:
                symbols = self.get_ai_recommended_tickers(portfolio_analysis)
            except Exception as e:
                logging.warning(f"⚠️ AI ticker recommendation failed: {e}")
                symbols = self._get_rolling_ticker_list(max_symbols)
        else:
            # Rolling ticker list - just get all symbols not in cooldown
            symbols = self._get_rolling_ticker_list(max_symbols)

        if not symbols:
            logging.error("❌ No symbols available")
            return

        # Create AI market summary if enabled
        if ai_enabled and self.ai.is_configured and self.use_ai_for_market_summary:
            try:
                import asyncio
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                market_summary = loop.run_until_complete(self.ai.create_market_summary(symbols[:5]))
                loop.close()

                logging.info("\n" + "="*60)
                logging.info("🧠 AI MARKET ANALYSIS SUMMARY")
                logging.info("="*60)
                logging.info(f"📊 Overall Sentiment: {market_summary.get('overall_sentiment', 'neutral').upper()}")
                if 'key_trends' in market_summary:
                    logging.info(f"🔍 Key Trends: {', '.join(market_summary['key_trends'])}")
                if 'risk_factors' in market_summary:
                    logging.info(f"⚠️  Risk Factors: {', '.join(market_summary['risk_factors'])}")
                logging.info("="*60)

            except Exception as e:
                logging.warning(f"⚠️  AI market summary failed: {e}")

        # ALPACA-DATA-PLAN basic mode: one batched prefetch per cycle.
        self._prefetch_cycle_bars(symbols)

        for i, symbol in enumerate(symbols, 1):
            try:
                logging.info(f"📊 Analyzing {symbol}")
                self.symbols_processed += 1

                if i % 10 == 0:
                    skipped_total = symbols_skipped_orders + symbols_skipped_cooldown
                    logging.info(f"📊 Progress: {i}/{len(symbols)} symbols ({skipped_total} skipped), {opportunities} opportunities, {trades_executed} trades")

                # Skip research if there are pending orders for this symbol
                if self.has_pending_orders(symbol):
                    symbols_skipped_orders += 1
                    logging.debug(f"⏭️  {symbol}: Skipping research - pending order exists")
                    continue

                # Sequential analysis - no cooldown needed
                # Use multi-timeframe analysis if enabled
                if self.enable_multi_timeframe:
                    analysis = self.analyze_multi_timeframe(symbol, use_ai=ai_enabled)
                else:
                    analysis = self.analyze_symbol(symbol, use_ai=ai_enabled)

                # OBS-001 Phase A: count every symbol that completed L1.
                obs_001_cycle_stats["analyzed_count"] += 1

                # Save analysis result
                if analysis:
                    self.save_analysis_to_db(symbol, analysis)

                # Apply liquidity filter - skip illiquid stocks for BUY signals
                if analysis and analysis.get('signal') == 'BUY':
                    self._apply_outer_liquidity_filter(symbol, analysis)

                # Apply sector rotation filter - prefer stocks in strong sectors
                if analysis and analysis.get('signal') == 'BUY' and self.enable_sector_filter:
                    # Check if this is a sector ETF we're analyzing
                    sector = self.get_sector_for_symbol(symbol)
                    if sector and sector in self.sector_rotation_scores:
                        sector_score = self.sector_rotation_scores.get(sector, 0)
                        # If sector is underperforming SPY by > 2%, downgrade signal
                        if sector_score < -2:
                            analysis['signal'] = 'HOLD'
                            analysis['signal_strength'] = 'WEAK'
                            analysis['sector_warning'] = f"Sector {self.SECTOR_ETFS.get(sector, sector)} underperforming ({sector_score:+.1f}% vs SPY)"
                            logging.debug(f"⏭️ {symbol}: Sector {sector} underperforming - {sector_score:+.1f}%")
                if not analysis:
                    # Check why - no data vs no signal
                    df = self.get_market_data(symbol)
                    if df is None or len(df) < self.sma_slow:
                        logging.debug(f"   ⏭️  {symbol}: ❌ No market data (needs {self.sma_slow} bars)")
                        no_trade_reasons['no_data'] += 1

                        # MKT-CACHE-001: classify this no-data outcome and
                        # write/update the persistent cache. The new token
                        # scheme distinguishes:
                        #   - market_data_cached_* when the eligibility cache
                        #     already had an unexpired row (skip, no API call)
                        #   - market_data_not_in_feed (Alpaca responded but
                        #     symbol absent / 0 bars)
                        #   - market_data_insufficient_bars (some bars but <30)
                        #   - market_data_api_exception (transient; not cached)
                        score_error_reason = "no_market_data"  # fallback
                        try:
                            from core.market_data_eligibility import cache_outcome
                            cache_decision = getattr(
                                self, "_last_market_data_cache_decision", None
                            )
                            cache_outcome_state = getattr(
                                self, "_last_market_data_outcome", None
                            )

                            if cache_decision is not None and cache_decision.should_skip:
                                # Cache hit: emit the cached-skip token and
                                # do NOT re-write the cache (the existing row
                                # is still active).
                                score_error_reason = (
                                    cache_decision.score_error_reason
                                    or "no_market_data"
                                )
                            else:
                                # Fresh failure: classify and write.
                                outcome = cache_outcome_state or {}
                                token = cache_outcome(
                                    db=self.db,
                                    symbol=symbol,
                                    bars_returned=outcome.get("bars_returned"),
                                    required_bars=self.sma_slow,
                                    first_bar_timestamp=outcome.get(
                                        "first_bar_timestamp"
                                    ),
                                    latest_bar_timestamp=outcome.get(
                                        "latest_bar_timestamp"
                                    ),
                                    barset_key_present=bool(
                                        outcome.get("barset_key_present")
                                    ),
                                )
                                if token is not None:
                                    score_error_reason = token
                                # Sufficient data clears the cache row;
                                # but the bot just verified df is None or
                                # len(df) < sma_slow, so this branch
                                # normally records a non-OK outcome.
                        except Exception as _cache_err:
                            logging.debug(
                                f"MKT-CACHE-001 main-loop classify failed "
                                f"for {symbol}: {_cache_err}"
                            )

                        # OBS-002: persist a SKIPPED_INVALID_DATA row so
                        # decision_history coverage equals analyzed_count.
                        try:
                            self._persist_skipped_terminal_decision(
                                symbol,
                                cycle_id=cycle_id,
                                cycle_start_iso=cycle_start_iso,
                                outcome="SKIPPED_INVALID_DATA",
                                primary_reason=(
                                    f"no market data (needs {self.sma_slow} bars)"
                                ),
                                baseline_diagnostics=obs_001_baseline_diagnostics,
                                # SCORE-002 + MKT-CACHE-001: distinguish
                                # upstream no-data causes (cache hit /
                                # not-in-feed / insufficient-bars /
                                # api-exception) from downstream indicator
                                # validation failures so dashboards can
                                # group by root cause without log-mining.
                                score_error_reason=score_error_reason,
                            )
                        except Exception as e:
                            logging.debug(
                                f"OBS-002 no-data persist failed for {symbol}: {e}"
                            )
                    else:
                        # Has data but no signal (RSI not in buy/sell zone)
                        df = self.calculate_indicators(df)
                        latest = df.iloc[-1]
                        rsi = latest['RSI']
                        sma_fast = latest[f'SMA_{self.sma_fast}']
                        sma_slow = latest[f'SMA_{self.sma_slow}']
                        macd = latest.get('MACD', 0)
                        macd_sig = latest.get('MACD_signal', 0)
                        if pd.isna(macd): macd = 0
                        if pd.isna(macd_sig): macd_sig = 0

                        # Get other indicators for one-line summary
                        bb_upper = latest.get('BB_upper', 0)
                        bb_lower = latest.get('BB_lower', 0)
                        vwap_dist = latest.get('vwap_distance', 0)
                        if pd.isna(vwap_dist): vwap_dist = 0
                        price = latest.get('close', 0)

                        # Calculate BB position
                        if bb_upper and bb_lower and price > 0:
                            bb_pos = ((price - bb_lower) / (bb_upper - bb_lower)) * 100
                        else:
                            bb_pos = 50

                        # Handle missing RSI
                        if pd.isna(rsi):
                            rsi = 50  # Neutral

                        # Calculate signal score from scratch (0-100, 50=neutral)
                        rsi_score = 0
                        if rsi < 30:
                            rsi_score = 25 * (1 - rsi / 30)
                        elif rsi < 50:
                            rsi_score = 12.5 * (1 - (rsi - 30) / 20)
                        elif rsi < 70:
                            rsi_score = -12.5 * ((rsi - 50) / 20)
                        else:
                            rsi_score = -25 * min(1, (rsi - 70) / 30)

                        sma_score = 0
                        if sma_fast > sma_slow:
                            sma_pct = ((sma_fast - sma_slow) / sma_slow) * 100
                            sma_score = min(25, sma_pct * 5)
                        elif sma_fast < sma_slow:
                            sma_pct = ((sma_slow - sma_fast) / sma_slow) * 100
                            sma_score = -min(25, sma_pct * 5)

                        macd_hist_val = latest.get('MACD_histogram', 0)
                        if pd.notna(macd_hist_val) and price > 0:
                            macd_score = max(-25, min(25, (macd_hist_val / price) * 5000))
                        else:
                            macd_score = 0

                        bb_score = 25 - (bb_pos / 2)  # Lower band = bullish (+25), upper = bearish (-25)

                        # Calculate regime_score based on market regime
                        regime_score = 0
                        try:
                            if hasattr(self, '_current_regime'):
                                regime = self._current_regime.get('regime', 'UNKNOWN')
                                adx = self._current_regime.get('adx', 0)
                                if regime == 'TRENDING_BULLISH':
                                    regime_score = 10  # Boost in bullish trend
                                elif regime == 'TRENDING_BEARISH':
                                    regime_score = -10  # Penalty in bearish trend
                                elif regime == 'RANGING':
                                    regime_score = 0
                                # Strong trend (ADX > 25) modifies score
                                if adx > 25:
                                    regime_score = regime_score * (adx / 25)
                        except:
                            pass

                        # Catalyst score - check for gap ups and momentum
                        catalyst_score = 0
                        try:
                            if len(df) >= 2:
                                prev_close = df.iloc[-2]['close']
                                gap = (price - prev_close) / prev_close * 100 if prev_close > 0 else 0
                                if gap > 5:
                                    catalyst_score = 15  # Strong gap up
                                elif gap > 2:
                                    catalyst_score = 8   # Moderate gap up
                                # Volume surge check
                                if len(df) >= 20:
                                    avg_vol = df['volume'].tail(20).mean()
                                    curr_vol = df.iloc[-1]['volume']
                                    if curr_vol > avg_vol * 2:
                                        catalyst_score += 10
                        except:
                            pass

                        # Calculate total score with regime and catalyst
                        total = rsi_score + sma_score + macd_score + bb_score + regime_score + catalyst_score

                        # Build buy_criteria for this analysis.
                        # SCORE-002: the first entry is a *rank disclosure*,
                        # not a gate. total_score ranks otherwise eligible
                        # candidates; it does not gate BUY eligibility.
                        vol_ratio = latest.get('volume_ratio', None)
                        macd_hist = latest.get('MACD_histogram', 0)
                        buy_criteria = [
                            {
                                'name': 'Score',
                                'passed': None,
                                'kind': 'rank',
                                'detail': f'{total:.0f}/100',
                            },
                            {
                                'name': 'RSI not overbought',
                                'passed': bool(rsi < 70),
                                'detail': f'{rsi:.1f}',
                            },
                            {
                                'name': 'SMA uptrend',
                                'passed': bool(sma_fast > sma_slow),
                                'detail': 'uptrend' if sma_fast > sma_slow else 'downtrend',
                            },
                            {
                                'name': 'MACD positive',
                                'passed': bool(macd_hist is not None and macd_hist > 0),
                                'detail': f'{macd_hist:.3f}' if macd_hist is not None else 'N/A',
                            },
                        ]
                        if vol_ratio is not None:
                            buy_criteria.append({
                                'name': 'Volume ≥ avg',
                                'passed': bool(float(vol_ratio) >= 1.0),
                                'detail': f'{float(vol_ratio):.2f}x',
                            })

                        # SCORE-002: rank entries (passed=None) are
                        # excluded from failed_criteria.
                        failed_criteria = [
                            c['name'] for c in buy_criteria
                            if c.get('passed') is False
                        ]
                        passes_all = all(
                            c.get('passed') is True
                            for c in buy_criteria
                            if c.get('kind') != 'rank'
                        ) and any(
                            c.get('kind') != 'rank' for c in buy_criteria
                        )

                        # One-line summary: Symbol | Price | RSI | MACD | BB% | VWAP% | Score
                        logging.info(f"   📊 {symbol}: ${price:.2f} | RSI:{rsi:.0f} | MACD:{macd:+.2f} | BB:{bb_pos:.0f}% | VWAP:{vwap_dist:+.1f}% | Score:{total:.0f}/100")
                        # OBS-002 PART 3 NaN hardening: if any component
                        # produced a NaN (the historical "cannot convert
                        # float NaN to integer" failure), do NOT raise.
                        # Convert to a SKIPPED_INVALID_DATA path with a
                        # truthful primary_reason. This is the minimum
                        # hardening: a single NaN-guard that preserves
                        # OBS-001 coverage for every analyzed symbol.
                        nan_reason = None
                        for _n, _v in (
                            ("rsi", rsi), ("sma_fast", sma_fast),
                            ("sma_slow", sma_slow),
                            ("macd", macd), ("bb_pos", bb_pos),
                            ("total", total),
                        ):
                            try:
                                if pd.isna(_v):
                                    nan_reason = (
                                        f"NaN in fallback score compute "
                                        f"({_n} is NaN)"
                                    )
                                    break
                            except (TypeError, ValueError):
                                continue
                        if nan_reason is not None:
                            try:
                                self._persist_skipped_terminal_decision(
                                    symbol,
                                    cycle_id=cycle_id,
                                    cycle_start_iso=cycle_start_iso,
                                    outcome="SKIPPED_INVALID_DATA",
                                    primary_reason=nan_reason,
                                    analysis={"price": price, "rsi": rsi},
                                    baseline_diagnostics=obs_001_baseline_diagnostics,
                                    # SCORE-002: the NaN-guard in the
                                    # fallback score path identified a
                                    # specific indicator that was NaN
                                    # (e.g. ``bb_pos is NaN``). Tag the
                                    # row with ``fallback_nan`` so the
                                    # downstream diagnostic dashboard
                                    # can split these from the strict
                                    # ``_score_components`` failures
                                    # above.
                                    score_error_reason="fallback_nan",
                                )
                            except Exception as e:
                                logging.debug(
                                    f"OBS-002 NaN persist failed for {symbol}: {e}"
                                )
                            no_trade_reasons['no_data'] += 1
                            continue
                        self.db.save_analysis_result(symbol, {
                            'price': price, 'total_score': int(total), 'signal': 'HOLD',
                            'rsi': rsi, 'rsi_score': rsi_score, 'sma_score': sma_score,
                            'macd_score': macd_score, 'bb_score': bb_score,
                            'vwap_score': vwap_dist, 'regime_score': regime_score,
                            'catalyst_score': catalyst_score,
                            'buy_criteria': buy_criteria,
                            'passes_all_buy_criteria': passes_all,
                        })
                        # OBS-002: this fallback path produces a valid
                        # HOLD analysis; persist a SKIPPED_INVALID_DATA
                        # decision_history row (score_invalid_data=True)
                        # to keep analyzed_count == dh_count for this
                        # symbol. We do NOT claim HOLD_INELIGIBLE here
                        # because no strategy-gate evaluation actually
                        # ran — analyze_*() returned None.
                        try:
                            self._persist_skipped_terminal_decision(
                                symbol,
                                cycle_id=cycle_id,
                                cycle_start_iso=cycle_start_iso,
                                outcome="SKIPPED_INVALID_DATA",
                                primary_reason=(
                                    "analyze_symbol returned None "
                                    "(fallback HOLD score saved but "
                                    "no real strategy-gate evaluation)"
                                ),
                                analysis={
                                    "price": price,
                                    "rsi": rsi,
                                    "sma_fast": sma_fast,
                                    "sma_slow": sma_slow,
                                    "rsi_score": rsi_score,
                                    "sma_score": sma_score,
                                    "macd_score": macd_score,
                                    "bb_score": bb_score,
                                    "regime_score": regime_score,
                                    "catalyst_score": catalyst_score,
                                    "total_score": int(total),
                                },
                                baseline_diagnostics=obs_001_baseline_diagnostics,
                                # SCORE-002: forward the per-call
                                # ``_last_score_error_reason`` set by
                                # the analysis helpers (one of the
                                # ``SCORE_REASON_*`` tokens) so the
                                # dashboard can attribute each
                                # SKIPPED_INVALID_DATA row to a
                                # specific validation failure. The
                                # ``getattr`` default keeps the call
                                # safe for older test harnesses that
                                # bypass ``analyze_symbol`` entirely.
                                score_error_reason=(
                                    getattr(self, "_last_score_error_reason", None)
                                    or "score_components_unknown"
                                ),
                            )
                        except Exception as e:
                            logging.debug(
                                f"OBS-002 fallback persist failed for {symbol}: {e}"
                            )
                        no_trade_reasons['no_signal'] += 1
                    continue

                if analysis and analysis['signal'] in ['BUY', 'SELL']:
                    opportunities += 1
                    obs_001_cycle_stats["strategy_eligible_count"] += 1

                    # Check if we should skip due to weak signals
                    if analysis['signal_strength'] == "WEAK":
                        no_trade_reasons['weak_signal'] += 1
                        logging.info(
                            "%s | ⚠️ WEAK",
                            _format_hold_log_line(symbol, analysis),
                        )
                        # OBS-002: signal passed non-score gates but
                        # signal_strength is WEAK, so the symbol is NOT
                        # actionable for execution. Persist a
                        # HOLD_INELIGIBLE row. If a filter downgrade
                        # (liquidity/sector) is present, attach it to
                        # primary_reason for observability.
                        weak_reason = "weak signal strength (WEAK)"
                        if analysis.get("liquidity_warning"):
                            weak_reason += (
                                f"; liquidity_filter: "
                                f"{analysis['liquidity_warning']}"
                            )
                        elif analysis.get("sector_warning"):
                            weak_reason += (
                                f"; sector_filter: {analysis['sector_warning']}"
                            )
                        try:
                            self._persist_skipped_terminal_decision(
                                symbol,
                                cycle_id=cycle_id,
                                cycle_start_iso=cycle_start_iso,
                                outcome="HOLD_INELIGIBLE",
                                primary_reason=weak_reason,
                                analysis=analysis,
                                baseline_diagnostics=obs_001_baseline_diagnostics,
                            )
                        except Exception as e:
                            logging.debug(
                                f"OBS-002 WEAK persist failed for {symbol}: {e}"
                            )
                        continue
                    elif analysis['signal_strength'] == "CONFLICTED":
                        no_trade_reasons['conflicted_signal'] += 1
                        print(f"   ⏭️  {symbol}: ⚠️  AI conflicts with technical {analysis['signal']} signal")
                        # OBS-002: signal passed non-score gates but
                        # AI conflicts with technical — not actionable.
                        try:
                            self._persist_skipped_terminal_decision(
                                symbol,
                                cycle_id=cycle_id,
                                cycle_start_iso=cycle_start_iso,
                                outcome="HOLD_INELIGIBLE",
                                primary_reason=(
                                    "AI conflicts with technical signal "
                                    "(CONFLICTED); not actionable"
                                ),
                                analysis=analysis,
                                baseline_diagnostics=obs_001_baseline_diagnostics,
                            )
                        except Exception as e:
                            logging.debug(
                                f"OBS-002 CONFLICTED persist failed for {symbol}: {e}"
                            )
                        continue

                    # Enhanced logging with AI insights
                    ai_info = ""
                    if analysis.get('ai_insight'):
                        ai_info = f" | {analysis['ai_insight']}"
                        if analysis['signal_strength'] == "AI_ENHANCED":
                            ai_enhanced_trades += 1

                    # Enhanced decision logging
                    logging.info(f"\n🔍 {symbol} ANALYSIS COMPLETE:")
                    logging.info(f"   📊 Signal: {analysis['signal']} ({analysis['signal_strength']})")
                    logging.info(f"   💰 Price: ${analysis['price']:.2f}")
                    logging.info(f"   📈 RSI: {analysis['rsi']:.1f} | SMA Fast: ${analysis['sma_fast']:.2f} | SMA Slow: ${analysis['sma_slow']:.2f}")

                    # Log new Phase 2 metrics
                    vol_tier = analysis.get('volatility_tier', 'mid')
                    atr = analysis.get('atr_pct', 0)
                    cat_score = analysis.get('catalyst_score', 0)
                    catalysts = analysis.get('catalysts', [])
                    cat_str = f" ({', '.join(catalysts)})" if catalysts else ""
                    logging.info(f"   🎯 Vol: {vol_tier} (ATR: {atr:.1f}%) | 💥 Catalyst: +{cat_score}{cat_str}")

                    # Log liquidity/sector warnings if present
                    if analysis.get('liquidity_warning'):
                        logging.info(f"   💧 {analysis['liquidity_warning']}")
                    if analysis.get('sector_warning'):
                        logging.info(f"   🏛️  {analysis['sector_warning']}")

                    if analysis.get('ai_insight'):
                        logging.info(f"   🧠 AI Insight: {analysis['ai_insight']}")

                    if analysis['signal'] == 'BUY':
                        # SCORE-002: collect this eligible BUY candidate
                        # for ranking. Execution happens after the analysis
                        # loop completes (see "Execute ranked BUY candidates"
                        # block below). total_score is the rank key.
                        buy_candidates.append(analysis)
                        obs_001_cycle_stats["ranked_candidate_count"] += 1
                        logging.info(
                            f"   📋 Queued for ranking (eligible BUY, "
                            f"score={analysis.get('total_score', 0):.1f})"
                        )
                    elif analysis['signal'] == 'SELL':
                        # SCORE-002: SELL ranking is out of scope. SELL
                        # logic, SELL thresholds, and position-exit ordering
                        # are unchanged. Execute SELLs inline when a slot is
                        # available, matching the previous behavior.
                        if trades_executed < max_trades:
                            logging.info(f"   ➡️  Executing {analysis['signal']} trade...")
                            # OBS-001 Phase A: open the trace, run the
                            # real execute_trade, close the trace. Trading
                            # semantics are NOT modified — execute_trade
                            # is the SAME function called the SAME way as
                            # before OBS-001. The trace is populated by
                            # execute_trade itself at the EXACT location
                            # of each existing check (no duplicate runs,
                            # no added broker/API calls).
                            obs_001_cycle_stats["execution_attempt_count"] += 1
                            _obs_001_begin_attempt(symbol, "SELL")
                            symbol_state = self._capture_symbol_observed_state(symbol)
                            execute_returned = self.execute_trade(analysis)
                            exec_checks = _obs_001_finalize_attempt(execute_returned)
                            first_block = next(
                                (c["name"] for c in exec_checks
                                 if c.get("passed") is False), None,
                            )
                            first_reason = next(
                                (c.get("reason") for c in exec_checks
                                 if c.get("passed") is False), None,
                            )
                            obs_attempt_state = {
                                "current_state_at_attempt": symbol_state,
                                "checks": exec_checks,
                                "first_blocking_check": first_block,
                                "first_blocking_reason": first_reason,
                            }
                            obs_001_cycle_stats["execution_blocked_count"] += 0 if execute_returned else 1
                            obs_001_pending_snapshots[symbol] = {
                                "analysis": analysis,
                                "ranking_state": {"applicable": False},
                                "selection_state": {
                                    "attempted": True,
                                    "selection_attempted_at": datetime.now(timezone.utc).isoformat(),
                                    "slots_available_at_attempt": max_trades - trades_executed,
                                },
                                "execution_state": obs_attempt_state,
                                "order_state": {
                                    "submitted": False,    # finalized post-loop via _finalize_obs_001_order
                                    "submit_attempted": False,
                                },
                                "_cycle_baseline_diagnostics": obs_001_baseline_diagnostics,
                            }
                            # OBS-001 Phase A: persist immediately so the
                            # decision_history row is durable before the
                            # cycle continues. The UNIQUE(cycle_id, symbol)
                            # constraint prevents duplicate inserts.
                            try:
                                self._persist_obs_001_decision_snapshot(
                                    symbol=symbol,
                                    entry=obs_001_pending_snapshots[symbol],
                                    cycle_id=cycle_id,
                                    cycle_start_iso=cycle_start_iso,
                                )
                            except Exception as e:
                                logging.debug(
                                    f"OBS-001 immediate persist failed for {symbol}: {e}"
                                )
                            if execute_returned:
                                trades_executed += 1
                            time.sleep(1)  # Rate limiting
                        else:
                            logging.info(f"   ⏸️  Signal detected but max trades reached ({max_trades})")
                            no_trade_reasons['max_trades_reached'] += 1
                            # OBS-001: SELL not attempted because slots filled.
                            obs_001_pending_snapshots[symbol] = {
                                "analysis": analysis,
                                "ranking_state": {"applicable": False},
                                "selection_state": {
                                    "attempted": False,
                                    "selection_attempted_at": None,
                                    "slots_available_at_attempt": 0,
                                },
                                "execution_state": {},
                                "order_state": {"submitted": False, "submit_attempted": False},
                                "not_attempted": True,
                                "not_attempted_reason": "slots_filled",
                                "_cycle_baseline_diagnostics": obs_001_baseline_diagnostics,
                            }
                            # OBS-001 Phase A: persist immediately for
                            # not-attempted outcomes too — the symbol's
                            # terminal outcome is known now.
                            try:
                                self._persist_obs_001_decision_snapshot(
                                    symbol=symbol,
                                    entry=obs_001_pending_snapshots[symbol],
                                    cycle_id=cycle_id,
                                    cycle_start_iso=cycle_start_iso,
                                )
                            except Exception as e:
                                logging.debug(
                                    f"OBS-001 immediate persist failed for {symbol}: {e}"
                                )

                elif analysis:
                    # Has analysis but no actionable signal (HOLD)
                    # NOBUY-FIX-001 FIX 3: single formatter reads the real
                    # macd/bb_pos/vwap_distance/volatility_tier/atr_pct from
                    # the analysis result (no hardcoded bb_pos = 50).
                    logging.info(_format_hold_log_line(symbol, analysis))

                    # OBS-001 Phase A: persist HOLD outcome immediately.
                    # The terminal outcome (HOLD_INELIGIBLE) is known now;
                    # the symbol will not reach execute_trade in this cycle.
                    obs_001_pending_snapshots[symbol] = {
                        "analysis": analysis,
                        "ranking_state": {"applicable": False},
                        "selection_state": {
                            "attempted": False,
                            "selection_attempted_at": None,
                            "slots_available_at_attempt": 0,
                        },
                        "execution_state": {},
                        "order_state": {"submitted": False, "submit_attempted": False},
                        "_cycle_baseline_diagnostics": obs_001_baseline_diagnostics,
                    }
                    try:
                        self._persist_obs_001_decision_snapshot(
                            symbol=symbol,
                            entry=obs_001_pending_snapshots[symbol],
                            cycle_id=cycle_id,
                            cycle_start_iso=cycle_start_iso,
                        )
                    except Exception as e:
                        logging.debug(
                            f"OBS-001 immediate persist failed for {symbol}: {e}"
                        )
                else:
                    # No signal detected - show which criteria failed
                    no_trade_reasons['no_signal'] += 1
                    rsi = analysis['rsi']
                    sma_fast = analysis['sma_fast']
                    sma_slow = analysis['sma_slow']

                    # Determine what failed
                    failed_criteria = []
                    if sma_fast <= sma_slow:
                        failed_criteria.append(f"SMA bearish (Fast ${sma_fast:.2f} ≤ Slow ${sma_slow:.2f})")
                    if rsi >= self.rsi_buy_threshold:
                        failed_criteria.append(f"RSI not oversold ({rsi:.1f} ≥ {self.rsi_buy_threshold})")

                    # Check sell criteria too
                    if sma_fast >= sma_slow and rsi <= self.rsi_sell_threshold:
                        failed_criteria = [f"RSI not overbought ({rsi:.1f} ≤ {self.rsi_sell_threshold})"]

                    failure_msg = ", ".join(failed_criteria) if failed_criteria else f"No clear trend (RSI: {rsi:.1f})"

                    # Add multi-timeframe info if enabled
                    mt_msg = ""
                    if analysis.get('multi_timeframe') and analysis.get('hourly_signal'):
                        mt_msg = f" (Hourly: {analysis['hourly_signal']}, RSI: {analysis.get('hourly_rsi', 'N/A'):.1f})"
                    elif analysis.get('multi_timeframe') and not analysis.get('hourly_signal'):
                        mt_msg = " (Hourly: No signal)"

                    print(f"   ⏭️  {symbol}: ⊗ {failure_msg}{mt_msg}")

                time.sleep(0.1)  # API rate limiting

            except Exception as e:
                logging.error(f"❌ Error with {symbol}: {e}")
                self.errors_count += 1
                # OBS-002 PART 3 NaN hardening: even when the analysis
                # body throws (e.g. NaN-to-int in any indicator calc),
                # the symbol was already counted in analyzed_count. We
                # MUST persist one SKIPPED_INVALID_DATA row so the
                # invariant `analyzed_count == decision_history rows`
                # holds for normally completed cycles. Without this
                # call, the symbol would silently disappear from OBS
                # observability — exactly the gap the diagnostic
                # identified.
                try:
                    self._persist_skipped_terminal_decision(
                        symbol,
                        cycle_id=cycle_id,
                        cycle_start_iso=cycle_start_iso,
                        outcome="SKIPPED_INVALID_DATA",
                        primary_reason=(
                            f"analysis-body exception: {type(e).__name__}: "
                            f"{str(e)[:120]}"
                        ),
                        analysis={"signal": "HOLD", "signal_strength": "WEAK"},
                        baseline_diagnostics=obs_001_baseline_diagnostics,
                        # SCORE-002: this is the catch-all path that
                        # fires when an unexpected exception escaped the
                        # analyzer. Distinct from the strict
                        # score-component validation reasons so the
                        # dashboard can separate "data was bad" from
                        # "code crashed" without parsing primary_reason.
                        score_error_reason="analysis_body_exception",
                    )
                except Exception as persist_err:
                    logging.debug(
                        f"OBS-002 outer-except persist failed for "
                        f"{symbol}: {persist_err}"
                    )

        # ─────────────────────────────────────────────────────────────────
        # SCORE-002: Execute ranked BUY candidates
        #
        # At this point `buy_candidates` holds every eligible BUY candidate
        # produced by the analysis loop above. Eligibility is determined by
        # non-score strategy gates inside `analyze_symbol()` /
        # `analyze_multi_timeframe()`. We rank now and execute only the
        # top remaining `max_trades` slots, so a low-scoring eligible BUY
        # does not pre-empt a higher-scoring eligible BUY simply because
        # it was discovered first.
        # ─────────────────────────────────────────────────────────────────
        if buy_candidates:
            ranked = sorted(
                buy_candidates,
                key=lambda a: (
                    -float(a.get('total_score', 0.0)),
                    a.get('symbol', ''),
                ),
            )
            slots_remaining = max_trades - trades_executed
            chosen = ranked[: max(0, slots_remaining)]
            skipped = ranked[max(0, slots_remaining):]
            logging.info(
                f"\n📊 SCORE-002 RANKING: {len(ranked)} eligible BUY candidates "
                f"for {max(0, slots_remaining)} slot(s)"
            )
            # OBS-001 Phase A: compute candidate_rank for each ranked
            # candidate so the snapshot can record rank position.
            obs_001_ranked_symbols: Dict[str, Dict] = {}
            for rank, cand in enumerate(ranked, 1):
                obs_001_ranked_symbols[cand['symbol']] = {
                    "applicable": True,
                    "ranked_candidate": rank <= len(chosen),
                    "eligible_candidate_count": len(ranked),
                    "candidate_rank": rank,
                    "total_score": cand.get('total_score'),
                    "eligible_count_at_l3": len(ranked),
                }
                marker = "✅ EXEC" if rank <= len(chosen) else "⏸️  QUEUED"
                logging.info(
                    f"   #{rank:>2}  score={cand.get('total_score', 0):6.1f}  "
                    f"{cand.get('symbol', '?'):<6}  {marker}"
                )
            for cand in chosen:
                logging.info(
                    f"   ➡️  Executing BUY (ranked): {cand['symbol']} "
                    f"(score={cand.get('total_score', 0):.1f})"
                )
                # OBS-001 Phase A: capture snapshot around the unchanged
                # OBS-001 Phase A: open the trace, run the real
                # execute_trade, close the trace. Trading semantics
                # are NOT modified — execute_trade is the SAME
                # function called the SAME way as before OBS-001. The
                # trace is populated by execute_trade itself at the
                # EXACT location of each existing check (no duplicate
                # runs, no added broker/API calls).
                obs_001_cycle_stats["execution_attempt_count"] += 1
                _obs_001_begin_attempt(cand['symbol'], "BUY")
                symbol_state = self._capture_symbol_observed_state(cand['symbol'])
                execute_returned = self.execute_trade(cand)
                exec_checks = _obs_001_finalize_attempt(execute_returned)
                first_block = next(
                    (c["name"] for c in exec_checks
                     if c.get("passed") is False), None,
                )
                first_reason = next(
                    (c.get("reason") for c in exec_checks
                     if c.get("passed") is False), None,
                )
                obs_attempt_state = {
                    "current_state_at_attempt": symbol_state,
                    "checks": exec_checks,
                    "first_blocking_check": first_block,
                    "first_blocking_reason": first_reason,
                }
                obs_001_cycle_stats["execution_blocked_count"] += 0 if execute_returned else 1
                obs_001_pending_snapshots[cand['symbol']] = {
                    "analysis": cand,
                    "ranking_state": obs_001_ranked_symbols.get(cand['symbol'], {}),
                    "selection_state": {
                        "attempted": True,
                        "selection_attempted_at": datetime.now(timezone.utc).isoformat(),
                        "slots_available_at_attempt": max_trades - trades_executed,
                    },
                    "execution_state": obs_attempt_state,
                    "order_state": {
                        "submitted": False,    # finalized post-loop via _finalize_obs_001_orders
                        "submit_attempted": True,
                    },
                    "_execute_returned": execute_returned,
                    "_cycle_baseline_diagnostics": obs_001_baseline_diagnostics,
                }
                # OBS-001 Phase A: persist immediately so the
                # decision_history row is durable before the cycle
                # continues.
                try:
                    self._persist_obs_001_decision_snapshot(
                        symbol=cand['symbol'],
                        entry=obs_001_pending_snapshots[cand['symbol']],
                        cycle_id=cycle_id,
                        cycle_start_iso=cycle_start_iso,
                    )
                except Exception as e:
                    logging.debug(
                        f"OBS-001 immediate persist failed for {cand['symbol']}: {e}"
                    )
                if execute_returned:
                    trades_executed += 1
                time.sleep(1)  # Rate limiting
            # OBS-001: skipped (not_attempted) candidates
            for cand in skipped:
                obs_001_cycle_stats["not_attempted_count"] += 1
                obs_001_cycle_stats["not_attempted_reason"] = "slots_filled"
                obs_001_pending_snapshots[cand['symbol']] = {
                    "analysis": cand,
                    "ranking_state": obs_001_ranked_symbols.get(cand['symbol'], {}),
                    "selection_state": {
                        "attempted": False,
                        "selection_attempted_at": None,
                        "slots_available_at_attempt": 0,
                    },
                    "execution_state": {},
                    "order_state": {"submitted": False, "submit_attempted": False},
                    "not_attempted": True,
                    "not_attempted_reason": "slots_filled",
                    "_cycle_baseline_diagnostics": obs_001_baseline_diagnostics,
                }
                # OBS-001 Phase A: persist immediately for not-attempted
                # candidates too.
                try:
                    self._persist_obs_001_decision_snapshot(
                        symbol=cand['symbol'],
                        entry=obs_001_pending_snapshots[cand['symbol']],
                        cycle_id=cycle_id,
                        cycle_start_iso=cycle_start_iso,
                    )
                except Exception as e:
                    logging.debug(
                        f"OBS-001 immediate persist failed for {cand['symbol']}: {e}"
                    )
            if skipped:
                no_trade_reasons['max_trades_reached'] += len(skipped)

        # Enhanced completion summary
        ai_summary = f", {ai_enhanced_trades} AI-enhanced" if ai_enabled else ""
        # Print detailed trades executed in this session
        if trades_executed_details:
            print("\n" + "="*60)
            print(f"💼 TRADES EXECUTED THIS SESSION ({len(trades_executed_details)})")
            print("="*60)
            total_session_value = 0
            for i, trade in enumerate(trades_executed_details, 1):
                print(f"\n🔢 TRADE #{i}:")
                print(f"   🎢 {trade['action']} {trade['quantity']} shares of {trade['symbol']}")
                print(f"   💰 Price: ${trade['price']:.2f} | Total: ${trade['total_value']:,.2f}")
                print(f"   📈 RSI: {trade['rsi']:.1f} | Signal: {trade['signal_strength']}")
                if trade['ai_insight']:
                    print(f"   🧠 AI: {trade['ai_insight'][:60]}{'...' if len(trade['ai_insight']) > 60 else ''}")
                total_session_value += trade['total_value']
            print(f"\n💵 TOTAL SESSION TRADE VALUE: ${total_session_value:,.2f}")
            print("="*60)
        elif trades_executed == 0:
            print("\n🚫 NO TRADES EXECUTED THIS SESSION")

            # Show detailed reasons why no trades were executed
            reasons = []
            if no_trade_reasons['no_signal'] > 0:
                reasons.append(f"{no_trade_reasons['no_signal']} symbols had no buy/sell signals (RSI not in buy/sell zones)")
            if no_trade_reasons['weak_signal'] > 0:
                reasons.append(f"{no_trade_reasons['weak_signal']} signals were too weak to act on")
            if no_trade_reasons['conflicted_signal'] > 0:
                reasons.append(f"{no_trade_reasons['conflicted_signal']} had AI/technical conflicts")
            if no_trade_reasons['no_data'] > 0:
                reasons.append(f"{no_trade_reasons['no_data']} symbols had insufficient data")
            if no_trade_reasons['max_trades_reached'] > 0:
                reasons.append(f"{no_trade_reasons['max_trades_reached']} opportunities found after max trades reached")

            if reasons:
                print("   📋 Reasons:")
                for reason in reasons:
                    print(f"      • {reason}")
            else:
                print("   Market conditions did not meet trading criteria")

            # Show trading thresholds for reference
            print(f"\n   ⚙️  Current Trading Criteria:")
            print(f"      • Buy Signal: RSI < {self.rsi_buy_threshold} AND Fast SMA > Slow SMA")
            print(f"      • Sell Signal: RSI > {self.rsi_sell_threshold} AND Fast SMA < Slow SMA")
            print(f"      • Minimum Signal Strength: MEDIUM or higher")

        # Print session trade summary
        print("\n" + "="*60)
        print("🏁 TRADING SESSION SUMMARY")
        print("="*60)
        print(f"📊 Analysis Results: {opportunities} opportunities identified")
        print(f"💼 Trades Executed: {trades_executed} trades")
        if ai_enhanced_trades > 0:
            print(f"🧠 AI-Enhanced Trades: {ai_enhanced_trades}")
        symbols_researched = len(symbols) - symbols_skipped_orders - symbols_skipped_cooldown
        print(f"📈 Symbols Analyzed: {symbols_researched} researched, {symbols_skipped_orders} skipped (pending orders), {symbols_skipped_cooldown} skipped (cooldown)")
        if position_sells_executed > 0:
            print(f"💰 Position Management: {position_sells_executed} position sells executed")

        # Show position analysis stats if we have positions
        try:
            all_positions = self.trading_client.get_all_positions()
            total_positions = len([p for p in all_positions if float(p.qty) > 0 and float(p.market_value) >= 50])
            if total_positions > 0:
                positions_in_cooldown = sum(1 for p in all_positions
                                          if float(p.qty) > 0 and float(p.market_value) >= 50
                                          and self.is_position_sell_in_cooldown(p.symbol, cooldown_minutes=30))
                positions_analyzed = total_positions - positions_in_cooldown
                print(f"📊 Position Analysis: {positions_analyzed} analyzed, {positions_in_cooldown} skipped (sell cooldown)")
        except:
            pass

        # Store loop stats for continuous mode tracking
        self._last_loop_trades = trades_executed
        self._last_loop_opportunities = opportunities
        self._last_loop_trade_details = trades_executed_details

        # Also log for database
        logging.info("\n" + "="*60)
        logging.info("🏁 TRADING SESSION SUMMARY")
        logging.info("="*60)
        logging.info(f"📊 Analysis Results: {opportunities} opportunities identified")
        logging.info(f"💼 Trades Executed: {trades_executed} trades")
        if ai_enhanced_trades > 0:
            logging.info(f"🧠 AI-Enhanced Trades: {ai_enhanced_trades}")
        symbols_researched = len(symbols) - symbols_skipped_orders - symbols_skipped_cooldown
        logging.info(f"📈 Symbols Analyzed: {symbols_researched} researched, {symbols_skipped_orders} skipped (pending orders), {symbols_skipped_cooldown} skipped (cooldown)")

        # Final portfolio analysis
        logging.info("\n📊 POST-TRADING PORTFOLIO STATUS:")
        final_portfolio = self.analyze_portfolio()
        if final_portfolio:
            logging.info(f"💰 Total Value: ${final_portfolio['total_value']:,.2f}")
            logging.info(f"📈 Unrealized P&L: ${final_portfolio['total_unrealized_pnl']:,.2f}")
            logging.info(f"🎯 Win Rate: {final_portfolio['win_rate']:.1f}%")
            logging.info(f"📊 Total Positions: {final_portfolio['total_positions']}")
            logging.info(f"💵 Cash: ${final_portfolio['cash_available']:,.2f} ({final_portfolio['cash_percentage']:.1f}%)")
        logging.info("="*60)

        # ── OBS-001 Phase A: finalize snapshots + persist cycle_funnel ──────────
        # Each pending snapshot is built, attached to the analysis dict, and
        # upserted into analyzed_stocks.decision_snapshot. decision_history
        # gets EXACTLY ONE finalized row per (cycle_id, symbol) — guarded
        # by UNIQUE(cycle_id, symbol). cycle_funnel gets EXACTLY ONE row
        # for this cycle. None of these calls alters trading behavior.
        try:
            self._finalize_obs_001_snapshots(
                cycle_id=cycle_id,
                cycle_start_iso=cycle_start_iso,
                pending=obs_001_pending_snapshots,
                cycle_stats=obs_001_cycle_stats,
            )
        except Exception as e:
            logging.debug(f"OBS-001 snapshot finalization error (non-fatal): {e}")
    def _finalize_obs_001_snapshots(
        self,
        cycle_id: str,
        cycle_start_iso: str,
        pending: Dict[str, Dict],
        cycle_stats: Dict,
    ) -> None:
        """OBS-001 Phase A: persist cycle-level bookkeeping at cycle end.

        Per-symbol decision_history rows are finalized IMMEDIATELY in
        run_analysis as soon as each symbol's terminal outcome is known,
        via _persist_obs_001_decision_snapshot(). This function handles
        the remaining cycle-level work:

        1. Late-finalize any pending entries that have not yet been
           persisted (HOLD / not-eligible / not-attempted symbols whose
           terminal outcome is decided in run_analysis BEFORE any
           execute_trade call). The function uses an idempotency check:
           entries with `decision_snapshot` already set are skipped.

        2. Write exactly ONE cycle_funnel row for this cycle.

        Called once at end of run_analysis. Does not modify trading state.
        """
        if not self.db.is_available():
            return

        # 1. Late-finalize any pending entries that were not already
        #    finalized in run_analysis. idempotent: entries with a
        #    decision_snapshot already set are skipped.
        for symbol, entry in pending.items():
            if entry.get("decision_snapshot") is not None:
                continue
            try:
                self._persist_obs_001_decision_snapshot(
                    symbol=symbol,
                    entry=entry,
                    cycle_id=cycle_id,
                    cycle_start_iso=cycle_start_iso,
                )
            except Exception as e:
                logging.debug(
                    f"OBS-001 late finalize failed for {symbol}: {e}"
                )

        # 2. Insert EXACTLY ONE cycle_funnel row for this cycle.
        try:
            cycle_end_iso = datetime.now(timezone.utc).isoformat()
            order_submitted = 0
            order_failed = 0
            for symbol, entry in pending.items():
                snap = entry.get("decision_snapshot")
                if not snap:
                    continue
                outcome = (snap.get("decision") or {}).get("outcome", "")
                if outcome in ("BUY_ORDER_SUBMITTED", "SELL_ORDER_SUBMITTED"):
                    order_submitted += 1
                elif outcome in ("BUY_ORDER_FAILED", "SELL_ORDER_FAILED"):
                    order_failed += 1
            order_submission_attempt = order_submitted + order_failed
            self.db.insert_cycle_funnel({
                "cycle_id": cycle_id,
                "session_id": self.session_id,
                "cycle_start": cycle_start_iso,
                "cycle_end": cycle_end_iso,
                "analyzed_count": cycle_stats.get("analyzed_count", 0),
                "strategy_eligible_count": cycle_stats.get("strategy_eligible_count", 0),
                "ranked_candidate_count": cycle_stats.get("ranked_candidate_count", 0),
                "execution_attempt_count": cycle_stats.get("execution_attempt_count", 0),
                "execution_blocked_count": cycle_stats.get("execution_blocked_count", 0),
                "order_submission_attempt_count": order_submission_attempt,
                "order_submitted_count": order_submitted,
                "order_failed_count": order_failed,
                "not_attempted_count": cycle_stats.get("not_attempted_count", 0),
                "not_attempted_reason": cycle_stats.get("not_attempted_reason"),
                "bot_version": getattr(self, "bot_version", "2.1.0"),
                "schema_version": OBS_001_SCHEMA_VERSION,
            })
        except Exception as e:
            logging.debug(f"OBS-001 cycle_funnel insert failed: {e}")

    # ── DB-GROWTH-FIX: database growth controls ───────────────────────────
    # Observability-only helpers. They reduce the number of append-only
    # decision_history / decision_gate_evaluations rows written by the
    # continuous loop. They NEVER change trading behavior: no threshold,
    # score, eligibility gate, ranking, sizing, slot semantic, risk rule
    # or order handling is touched.
    #
    # Three independent mechanisms:
    #   1. Closed-market skip — per-symbol decision_history rows (and
    #      their normalized decision_gate_evaluations children) are not
    #      written while the US equity market is closed. analyzed_stocks
    #      and cycle_funnel keep being written as before.
    #   2. Unchanged-HOLD suppression — a HOLD decision whose observable
    #      state is unchanged versus the LAST persisted row for that
    #      symbol is not written again. There is no same-day heartbeat
    #      exception: an unchanged HOLD is skipped even when it would be
    #      the first row of the NY trading day.
    #   3. Nightly retention pruning — rows older than the retention
    #      window are deleted in small batches outside market hours.
    #
    # FAIL-SAFE CONTRACT: every lookup or comparison error results in the
    # FULL row being written. A failure may never cause a decision row to
    # be dropped.

    # Outcomes whose rows may be suppressed when nothing observable
    # changed. Only true HOLD decisions qualify — every non-HOLD
    # decision (order attempts, eligible-but-not-selected, blocked,
    # skipped-invalid-data) is always persisted in full.
    DB_GROWTH_SUPPRESSIBLE_OUTCOMES = frozenset({"HOLD_INELIGIBLE"})

    # Outcomes that are dropped while the market is closed.
    #
    # DB-GROWTH-FIX-4: the closed-market control is now OUTCOME
    # SPECIFIC. Only the two low-information outcomes are skipped while
    # the US equity market is closed:
    #
    #   * HOLD_INELIGIBLE      - a plain "no trade" decision
    #   * SKIPPED_INVALID_DATA - a fail-closed "no usable data" decision
    #
    # EVERY other outcome (BUY_ORDER_SUBMITTED, BUY_ORDER_FAILED,
    # BUY_ELIGIBLE_NOT_SELECTED, BUY_BLOCKED_DYNAMIC, SELL_* ...) is
    # ALWAYS persisted, closed market or not. Those rows carry the
    # trading-relevant evidence (order attempts, blocks, selections) and
    # their gate-evaluation / execution-check children; dropping them
    # would silently erase the audit trail of real trading decisions.
    DB_GROWTH_CLOSED_MARKET_SKIPPABLE_OUTCOMES = frozenset(
        {"HOLD_INELIGIBLE", "SKIPPED_INVALID_DATA"}
    )

    def _decision_history_writes_allowed(
        self, outcome: Optional[str] = None
    ) -> bool:
        """True when per-symbol decision_history rows may be written.

        When ``decision_history_market_hours_only`` is enabled AND the
        US equity market is closed, only the low-information outcomes
        in :attr:`DB_GROWTH_CLOSED_MARKET_SKIPPABLE_OUTCOMES` are
        skipped. Every BUY/SELL outcome is always written.

        Any error while consulting the calendar is treated as "allowed"
        (fail-safe: never lose a row because the clock could not be
        read).
        """
        if not getattr(self, "decision_history_market_hours_only", False):
            return True
        try:
            market_open = market_calendar.is_market_open()
        except Exception as e:
            logging.debug(
                f"DB-GROWTH-FIX: market calendar lookup failed; writing row: {e}"
            )
            return True
        if market_open:
            return True
        # Market closed.
        if outcome is None:
            # Unknown outcome: fail-safe, write the row.
            return True
        return outcome not in self.DB_GROWTH_CLOSED_MARKET_SKIPPABLE_OUTCOMES

    @staticmethod
    def _decision_state_fingerprint(snapshot: Optional[Dict]) -> Dict:
        """Extract the comparable decision state from an OBS-001 snapshot.

        The fingerprint covers exactly the facts the DB-GROWTH-FIX
        contract says must trigger a new row: the decision outcome, the
        signal, the strategy gates (name/applied/passed), the execution
        checks (name/applied/passed), the first blocking check and the
        total score.
        """
        snapshot = snapshot or {}
        decision = snapshot.get("decision") or {}
        eligibility = snapshot.get("strategy_eligibility") or {}
        scoring = snapshot.get("scoring") or {}
        checks = snapshot.get("execution_checks") or {}

        def _rows(items):
            out = []
            for item in (items or []):
                if not isinstance(item, dict):
                    continue
                name = item.get("name") or item.get("check_name") or item.get("gate_name")
                out.append((
                    str(name or ""),
                    bool(item.get("applied")),
                    item.get("passed"),
                ))
            return out

        return {
            "outcome": decision.get("outcome"),
            "signal": eligibility.get("signal"),
            "signal_strength": eligibility.get("signal_strength"),
            "strategy_eligible": bool(eligibility.get("strategy_eligible")),
            "gates": _rows(eligibility.get("gates")),
            "checks": _rows(checks.get("checks")),
            "first_blocking_check": checks.get("first_blocking_check"),
            "total_score": scoring.get("total_score"),
        }

    def _decision_state_is_unchanged(
        self, current: Optional[Dict], previous: Optional[Dict]
    ) -> bool:
        """True when the observable decision state did not change.

        Score comparison honours ``decision_snapshot_score_tolerance``:
        a score movement smaller than (or equal to) the tolerance still
        counts as unchanged. A missing score on either side counts as a
        change (fail-safe: write the row).
        """
        if not current or not previous:
            return False
        current_fp = self._decision_state_fingerprint(current)
        previous_fp = self._decision_state_fingerprint(previous)
        for key in (
            "outcome",
            "signal",
            "signal_strength",
            "strategy_eligible",
            "gates",
            "checks",
            "first_blocking_check",
        ):
            if current_fp.get(key) != previous_fp.get(key):
                return False
        current_score = current_fp.get("total_score")
        previous_score = previous_fp.get("total_score")
        if current_score is None or previous_score is None:
            return current_score is None and previous_score is None
        try:
            tolerance = float(getattr(self, "decision_snapshot_score_tolerance", 1.0))
            return abs(float(current_score) - float(previous_score)) <= tolerance
        except (TypeError, ValueError):
            return False

    def _should_suppress_decision_row(self, symbol: str, snapshot: Optional[Dict]) -> bool:
        """True when this decision row may be skipped (unchanged HOLD).

        Rules:
          * Only plain HOLD outcomes are suppressible. BUY, SELL and
            every other non-HOLD outcome is ALWAYS persisted.
          * The comparison is made ONLY against the last stored
            decision_history row for that symbol.
          * The observable state must be unchanged versus that row.
          * There is NO same-day heartbeat exception: an unchanged HOLD
            is skipped even when it is the first row of the NY day.
        Any error results in False (write the full row — fail safe).
        """
        try:
            if not getattr(self, "decision_suppress_unchanged_holds", False):
                return False
            outcome = ((snapshot or {}).get("decision") or {}).get("outcome")
            if outcome not in self.DB_GROWTH_SUPPRESSIBLE_OUTCOMES:
                return False

            latest = self.db.get_latest_decision_history(symbol)
            if not latest:
                return False
            previous_snapshot = latest.get("decision_snapshot")
            if not isinstance(previous_snapshot, dict):
                return False
            return self._decision_state_is_unchanged(snapshot, previous_snapshot)
        except Exception as e:
            logging.debug(
                f"DB-GROWTH-FIX: suppression check failed for {symbol}; "
                f"writing full row: {e}"
            )
            return False

    def _resolved_database_path(self) -> Optional[str]:
        """Return the absolute path of the database file in use.

        Returns None when the database path cannot be determined (an
        in-memory or unavailable database).
        """
        try:
            raw = getattr(self.db, "db_path", None)
            if raw is None:
                raw = getattr(self.db, "path", None)
            if not raw:
                # Fall back to the module-level DB_PATH of the database
                # implementation in use.
                module = importlib.import_module(type(self.db).__module__)
                raw = getattr(module, "DB_PATH", None)
            if not raw:
                return None
            return str(Path(str(raw)).expanduser().resolve())
        except Exception as e:
            logging.debug(f"DB-GROWTH-FIX: could not resolve database path: {e}")
            return None

    def _resolve_archive_dir(self) -> Optional[str]:
        """Return the absolute archive directory for pruned rows.

        DB-GROWTH-FIX-4 resolution order:

          1. An ABSOLUTE ``decision_history_archive_dir`` is used as
             configured (explicit configuration always wins).
          2. A RELATIVE path is resolved against the directory of the
             RESOLVED DATABASE FILE. The default
             ``research_data/db_archive`` therefore lands beside the
             database, e.g. ``<db dir>/research_data/db_archive``.
          3. When the database path cannot be resolved, the repository
             root is used as the base.

        An empty setting disables archiving (the rows are then deleted
        without an archive — that is only possible when the operator
        explicitly disables it).
        """
        raw = (getattr(self, "decision_history_archive_dir", "") or "").strip()
        if not raw:
            return None
        path = Path(raw).expanduser()
        if path.is_absolute():
            return str(path)
        db_path = self._resolved_database_path()
        if db_path:
            base = Path(db_path).parent
        else:
            base = Path(__file__).resolve().parents[2]
        return str(base / path)

    # DB-GROWTH-FIX-4: the nightly prune is skipped when the disk has
    # less than this much free space.
    RETENTION_PRUNE_MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB

    def _retention_prune_free_space_ok(self, path: Optional[str]) -> bool:
        """True when the target filesystem has at least 2 GB free.

        The prune is skipped (with a warning) when the disk is nearly
        full: writing the archive on a full disk would fail halfway
        through and the job would keep retrying all night.
        """
        try:
            probe = path or str(Path(__file__).resolve().parents[2])
            usage = shutil.disk_usage(probe)
            return usage.free >= self.RETENTION_PRUNE_MIN_FREE_BYTES
        except Exception as e:
            # Cannot read the free space: do NOT block the prune on an
            # unknown, but never crash the loop either.
            logging.debug(f"DB-GROWTH-FIX: free space check failed: {e}")
            return True

    def run_decision_history_retention_prune(self) -> Dict:
        """Prune decision_history rows older than the retention window.

        DB-GROWTH-FIX. Runs in small batches. When
        ``decision_history_archive_dir`` is set, the pruned parent rows
        are archived to a gzip JSONL file first; if the archive write
        fails the batch is NOT deleted (documented failure policy: keep
        the data rather than lose it). Returns a summary dict.
        """
        summary: Dict[str, Any] = {
            "enabled": bool(getattr(self, "decision_history_prune_enabled", False)),
            "retention_days": getattr(self, "decision_history_retention_days", 30),
            "parents_deleted": 0,
            "gate_rows_deleted": 0,
            "check_rows_deleted": 0,
            "batches": 0,
            "archived_files": [],
            "max_rows_per_night": int(
                getattr(self, "decision_history_prune_max_rows_per_night", 200000)
            ),
            "error": None,
        }
        if not summary["enabled"]:
            summary["error"] = "disabled"
            return summary
        if not self.db.is_available():
            summary["error"] = "db_unavailable"
            return summary
        archive_dir = self._resolve_archive_dir()
        batch_size = int(getattr(self, "decision_history_prune_batch_size", 5000))
        max_rows = int(
            getattr(self, "decision_history_prune_max_rows_per_night", 200000)
        )
        # DB-GROWTH-FIX-5: the batch count is derived from the max-rows
        # setting so the setting is the ONLY nightly limit. With the
        # default batch size of 5000 and the default cap of 200000 this
        # is 40 batches (the old hidden limit of 10 stopped the prune
        # at 50 000 rows).
        max_batches = max(1, -(-max_rows // max(1, batch_size)))
        try:
            result = self.db.prune_decision_history(
                retention_days=int(summary["retention_days"]),
                batch_size=batch_size,
                archive_dir=archive_dir or None,
                max_batches=max_batches,
                max_rows_per_night=max_rows,
            )
        except Exception as e:
            summary["error"] = str(e)[:200]
            return summary
        summary.update({
            "parents_deleted": result.get("parents_deleted", 0),
            "gate_rows_deleted": result.get("gate_rows_deleted", 0),
            "check_rows_deleted": result.get("check_rows_deleted", 0),
            "batches": result.get("batches", 0),
            "archived_files": result.get("archived_files", []),
            "error": result.get("error"),
        })
        logging.info(
            "DB-GROWTH-FIX retention prune: %s parents, %s gate rows, "
            "%s check rows deleted in %s batch(es)",
            summary["parents_deleted"],
            summary["gate_rows_deleted"],
            summary["check_rows_deleted"],
            summary["batches"],
        )
        return summary

    def _maybe_run_retention_prune(self) -> None:
        """Nightly retention pruning hook (called from the continuous loop).

        The job runs at most once per NY calendar day and ONLY while the
        US equity market is closed. It is NOT tied to a narrow midnight
        window: any closed-market cycle of the day may trigger it, so a
        missed midnight window does not postpone the prune by a day.

        It never runs during market hours and never runs inside the
        trading path (the call site is at the end of the continuous
        loop, outside every per-symbol decision). A prune failure is
        logged and swallowed so the bot loop can never crash because of
        a retention job.
        """
        try:
            if not getattr(self, "decision_history_prune_enabled", False):
                return
            if market_calendar.is_market_open():
                return
            archive_dir = self._resolve_archive_dir()
            if not self._retention_prune_free_space_ok(archive_dir):
                logging.warning(
                    "DB-GROWTH-FIX: retention prune skipped — less than 2 GB "
                    "free disk space at %s",
                    archive_dir,
                )
                return
            now_ny = market_calendar.to_ny()
            today = now_ny.date().isoformat()
            if getattr(self, "_last_retention_prune_date", None) == today:
                return
            self._last_retention_prune_date = today
            self.run_decision_history_retention_prune()
        except Exception as e:
            logging.debug(f"DB-GROWTH-FIX retention prune hook failed: {e}")

    def _persist_obs_001_decision_snapshot(
        self,
        symbol: str,
        entry: Dict,
        cycle_id: str,
        cycle_start_iso: str,
    ) -> None:
        """OBS-001 Phase A: build, persist, and finalize a snapshot
        for ONE symbol as soon as its terminal outcome is known.

        Called immediately after execute_trade returns (or immediately
        after a HOLD / not-eligible / not-attempted decision is made),
        so the decision_history row is durable before the cycle
        continues. The UNIQUE(cycle_id, symbol) constraint in the
        schema is the safety net that prevents duplicate finalization.

        Persists to:
          - analyzed_stocks.decision_snapshot (upsert; latest state)
          - decision_history (INSERT; one finalized row per cycle+symbol)

        The built snapshot is also stashed on the entry as
        `decision_snapshot` so the cycle_funnel writer at cycle end can
        derive order counters from the canonical outcome enum.
        """
        if not self.db.is_available():
            return
        analysis = entry.get("analysis") or {}
        ranking_state = entry.get("ranking_state") or {}
        selection_state = entry.get("selection_state") or {}
        execution_state = entry.get("execution_state") or {}
        order_state = entry.get("order_state") or {}

        # Build per-symbol baseline_diagnostics for the OBSERVED-ONLY
        # block. Uses the cycle-start baseline captured at cycle start
        # (set by run_analysis on the entry's `_cycle_baseline_diagnostics`)
        # plus the symbol-specific observed state at attempt time.
        baseline_diagnostics = (
            entry.get("_cycle_baseline_diagnostics") or None
        )
        symbol_bd = None
        if baseline_diagnostics is not None:
            symbol_bd = dict(baseline_diagnostics)
            current_state = execution_state.get("current_state_at_attempt", {})
            potential_l2 = []
            potential_l2.append({
                "check_name": "pending_order_check",
                "would_block": (current_state.get("pending_orders_for_this_symbol") or 0) > 0,
                "observed_value": current_state.get("pending_orders_for_this_symbol"),
                "threshold_value": 0,
            })
            potential_l2.append({
                "check_name": "cooldown_check",
                "would_block": bool(current_state.get("cooldown_active")),
                "observed_value": current_state.get("cooldown_remaining_minutes"),
                "threshold_value": 240.0,
            })
            existing = current_state.get("existing_position_qty", 0.0) or 0.0
            potential_l2.append({
                "check_name": "existing_position_check",
                "would_block": existing > 0,
                "observed_value": existing,
                "threshold_value": None,
            })
            symbol_bd["potential_l2_blockers_for_this_symbol"] = potential_l2

        snapshot = self._build_decision_snapshot(
            symbol=symbol,
            analysis=analysis,
            cycle_id=cycle_id,
            ranking_state=ranking_state,
            selection_state=selection_state,
            execution_state=execution_state,
            order_state=order_state,
            baseline_diagnostics=symbol_bd,
        )

        # Re-derive order.submitted from execute_trade return so the
        # snapshot reflects the ACTUAL outcome (not the placeholder).
        if entry.get("_execute_returned") is True:
            snapshot["order"]["submitted"] = True
            snapshot["order"]["slot_consumed"] = True
            snapshot["order"]["status_known"] = "SUBMITTED"
            if analysis.get("signal") == "BUY":
                snapshot["decision"]["outcome"] = "BUY_ORDER_SUBMITTED"
            elif analysis.get("signal") == "SELL":
                snapshot["decision"]["outcome"] = "SELL_ORDER_SUBMITTED"
        elif entry.get("_execute_returned") is False:
            snapshot["order"]["submitted"] = False
            snapshot["order"]["slot_consumed"] = False
            if execution_state.get("first_blocking_check") is None:
                snapshot["order"]["no_order_reason"] = (
                    "submit_order failed (returned no order object)"
                )
                if analysis.get("signal") == "BUY":
                    snapshot["decision"]["outcome"] = "BUY_ORDER_FAILED"
                elif analysis.get("signal") == "SELL":
                    snapshot["decision"]["outcome"] = "SELL_ORDER_FAILED"
        elif entry.get("not_attempted"):
            if (ranking_state.get("applicable")
                    and not ranking_state.get("ranked_candidate")):
                snapshot["decision"]["outcome"] = "BUY_ELIGIBLE_NOT_SELECTED"
                snapshot["decision"]["primary_reason"] = (
                    f"Rank #{ranking_state.get('candidate_rank')}/"
                    f"{ranking_state.get('eligible_candidate_count')}; "
                    f"slots available {selection_state.get('slots_available_at_attempt')}"
                )

        # Upsert into analyzed_stocks (latest known state).
        try:
            analysis["decision_snapshot"] = snapshot
            analysis["decision_schema_version"] = OBS_001_SCHEMA_VERSION
            self.db.save_analysis_result(symbol, analysis)
        except Exception as e:
            logging.debug(f"OBS-001 upsert analyzed_stocks failed for {symbol}: {e}")

        # DB-GROWTH-FIX: the append-only decision_history row (and its
        # normalized decision_gate_evaluations children) is skipped while
        # the market is closed and for unchanged HOLD rows. The
        # analyzed_stocks upsert above always happens — it represents
        # latest state, not history.
        _outcome = (snapshot.get("decision") or {}).get("outcome")
        if not self._decision_history_writes_allowed(_outcome):
            logging.debug(
                f"DB-GROWTH-FIX: market closed; skipping decision_history row "
                f"for {symbol} (outcome={_outcome})"
            )
            entry["decision_snapshot"] = snapshot
            return
        if self._should_suppress_decision_row(symbol, snapshot):
            logging.debug(
                f"DB-GROWTH-FIX: unchanged HOLD for {symbol}; "
                f"skipping decision_history row"
            )
            entry["decision_snapshot"] = snapshot
            return

        # Insert EXACTLY ONE finalized decision_history row per
        # (cycle_id, symbol). UNIQUE(cycle_id, symbol) is the safety
        # net against duplicate finalization.
        try:
            self.db.finalize_decision_history(
                cycle_id=cycle_id,
                symbol=symbol,
                cycle_start=cycle_start_iso,
                session_id=self.session_id,
                decision_schema_version=OBS_001_SCHEMA_VERSION,
                decision_snapshot=snapshot,
            )
        except Exception as e:
            logging.debug(f"OBS-001 decision_history insert failed for {symbol}: {e}")

        # Stash on entry so the cycle_funnel writer at cycle end can
        # derive order counters from the canonical outcome.
        entry["decision_snapshot"] = snapshot

    # ── OBS-002 ─────────────────────────────────────────────────────────
    # OBS-002 Terminal Decision Coverage: every symbol counted in
    # cycle_funnel.analyzed_count must receive exactly ONE terminal
    # decision_history row during a normally completed cycle.
    #
    # The gap paths previously bypassed persistence (no-data, NaN
    # exception, weak/conflicted signal, outer per-symbol exception).
    # This helper builds a minimal but truthful snapshot for those
    # paths and persists it via the SAME finalize path used by the
    # normal flow. NO new outcome enum values are introduced:
    #   - SKIPPED_INVALID_DATA   (no-data, NaN, outer exception)
    #   - HOLD_INELIGIBLE        (weak/conflicted signal)
    # Schema version remains 1; this is an OBSERVABILITY-only change.
    #
    # Contract:
    #   * analyze_*() either returned None OR the bot hit a non-actionable
    #     signal path that historically `continue`d without persisting.
    #   * The helper is invoked ONCE per (cycle_id, symbol). The
    #     UNIQUE(cycle_id, symbol) constraint is the safety net against
    #     duplicate calls.
    #   * Does NOT modify trading behavior. Does NOT change scoring
    #     math, eligibility, ranking, sizing, risk, or brokerage.
    def _persist_skipped_terminal_decision(
        self,
        symbol: str,
        *,
        cycle_id: str,
        cycle_start_iso: str,
        outcome: str,
        primary_reason: str,
        analysis: Optional[Dict] = None,
        ranking_state: Optional[Dict] = None,
        selection_state: Optional[Dict] = None,
        execution_state: Optional[Dict] = None,
        order_state: Optional[Dict] = None,
        baseline_diagnostics: Optional[Dict] = None,
        score_error_reason: Optional[str] = None,
    ) -> Optional[Dict]:
        """Persist one OBS-001 decision_history row for a skipped/never-
        actioned symbol path. Reuses _build_decision_snapshot and the
        same finalize path as the normal flow; the snapshot is
        constructed so that strategy_eligible=False, score_invalid_data=True,
        no ranking, no selection, no execution checks, no order.

        Caller MUST pass cycle_id, cycle_start_iso, outcome (one of the
        canonical OBS-001 outcomes), and a primary_reason string.
        Other kwargs are optional and default to "not applicable"
        placeholders that match the snapshot schema.

        Returns the built snapshot dict on success, or None on guard
        rejection (missing cycle_id, bogus outcome, db unavailable).
        """
        if not self.db.is_available():
            return None
        if not cycle_id:
            # Defensive: never persist without a cycle_id — that would
            # violate the (cycle_id, symbol) UNIQUE invariant.
            logging.debug(f"OBS-002 skip persist for {symbol}: missing cycle_id")
            return None
        if outcome not in OBS_001_OUTCOMES_CURRENTLY_REACHABLE:
            logging.debug(
                f"OBS-002 skip persist for {symbol}/{cycle_id}: "
                f"outcome={outcome!r} not in canonical enum"
            )
            return None

        # Build a minimal analysis dict that drives _build_decision_snapshot
        # to produce a truthful SKIPPED/HOLD snapshot. Do NOT fabricate
        # unavailable fields; preserve whatever the caller supplied.
        # score_invalid_data is only True for SKIPPED_INVALID_DATA paths;
        # HOLD_INELIGIBLE paths (WEAK/CONFLICTED) have a real score and
        # so must not claim invalid data.
        minimal_analysis: Dict = {
            "symbol": symbol,
            "signal": (analysis or {}).get("signal", "HOLD"),
            "signal_strength": (analysis or {}).get("signal_strength", "WEAK"),
            "score_invalid_data": (outcome == "SKIPPED_INVALID_DATA"),
        }
        if analysis:
            # Forward only fields the snapshot builder actually reads; this
            # keeps the snapshot truthful (real rsi/sma values if known,
            # None otherwise) without inventing facts. NaN/inf values are
            # normalized to None because JSON does not support them and
            # sqlite stores them as TEXT which would deserialize as NaN
            # — a non-canonical OBS-001 representation.
            import math as _math
            for k in (
                "rsi", "rsi_score", "sma_score", "macd_score", "bb_score",
                "catalyst_score", "regime_score", "volatility_tier",
                "volatility_multiplier_rsi", "volatility_multiplier_sma",
                "insider_score", "blended_signed", "total_score",
                "macd_histogram", "volume_ratio", "rsi_buy_threshold",
                "sma_fast", "sma_slow", "score_error_reason",
            ):
                if k in analysis:
                    _v = analysis[k]
                    try:
                        if _v is not None and (
                            isinstance(_v, float) and (
                                _math.isnan(_v) or _math.isinf(_v)
                            )
                        ):
                            minimal_analysis[k] = None
                        else:
                            minimal_analysis[k] = _v
                    except TypeError:
                        minimal_analysis[k] = _v
        # For SKIPPED_INVALID_DATA paths, total_score is NOT a real
        # computed value; force None unless the caller already supplied one.
        if outcome == "SKIPPED_INVALID_DATA" and (
            analysis is None or "total_score" not in analysis
        ):
            minimal_analysis["total_score"] = None

        # SCORE-002 observability: the explicit ``score_error_reason``
        # kwarg is the canonical place for the fail-closed reason.
        # Prefer the kwarg (set by SCORE-002-aware callers in the main
        # loop) over the analysis-dict field so we can never lose the
        # reason to the analysis-dict filtering in the loop above.
        if score_error_reason is not None:
            minimal_analysis["score_error_reason"] = str(score_error_reason)

        # All skipped/never-actioned paths share the same "not applicable"
        # placeholders for ranking, selection, execution, and order.
        minimal_ranking = {
            "applicable": False,
            "ranked_candidate": False,
            "eligible_candidate_count": None,
            "candidate_rank": None,
            "tiebreak_basis": "symbol ASC",
            "total_score": minimal_analysis.get("total_score"),
            "eligible_count_at_l3": None,
        }
        if ranking_state:
            minimal_ranking.update(ranking_state)
        minimal_selection = {
            "attempted": False,
            "selection_attempted_at": None,
            "slots_available_at_attempt": 0,
        }
        if selection_state:
            minimal_selection.update(selection_state)
        minimal_execution = {
            "current_state_at_attempt": {},
            "checks": [],
            "first_blocking_check": None,
            "first_blocking_reason": None,
            "evaluated_in_order": list(OBS_001_EXECUTION_CHECK_ORDER),
        }
        if execution_state:
            minimal_execution.update(execution_state)
        minimal_order = {
            "submitted": False,
            "alpaca_order_id": None,
            "status_known": None,
            "submitted_at": None,
            "no_order_reason": None,
            "fill_confirmed": False,
            "fill_confirmation_method": None,
            "fill_price": None,
            "fill_quantity": None,
            "fill_timestamp": None,
            "slot_consumed": False,
            "slot_consumed_semantics_version": OBS_001_SLOT_SEMANTICS_VERSION,
        }
        if order_state:
            minimal_order.update(order_state)

        snapshot = self._build_decision_snapshot(
            symbol=symbol,
            analysis=minimal_analysis,
            cycle_id=cycle_id,
            ranking_state=minimal_ranking,
            selection_state=minimal_selection,
            execution_state=minimal_execution,
            order_state=minimal_order,
            baseline_diagnostics=baseline_diagnostics,
        )
        # Override the outcome and primary_reason explicitly: the snapshot
        # builder's default logic derives outcomes from execution_state /
        # order_state; for skipped paths we know the truth directly.
        snapshot["decision"]["outcome"] = outcome
        snapshot["decision"]["primary_reason"] = primary_reason

        # Upsert into analyzed_stocks (latest known state). Reuses the
        # existing save_analysis_result; this preserves the upsert
        # behavior of the rest of the bot (latest row per symbol).
        try:
            minimal_analysis["decision_snapshot"] = snapshot
            minimal_analysis["decision_schema_version"] = OBS_001_SCHEMA_VERSION
            self.db.save_analysis_result(symbol, minimal_analysis)
        except Exception as e:
            logging.debug(
                f"OBS-002 upsert analyzed_stocks failed for {symbol}: {e}"
            )

        # DB-GROWTH-FIX: same growth controls as the normal persist path.
        # The analyzed_stocks upsert above already happened; only the
        # append-only history row is skipped.
        if not self._decision_history_writes_allowed(outcome):
            logging.debug(
                f"DB-GROWTH-FIX: market closed; skipping decision_history row "
                f"for {symbol} (outcome={outcome})"
            )
            return snapshot
        if self._should_suppress_decision_row(symbol, snapshot):
            logging.debug(
                f"DB-GROWTH-FIX: unchanged HOLD for {symbol}; "
                f"skipping decision_history row"
            )
            return snapshot

        # Insert EXACTLY ONE finalized decision_history row. UNIQUE
        # (cycle_id, symbol) is the safety net against duplicate calls.
        try:
            self.db.finalize_decision_history(
                cycle_id=cycle_id,
                symbol=symbol,
                cycle_start=cycle_start_iso,
                session_id=self.session_id,
                decision_schema_version=OBS_001_SCHEMA_VERSION,
                decision_snapshot=snapshot,
            )
        except Exception as e:
            logging.debug(
                f"OBS-002 decision_history insert failed for "
                f"{cycle_id}/{symbol}: {e}"
            )

        return snapshot


    def show_database_status(self):
        """Show database status and recent sessions"""
        if not self.db.is_available():
            logging.info("📊 No database connection - running in local mode only")
            return

        # Get database info
        db_info = self.db.get_database_info()

        print("\n" + "="*60)
        print("📊 DATABASE STATUS")
        print("="*60)
        print(f"Connection: {'✅ Connected' if db_info['available'] else '❌ Disconnected'}")
        print(f"Tables: {'✅ Exist' if db_info['tables_exist'] else '❌ Missing'}")
        print(f"Schema Version: {db_info['schema_version'] or 'Unknown'}")
        print(f"Total Sessions: {db_info['total_sessions']}")
        print(f"Total Trades: {db_info['total_trades']}")

        if db_info['tables_exist']:
            sessions = self.db.get_sessions(5)
            if sessions:
                print("\n📈 RECENT SESSIONS:")
                for session in sessions:
                    start_time = session.get('session_start', 'Unknown')
                    trades = session.get('total_trades_executed', 0)
                    symbols = session.get('total_symbols_processed', 0)
                    pnl = session.get('session_pnl', 0.0)
                    print(f"  Session {session['id']}: {start_time[:19]} | {trades} trades | {symbols} symbols | P&L: ${pnl:.2f}")
            else:
                print("\n📈 No sessions yet")

        print("="*60)

    def analyze_portfolio(self):
        """Comprehensive portfolio analysis with automated recommendations"""
        try:
            logging.info("📊 Starting portfolio analysis...")

            # Log portfolio beta (Phase 3.3)
            portfolio_beta = self.get_portfolio_beta()
            if portfolio_beta > self.max_portfolio_beta:
                logging.warning(f"⚠️  Portfolio beta {portfolio_beta:.2f} exceeds limit {self.max_portfolio_beta} - BUY trades will be blocked!")
            else:
                logging.info(f"📈 Portfolio beta: {portfolio_beta:.2f} (limit: {self.max_portfolio_beta})")

            # Get portfolio data
            account = self.trading_client.get_account()
            positions = self.trading_client.get_all_positions()

            portfolio_data = {
                'account': {
                    'portfolio_value': float(account.portfolio_value),
                    'cash': float(account.cash),
                    'buying_power': float(account.buying_power),
                },
                'positions': []
            }

            total_market_value = 0
            total_unrealized_pnl = 0

            for pos in positions:
                position_data = {
                    'symbol': pos.symbol,
                    'qty': float(pos.qty),
                    'market_value': float(pos.market_value),
                    'unrealized_pl': float(pos.unrealized_pl),
                    'unrealized_plpc': float(pos.unrealized_plpc) * 100,
                    'current_price': float(pos.current_price) if pos.current_price else 0,
                    'side': pos.side.value if pos.side else 'long'
                }

                portfolio_data['positions'].append(position_data)
                total_market_value += abs(position_data['market_value'])
                total_unrealized_pnl += position_data['unrealized_pl']

            # Calculate metrics
            winners = [p for p in portfolio_data['positions'] if p['unrealized_pl'] > 0]
            losers = [p for p in portfolio_data['positions'] if p['unrealized_pl'] < 0]
            win_rate = (len(winners) / len(positions)) * 100 if positions else 0

            # Calculate concentration risk
            position_weights = [(p['symbol'], abs(p['market_value']) / total_market_value * 100) for p in portfolio_data['positions']]
            position_weights.sort(key=lambda x: x[1], reverse=True)
            top_5_concentration = sum(weight for _, weight in position_weights[:5])

            portfolio_analysis = {
                'total_positions': len(positions),
                'total_value': portfolio_data['account']['portfolio_value'],
                'total_unrealized_pnl': total_unrealized_pnl,
                'cash_available': portfolio_data['account']['cash'],
                'cash_percentage': (portfolio_data['account']['cash'] / portfolio_data['account']['portfolio_value']) * 100 if portfolio_data['account']['portfolio_value'] > 0 else 0,
                'win_rate': win_rate,
                'concentration_risk': top_5_concentration,
                'largest_position': position_weights[0] if position_weights else ('N/A', 0),
                'winners': len(winners),
                'losers': len(losers),
                'positions': portfolio_data['positions']
            }

            # Print detailed portfolio summary for visibility
            print("\n" + "="*60)
            print("📊 PORTFOLIO ANALYSIS SUMMARY")
            print("="*60)

            # Also log for database/file logging
            logging.info("\n" + "="*60)
            logging.info("📊 PORTFOLIO ANALYSIS SUMMARY")
            logging.info("="*60)
            # Print metrics for visibility
            print(f"💰 Total Portfolio Value: ${portfolio_analysis['total_value']:,.2f}")
            print(f"💵 Cash Available: ${portfolio_analysis['cash_available']:,.2f} ({portfolio_analysis['cash_percentage']:.1f}%)")
            print(f"📈 Unrealized P&L: ${portfolio_analysis['total_unrealized_pnl']:,.2f}")
            print(f"🎯 Win Rate: {portfolio_analysis['win_rate']:.1f}% ({portfolio_analysis['winners']} winners, {portfolio_analysis['losers']} losers)")
            print(f"⚠️  Concentration Risk: {portfolio_analysis['concentration_risk']:.1f}% in top 5 positions")

            # Also log
            logging.info(f"💰 Total Portfolio Value: ${portfolio_analysis['total_value']:,.2f}")
            logging.info(f"💵 Cash Available: ${portfolio_analysis['cash_available']:,.2f} ({portfolio_analysis['cash_percentage']:.1f}%)")
            logging.info(f"📈 Unrealized P&L: ${portfolio_analysis['total_unrealized_pnl']:,.2f}")
            logging.info(f"🎯 Win Rate: {portfolio_analysis['win_rate']:.1f}% ({portfolio_analysis['winners']} winners, {portfolio_analysis['losers']} losers)")
            logging.info(f"⚠️  Concentration Risk: {portfolio_analysis['concentration_risk']:.1f}% in top 5 positions")

            if portfolio_analysis['largest_position'][0] != 'N/A':
                logging.info(f"🔝 Largest Position: {portfolio_analysis['largest_position'][0]} ({portfolio_analysis['largest_position'][1]:.1f}%)")

            # Show recommendations based on analysis
            logging.info("\n🎯 PORTFOLIO RECOMMENDATIONS:")
            if portfolio_analysis['concentration_risk'] > 60:
                logging.info("   ⚠️  HIGH CONCENTRATION RISK - Diversification needed")
            if portfolio_analysis['cash_percentage'] > 20:
                logging.info(f"   💰 EXCESS CASH - {portfolio_analysis['cash_percentage']:.1f}% available for deployment")
            if portfolio_analysis['win_rate'] < 30:
                logging.info("   📉 LOW WIN RATE - Focus on quality, defensive positions")
            if len(portfolio_analysis.get('high_concentration_positions', [])) > 0:
                logging.info(f"   🎯 {len(portfolio_analysis['high_concentration_positions'])} positions >15% of portfolio")
            logging.info("="*60)

            return portfolio_analysis

        except Exception as e:
            logging.error(f"❌ Portfolio analysis failed: {e}")
            return None

    def analyze_current_positions_for_selling(self, use_ai: bool = False):
        """Analyze current positions for potential selling opportunities"""
        try:
            logging.info("📊 Analyzing current positions for selling opportunities...")

            positions = self.trading_client.get_all_positions()
            if not positions:
                logging.info("   📭 No positions to analyze")
                return []

            sell_candidates = []

            # REBAL-40-50-10: ledger-proven ownership map — the bot only
            # ever manages positions it can prove it bought itself.
            own_net = self._ledger_own_net_qty()

            for position in positions:
                symbol = position.symbol
                current_qty = float(position.qty)
                unrealized_plpc = float(position.unrealized_plpc) * 100
                market_value = float(position.market_value)
                current_price = float(position.current_price) if position.current_price else 0

                # Skip positions too small to sell
                if current_qty <= 0 or market_value < 50:
                    continue

                # ── REBAL-40-50-10: ownership gate ──
                # NEVER sell/resize positions owned by the external swing
                # runners, and never manage positions this bot cannot prove
                # it owns via its own ledger (fail-closed).
                if symbol.upper() in self.get_swing_runner_symbols():
                    logging.info(
                        f"   🧷 {symbol}: swing-runner position — never sold or "
                        f"resized by this bot"
                    )
                    continue
                provable_qty = own_net.get(symbol.upper(), 0.0)
                if provable_qty <= 0:
                    logging.info(
                        f"   🧷 {symbol}: not provably own (no ledger fill "
                        f"history) — left untouched"
                    )
                    continue
                if current_qty > provable_qty:
                    logging.info(
                        f"   🧷 {symbol}: broker qty {current_qty:.0f} > "
                        f"ledger-provable {provable_qty:.0f}; sell sizing capped "
                        f"at provable qty"
                    )
                    current_qty = provable_qty

                # Check if this position's sell analysis is in cooldown
                if self.is_position_sell_in_cooldown(symbol, cooldown_minutes=30):
                    logging.debug(f"⏭️  {symbol}: Skipping sell analysis - in 30-minute cooldown")
                    continue

                logging.debug(f"🔍 Analyzing position: {symbol} ({current_qty} shares, {unrealized_plpc:+.1f}%)")

                # Run technical analysis on the held position (use multi-timeframe if enabled)
                if self.enable_multi_timeframe:
                    analysis = self.analyze_multi_timeframe(symbol, use_ai=use_ai)
                else:
                    analysis = self.analyze_symbol(symbol, use_ai=use_ai)
                if not analysis:
                    continue

                sell_reasons = []
                confidence = 0

                # Technical analysis for selling
                if analysis['signal'] == 'SELL':
                    sell_reasons.append(f"Technical SELL signal (RSI: {analysis['rsi']:.1f})")
                    confidence += 40

                # Profit-taking logic
                if unrealized_plpc > 25:  # More than 25% gain
                    sell_reasons.append(f"Strong profit (+{unrealized_plpc:.1f}%)")
                    confidence += 30
                elif unrealized_plpc > 10:  # More than 10% gain
                    sell_reasons.append(f"Moderate profit (+{unrealized_plpc:.1f}%)")
                    confidence += 15

                # Stop-loss logic (using configurable values)
                if self.enable_stop_loss:
                    # Hard stop-loss: panic sell at configured percentage
                    if unrealized_plpc < -self.stop_loss_pct:
                        sell_reasons.append(f"🛑 HARD STOP-LOSS (-{abs(unrealized_plpc):.1f}% < -{self.stop_loss_pct}%)")
                        confidence = 100  # Force sell
                    # Take profit: lock in gains at configured percentage
                    elif unrealized_plpc > self.take_profit_pct:
                        sell_reasons.append(f"🎯 TAKE PROFIT (+{unrealized_plpc:.1f}% > +{self.take_profit_pct}%)")
                        confidence = 90
                    # Defensive sell: warning level before hard stop
                    elif unrealized_plpc < -(self.stop_loss_pct * 0.6):
                        sell_reasons.append(f"⚠️ Defensive warning (-{abs(unrealized_plpc):.1f}% < -{self.stop_loss_pct * 0.6:.1f}%)")
                        confidence += 25

                # Concentration risk (position too large)
                portfolio_value = float(self.trading_client.get_account().portfolio_value)
                position_weight = abs(market_value) / portfolio_value * 100
                if position_weight > 12:  # More than 12% of portfolio
                    sell_reasons.append(f"Concentration risk ({position_weight:.1f}% of portfolio)")
                    confidence += 25

                # RSI overbought condition for held positions
                if analysis['rsi'] > 75:
                    sell_reasons.append(f"Overbought (RSI: {analysis['rsi']:.1f})")
                    confidence += 20

                # AI enhancement
                ai_reason = ""
                if analysis.get('ai_insight') and 'sell' in analysis.get('ai_insight', '').lower():
                    ai_reason = f"AI suggests selling: {analysis['ai_insight']}"
                    confidence += 25

                # Only consider selling if we have good reasons
                if sell_reasons and confidence >= 30:
                    # Calculate sell quantity (partial or full)
                    if confidence >= 70 or unrealized_plpc < -8:  # Full sell for high confidence or stop loss
                        sell_qty = int(current_qty)
                        sell_type = "FULL"
                    elif confidence >= 50:  # Partial sell for medium confidence
                        sell_qty = max(1, int(current_qty * 0.5))  # Sell 50%
                        sell_type = "PARTIAL (50%)"
                    else:  # Small partial sell for lower confidence
                        sell_qty = max(1, int(current_qty * 0.25))  # Sell 25%
                        sell_type = "PARTIAL (25%)"

                    sell_candidate = {
                        'symbol': symbol,
                        'current_qty': int(current_qty),
                        'sell_qty': sell_qty,
                        'sell_type': sell_type,
                        'price': current_price,
                        'unrealized_plpc': unrealized_plpc,
                        'position_weight': position_weight,
                        'confidence': confidence,
                        'reasons': sell_reasons,
                        'ai_reason': ai_reason,
                        'technical_analysis': {
                            'signal': analysis['signal'],
                            'rsi': analysis['rsi'],
                            'sma_fast': analysis['sma_fast'],
                            'sma_slow': analysis['sma_slow']
                        }
                    }

                    sell_candidates.append(sell_candidate)

                    logging.info(f"   🎯 SELL CANDIDATE: {symbol} - {sell_type} ({confidence}% confidence)")
                    for reason in sell_reasons:
                        logging.info(f"      • {reason}")
                    if ai_reason:
                        logging.info(f"      🧠 {ai_reason}")
                else:
                    logging.info(f"   ✅ {symbol}: Hold (confidence: {confidence}%, reasons: {len(sell_reasons)})")

                # Mark that we've analyzed this position (regardless of outcome)
                self.mark_position_sell_analysis(symbol)

            if sell_candidates:
                logging.info(f"\n📋 POSITION ANALYSIS COMPLETE: {len(sell_candidates)} sell candidates identified")
            else:
                logging.info(f"\n📋 POSITION ANALYSIS COMPLETE: No selling opportunities found")

            return sell_candidates

        except Exception as e:
            logging.error(f"❌ Position analysis failed: {e}")
            return []

    def get_position_scores(self) -> list:
        """Get scores for all current positions"""
        try:
            positions = self.trading_client.get_all_positions()
            if not positions:
                return []

            position_scores = []
            for position in positions:
                symbol = position.symbol
                current_qty = float(position.qty)
                market_value = float(position.market_value)

                if current_qty <= 0 or market_value < 50:
                    continue

                # REBAL-40-50-10: rotation must never sell out of a
                # position this bot does not provably own.
                if self._is_foreign_or_unproven_position(symbol):
                    continue

                # Get technical analysis
                analysis = self.analyze_symbol(symbol, use_ai=False)
                if not analysis:
                    continue

                position_scores.append({
                    'symbol': symbol,
                    'score': analysis.get('total_score', 50),
                    'qty': current_qty,
                    'market_value': market_value,
                    'unrealized_plpc': float(position.unrealized_plpc) * 100,
                    'analysis': analysis
                })

            # Sort by score (lowest first - worst positions)
            position_scores.sort(key=lambda x: x['score'])
            return position_scores

        except Exception as e:
            logging.debug(f"Error getting position scores: {e}")
            return []

    def evaluate_rotation(self, buy_candidates: list) -> list:
        """Evaluate if we should rotate from weak positions to better opportunities"""
        if not self.enable_rotation or not buy_candidates:
            return []

        try:
            # Get current position scores
            position_scores = self.get_position_scores()
            if not position_scores:
                return []

            # Get worst position
            worst_position = position_scores[0]
            worst_score = worst_position['score']

            logging.info(f"\n🔄 ROTATION ANALYSIS:")
            logging.info(f"   📉 Worst position: {worst_position['symbol']} (score: {worst_score:.1f})")

            rotation_sells = []

            # Check each buy candidate
            for candidate in buy_candidates:
                opp_score = candidate.get('total_score', 0)
                score_diff = opp_score - worst_score

                logging.info(f"   📈 {candidate['symbol']}: score {opp_score:.1f} (diff: {score_diff:+.1f} vs worst)")

                # If opportunity is significantly better than worst position
                if score_diff >= self.rotation_threshold:
                    # Only rotate if the worst position isn't already a winner
                    if worst_position['unrealized_plpc'] > -5:  # Not losing more than 5%
                        rotation_sells.append({
                            'symbol': worst_position['symbol'],
                            'sell_qty': worst_position['qty'],
                            'reason': f"Rotate to {candidate['symbol']} (score diff: {score_diff:.1f})",
                            'replace_with': candidate['symbol'],
                            'replace_score': opp_score
                        })
                        logging.info(f"      ✅ ROTATE: Sell {worst_position['symbol']} → Buy {candidate['symbol']}")
                        break  # Only rotate one position at a time

            return rotation_sells

        except Exception as e:
            logging.debug(f"Rotation evaluation failed: {e}")
            return []

    def execute_portfolio_actions(self, portfolio_analysis):
        """Execute automated actions based on portfolio analysis"""
        if not portfolio_analysis:
            return

        actions_taken = []

        try:
            logging.info("🎯 Evaluating portfolio actions...")

            # Action 1: Reduce high-concentration positions (>15% of portfolio)
            for position in portfolio_analysis['positions']:
                # REBAL-40-50-10: never resize a position this bot does not
                # provably own (swing runners first, then ledger proof).
                if self._is_foreign_or_unproven_position(position['symbol']):
                    continue
                position_weight = abs(position['market_value']) / portfolio_analysis['total_value'] * 100

                if position_weight > 15 and position['unrealized_plpc'] > 50:
                    # Consider taking partial profits on large winning positions
                    # REBAL-40-50-10: never size the reduction from the raw
                    # broker quantity - cap it to the ledger-proven own
                    # quantity (min(broker_qty, own_qty)).
                    sell_cap = self._sell_qty_cap(
                        position['symbol'], position['qty']
                    )
                    reduce_qty = int(
                        min(int(abs(position['qty']) * 0.25), sell_cap)
                    )  # Reduce by 25%, never more than provably own

                    if reduce_qty > 0:
                        logging.info(f"🎯 Reducing {position['symbol']} position by {reduce_qty} shares ({position_weight:.1f}% concentration, {position['unrealized_plpc']:.1f}% gain)")

                        if self._place_portfolio_order(position['symbol'], reduce_qty, 'sell', f"Reduce concentration risk - {position_weight:.1f}% of portfolio"):
                            actions_taken.append(f"Reduced {position['symbol']} by {reduce_qty} shares")

            # Action 2: Set stop losses on losing positions (>-10%)
            for position in portfolio_analysis['positions']:
                # REBAL-40-50-10: never stop-loss a position this bot does
                # not provably own (would fight the runners' own stops).
                if self._is_foreign_or_unproven_position(position['symbol']):
                    continue
                if position['unrealized_plpc'] < -10 and abs(position['market_value']) > 100:
                    # Calculate stop loss price
                    if self.use_atr_stop_loss:
                        # Use ATR-based stop: current_price - (multiplier * ATR)
                        df = self.get_market_data(position['symbol'])
                        if df is not None and len(df) >= 14:
                            df = self.calculate_indicators(df)
                            atr = df['ATR'].iloc[-1] if 'ATR' in df.columns else None
                            if atr and pd.notna(atr) and atr > 0:
                                stop_price = round(position['current_price'] - (self.atr_stop_multiplier * atr), 2)
                                stop_type = "ATR"
                            else:
                                # Fallback to percentage if ATR unavailable
                                stop_price = round(position['current_price'] * (1 - (self.stop_loss_pct / 100)), 2)
                                stop_type = "pct"
                        else:
                            # Fallback
                            stop_price = round(position['current_price'] * (1 - (self.stop_loss_pct / 100)), 2)
                            stop_type = "pct"
                    else:
                        # Use fixed percentage
                        stop_price = round(position['current_price'] * (1 - (self.stop_loss_pct / 100)), 2)
                        stop_type = "pct"

                    # Check if we already have a stop order
                    if self.has_active_stop_order(position['symbol']):
                        logging.info(f"⏭️ {position['symbol']}: Already has stop-loss order, skipping")
                        continue

                    # Place actual stop-loss order
                    # REBAL-40-50-10: the stop may cover at most the
                    # ledger-proven own quantity, never the raw broker
                    # quantity (the runners share this paper account).
                    stop_cap = self._sell_qty_cap(
                        position['symbol'], position['qty']
                    )
                    if stop_cap <= 0:
                        logging.info(
                            f"🚫 {position['symbol']}: no "
                            f"ledger-proven own quantity - skipping stop-loss"
                        )
                        continue
                    success = self._place_stop_loss_order(
                        position['symbol'],
                        int(min(int(abs(position['qty'])), stop_cap)),
                        stop_price
                    )

                    if success:
                        stop_method = f"({self.atr_stop_multiplier}x ATR)" if stop_type == "ATR" else f"({self.stop_loss_pct}%)"
                        actions_taken.append(f"Stop loss set for {position['symbol']} at ${stop_price:.2f} {stop_method}")

            # Action 3: Report REBAL-40-50-10 allocation headroom.
            # NOTE: this action never places orders. Deployment happens ONLY
            # through the normal BUY path in run_analysis (entry rules
            # unchanged). Previously this block logged a "considering
            # deployment of $X" number (50% of excess cash) that no code
            # ever acted on — replaced with the real budget math.
            cash_percentage = portfolio_analysis['cash_available'] / portfolio_analysis['total_value'] * 100

            if cash_percentage > 20:  # More than 20% cash
                alloc_view = self.get_allocation_budget_view()
                if alloc_view:
                    logging.info(
                        f"💰 High cash position ({cash_percentage:.1f}%) — "
                        f"REBAL-40-50-10 headroom: long-term budget "
                        f"${alloc_view['long_term_budget']:,.2f} "
                        f"({alloc_view['budget_pct']:.0f}% of ${alloc_view['equity']:,.2f}), "
                        f"long-term book ${alloc_view['long_term_book_mv']:,.2f}, "
                        f"cash floor ${alloc_view['cash_floor']:,.2f}, "
                        f"deployable via normal BUY signals: "
                        f"${alloc_view['max_buy_cost']:,.2f}"
                    )
                    actions_taken.append(
                        f"High cash position identified: "
                        f"${portfolio_analysis['cash_available']:,.2f} "
                        f"({cash_percentage:.1f}%); deployable within budget & "
                        f"cash floor: ${alloc_view['max_buy_cost']:,.2f}"
                    )
                else:
                    logging.info(
                        f"💰 High cash position ({cash_percentage:.1f}%) — "
                        f"allocation budget unavailable this cycle"
                    )
                    actions_taken.append(
                        f"High cash position identified: "
                        f"${portfolio_analysis['cash_available']:,.2f} "
                        f"({cash_percentage:.1f}%)"
                    )

            # Action 4: Diversification recommendations
            if portfolio_analysis['concentration_risk'] > 60:
                logging.warning(f"⚠️ High concentration risk: {portfolio_analysis['concentration_risk']:.1f}% in top 5 positions")
                actions_taken.append(f"High concentration risk: {portfolio_analysis['concentration_risk']:.1f}%")

            # Log actions taken
            if actions_taken:
                logging.info(f"✅ Portfolio actions completed: {len(actions_taken)} actions")
                for action in actions_taken:
                    logging.info(f"   • {action}")
            else:
                logging.info("✅ Portfolio appears balanced - no actions needed")

        except Exception as e:
            logging.error(f"❌ Portfolio action execution failed: {e}")

    def has_active_stop_order(self, symbol: str) -> bool:
        """Check if there's already an active stop-loss order for this symbol"""
        try:
            orders = list(self.trading_client.get_orders())

            # Check for open/stop orders
            active_statuses = {
                OrderStatus.NEW, OrderStatus.ACCEPTED, OrderStatus.PENDING_NEW,
                OrderStatus.PARTIALLY_FILLED, OrderStatus.PENDING_CANCEL,
                OrderStatus.PENDING_REPLACE, OrderStatus.PENDING_REVIEW
            }

            for order in orders:
                if (order.symbol == symbol and
                    order.status in active_statuses and
                    order.side == OrderSide.SELL):
                    # Check if this is a stop or stop-limit order
                    if hasattr(order, 'order_type') and 'stop' in str(order.order_type).lower():
                        return True
                    # Also check order class type if available
                    if hasattr(order, 'stop_price') and order.stop_price:
                        return True
            return False
        except Exception as e:
            logging.debug(f"Could not check existing orders: {e}")
            return False

    def has_pending_orders(self, symbol: str) -> bool:
        """Check if there are any pending orders for this symbol (that might hold shares)"""
        try:
            orders = list(self.trading_client.get_orders())

            active_statuses = {
                OrderStatus.NEW, OrderStatus.ACCEPTED, OrderStatus.PENDING_NEW,
                OrderStatus.PARTIALLY_FILLED, OrderStatus.PENDING_CANCEL,
                OrderStatus.PENDING_REPLACE, OrderStatus.PENDING_REVIEW
            }

            for order in orders:
                if order.symbol == symbol and order.status in active_statuses:
                    return True
            return False
        except Exception as e:
            logging.debug(f"Could not check pending orders: {e}")
            return False
            return False

    def _place_stop_loss_order(self, symbol: str, quantity: int, stop_price: float) -> bool:
        """Place an actual stop-loss order using Alpaca's OTO (one-triggers-other)"""
        try:
            # First check if we already have a stop order
            if self.has_active_stop_order(symbol):
                logging.info(f"⏭️ {symbol}: Already has active stop order, skipping")
                return False

            # Check if there are pending orders that might hold shares
            if self.has_pending_orders(symbol):
                logging.info(f"⏭️ {symbol}: Has pending orders, skipping stop-loss (shares may be locked)")
                return False

            # Get current position to verify we have shares
            try:
                positions = self.trading_client.get_all_positions()
                position = None
                for p in positions:
                    if p.symbol == symbol:
                        position = p
                        break

                if not position:
                    logging.warning(f"⚠️ {symbol}: No position found")
                    return False

                broker_qty = int(abs(float(position.qty)))
                if broker_qty <= 0:
                    logging.warning(f"⚠️ {symbol}: No position to set stop-loss on")
                    return False

                # REBAL-40-50-10: a stop-loss is a SELL - it may never
                # cover more shares than this bot can prove it owns
                # (min(broker_qty, own_qty)). Fail closed when ownership
                # cannot be proven.
                sell_cap = self._sell_qty_cap(symbol, broker_qty)
                if sell_cap <= 0:
                    logging.info(
                        f"🚫 {symbol}: no ledger-proven own "
                        f"quantity - refusing to place a stop-loss"
                    )
                    return False
                requested = (
                    int(quantity) if quantity and int(quantity) > 0 else broker_qty
                )
                qty = int(min(broker_qty, sell_cap, requested))
                if qty <= 0:
                    logging.warning(
                        f"⚠️ {symbol}: No sellable quantity to stop out"
                    )
                    return False

                # Check if shares are available for trading (not held for pending orders)
                # Use the position's market_value and avg_entry_price to verify available shares
                try:
                    # Get fresh position data
                    positions = self.trading_client.get_all_positions()
                    position_data = None
                    for p in positions:
                        if p.symbol == symbol:
                            position_data = p
                            break

                    if not position_data:
                        logging.info(f"⏭️ {symbol}: Position no longer exists")
                        return False

                    # Check if position has available shares (not locked)
                    # If market_value is 0 or very small, shares might be locked
                    if float(position_data.market_value) <= 0:
                        logging.info(f"⏭️ {symbol}: No available shares (possibly held for orders)")
                        return False

                except Exception as e:
                    logging.warning(f"⚠️ {symbol}: Could not verify position availability: {e}")
            except Exception as e:
                logging.warning(f"⚠️ {symbol}: Could not get position: {e}")
                return False

            # Place a stop-loss order (sell if price drops below stop_price)
            from alpaca.trading.requests import StopOrderRequest

            stop_order = StopOrderRequest(
                symbol=symbol,
                qty=qty,
                side=OrderSide.SELL,
                stop_price=stop_price,
                time_in_force=TimeInForce.DAY
            )

            order = self.trading_client.submit_order(order_data=stop_order)

            # EXEC-004: record the stop-loss order in the ledger exactly
            # like any other broker order — a SUBMITTED trades row with the
            # broker_order_id so the fill poller can reconcile the fill.
            # Recording only: the placement logic above is unchanged.
            _ledger_log_submitted(
                getattr(self, "db", None),
                {
                    "session_id": getattr(self, "session_id", None),
                    "symbol": symbol,
                    "side": "SELL",
                    "qty": qty,
                    "price": stop_price,
                    "pnl": None,  # NULL until the broker confirms the fill.
                    "signal": "SELL",
                    "rsi": None,
                    "order_time": datetime.now(timezone.utc).isoformat(),
                    "status": "SUBMITTED",
                    "broker_order_id": (
                        str(order.id) if getattr(order, "id", None) else None
                    ),
                    "notes": f"STOP-LOSS stop=${stop_price:.2f}",
                },
                context="STOP-LOSS",
            )

            logging.info(f"🛑 STOP-LOSS ORDER PLACED: {symbol} - Stop: ${stop_price:.2f}, Qty: {qty}")
            return True

        except Exception as e:
            logging.error(f"❌ Failed to place stop-loss for {symbol}: {e}")
            return False

    def _place_portfolio_order(self, symbol, quantity, side, reason):
        """Place a portfolio management order"""
        try:
            order_side = OrderSide.SELL if side.lower() == 'sell' else OrderSide.BUY

            if order_side == OrderSide.SELL:
                # REBAL-40-50-10: a portfolio SELL may never exceed the
                # ledger-proven own quantity, and never exceeds the broker
                # position either. Fail closed when ownership cannot be
                # proven.
                own_qty = self._proven_own_qty(symbol)
                if own_qty <= 0:
                    logging.info(
                        f"🚫 Refusing portfolio SELL for "
                        f"{symbol}: no ledger-proven own quantity"
                    )
                    return False
                broker_qty = self._broker_position_qty(symbol)
                if broker_qty <= 0:
                    # The broker bound is UNAVAILABLE (the position read
                    # raised, or the symbol is absent from the broker
                    # positions). An unavailable bound is NOT a licence to
                    # sell: the requested amount is not a broker fact.
                    # Fail closed - refuse the SELL and submit no order.
                    logging.info(
                        f"🚫 Refusing portfolio SELL for "
                        f"{symbol}: broker position unavailable - "
                        f"no broker-side bound can be established"
                    )
                    return False
                # Single source of truth for the bound: the helper already
                # refuses when EITHER bound is unavailable.
                sell_cap = self._sell_qty_cap(symbol, broker_qty)
                if sell_cap <= 0:
                    logging.info(
                        f"🚫 Refusing portfolio SELL for "
                        f"{symbol}: no sellable quantity within "
                        f"min(broker_qty, ledger-proven own_qty)"
                    )
                    return False
                quantity = int(min(int(quantity), sell_cap))
                if quantity <= 0:
                    logging.info(
                        f"🚫 Refusing portfolio SELL for "
                        f"{symbol}: nothing sellable"
                    )
                    return False

            market_order_data = MarketOrderRequest(
                symbol=symbol,
                qty=quantity,
                side=order_side,
                time_in_force=TimeInForce.DAY
            )

            order = self.trading_client.submit_order(order_data=market_order_data)

            logging.info("\n" + "-"*40)
            logging.info(f"📋 PORTFOLIO ACTION: {side.upper()} {quantity} {symbol}")
            logging.info(f"🎯 Reason: {reason}")
            logging.info(f"💼 Order Status: Submitted")
            logging.info("-"*40)

            # Log to database if available
            # EXEC-004: the old insert_data('trades', ...) call wrote a row
            # with keys that do not exist in the trades schema ('quantity',
            # 'reason', 'timestamp', no status/broker_order_id) — the insert
            # failed silently and portfolio orders never reached the ledger
            # (a root cause of the ledger-vs-broker quantity gap). Persist a
            # proper SUBMITTED lifecycle row instead, exactly like
            # execute_trade, so the fill poller can reconcile the fill.
            #
            # EXEC-004 review fix: use the current market price as the
            # reference price instead of 0. The fill poller only updates
            # avg_fill_price (never `price`), so a market order stored with
            # price 0 would show 0 forever in every position/avg-price view.
            reference_price = None
            try:
                quote = self.trading_client.get_market_data(symbol)
                if quote is not None:
                    close = quote.iloc[-1].get("close")
                    reference_price = float(close) if close is not None else None
            except Exception as e:
                logging.debug(
                    f"Portfolio ledger row: no reference price for {symbol} ({e})"
                )
            _ledger_log_submitted(
                getattr(self, "db", None),
                {
                    "session_id": getattr(self, "session_id", None),
                    "symbol": symbol,
                    "side": str(getattr(order_side, "value", order_side)).upper(),
                    "qty": quantity,
                    "price": reference_price,  # market order: current quote
                    "pnl": None,  # NULL until the broker confirms the fill.
                    "signal": side.upper(),
                    "rsi": None,
                    "order_time": datetime.now(timezone.utc).isoformat(),
                    "status": "SUBMITTED",
                    "broker_order_id": (
                        str(order.id) if getattr(order, "id", None) else None
                    ),
                    "notes": f"Portfolio Management: {reason}",
                },
                context="PORTFOLIO",
            )

            # Send email notification for portfolio actions
            try:
                price = float(order.fill_price) if order.fill_price else 0
            except:
                price = 0
            self.send_trade_notification(
                trade_type=side.upper(),
                symbol=symbol,
                quantity=quantity,
                price=price,
                side=side.upper(),
                analysis={'reason': reason}
            )

            return True

        except Exception as e:
            logging.error(f"❌ Portfolio order failed for {symbol}: {e}")
            return False

    def _resolve_loop_delay(self, explicit_loop_delay: Optional[int] = None) -> int:
        """
        Resolve continuous-loop delay.

        `None` uses the effective schema-backed `loop_delay_seconds` value.
        Explicit non-negative numeric values take precedence; zero means no
        delay. Negative or non-numeric explicit values are rejected before the
        continuous loop starts.
        """
        if explicit_loop_delay is None:
            return int(self.loop_delay_seconds)
        if isinstance(explicit_loop_delay, bool) or not isinstance(explicit_loop_delay, (int, float)):
            raise ValueError("loop_delay must be a non-negative number or None")
        if explicit_loop_delay < 0:
            raise ValueError("loop_delay must be >= 0")
        if float(explicit_loop_delay).is_integer():
            return int(explicit_loop_delay)
        return explicit_loop_delay

    def run_continuous_loop(self, max_symbols: int = 30, max_trades: int = 2, loop_delay: Optional[int] = None, summary_interval: int = 30, use_ai: bool = None):
        """Run trading bot in continuous loop with periodic summaries"""
        loop_delay = self._resolve_loop_delay(loop_delay)
        loop_count = 0
        total_trades = 0
        total_opportunities = 0
        loop_performance = []
        ticker_positions = {}  # Track cumulative positions per ticker
        ticker_transactions = {}  # Track all transactions per ticker
        start_time = datetime.now(timezone.utc)

        print("\n" + "="*60)
        print("🔄 CONTINUOUS TRADING MODE ACTIVATED")
        print("="*60)
        print(f"🕰️ Loop Delay: {loop_delay} seconds")
        print(f"📊 Summary Every: {summary_interval} loops")
        print(f"💼 Max Trades Per Loop: {max_trades}")
        print(f"📈 Max Symbols Per Loop: {max_symbols}")
        print(f"\n🛑 Press Ctrl+C to stop gracefully")
        print("="*60)

        try:
            while True:
                loop_count += 1
                loop_start = datetime.now(timezone.utc)

                # STRICT: Check for margin usage at start of each loop
                try:
                    account = self.trading_client.get_account()
                    cash = float(account.cash)
                    if cash < 0:
                        print(f"⚠️  MARGIN WARNING: Cash is negative (${cash:.2f}). No new BUY trades will execute!")
                except:
                    pass

                print(f"\n🔄 LOOP #{loop_count} - {loop_start.strftime('%H:%M:%S')}")
                print("-" * 40)

                # Log market regime and VIX at start of each loop
                if self.enable_regime_filter:
                    try:
                        regime = self.get_current_market_regime()
                        print(f"📊 Market Regime: {regime.get('regime', 'UNKNOWN')} (ADX: {regime.get('adx', 0):.1f})")
                    except Exception as e:
                        logging.debug(f"Could not get regime: {e}")

                try:
                    vix_info = self.get_vix_regime()
                    vix_indicator = ("🟢" if vix_info['regime'] == 'LOW'
                                     else "🟡" if vix_info['regime'] == 'NORMAL'
                                     else "🟠" if vix_info['regime'] == 'HIGH'
                                     else "🔴")
                    print(f"{vix_indicator} VIX: {vix_info['vix_level']} ({vix_info['regime']})"
                          + (" - sizing reduced" if vix_info['should_reduce_sizing'] else ""))
                except Exception as e:
                    logging.debug(f"Could not display VIX: {e}")

                # DB-GROWTH-FIX: nightly retention pruning (no-op outside
                # the nightly window / while the market is open).
                self._maybe_run_retention_prune()

                try:
                    # Start session for this loop
                    self.start_session()

                    # Run analysis
                    ai_enabled = use_ai if use_ai is not None else self.ai.is_configured
                    result = self.run_analysis(max_symbols=max_symbols, max_trades=max_trades, use_ai=ai_enabled)
                    try:
                        logging.info(_data_plan.summary_line("cycle"))
                        _data_plan.reset_counter()
                    except Exception:
                        pass

                    # Track performance
                    loop_end = datetime.now(timezone.utc)
                    loop_duration = (loop_end - loop_start).total_seconds()

                    # Get loop stats and trade details
                    loop_trades = getattr(self, '_last_loop_trades', 0)
                    loop_opportunities = getattr(self, '_last_loop_opportunities', 0)
                    loop_trade_details = getattr(self, '_last_loop_trade_details', [])

                    # Update ticker tracking
                    for trade in loop_trade_details:
                        symbol = trade['symbol']
                        action = trade['action']
                        quantity = trade['quantity']
                        price = trade['price']
                        total_value = trade['total_value']
                        reasoning = f"RSI: {trade['rsi']:.1f}, {trade['signal_strength']}"
                        if trade['ai_insight']:
                            reasoning += f", AI: {trade['ai_insight'][:30]}{'...' if len(trade['ai_insight']) > 30 else ''}"

                        # Initialize ticker tracking if new
                        if symbol not in ticker_positions:
                            ticker_positions[symbol] = {
                                'net_shares': 0,
                                'total_invested': 0,
                                'avg_price': 0,
                                'total_buys': 0,
                                'total_sells': 0,
                                'buy_value': 0,
                                'sell_value': 0,
                                'last_reasoning': '',
                                'first_loop': loop_count,
                                'last_loop': loop_count
                            }
                            ticker_transactions[symbol] = []

                        # Update position tracking
                        pos = ticker_positions[symbol]
                        pos['last_loop'] = loop_count
                        pos['last_reasoning'] = reasoning

                        if action == 'BUY':
                            pos['net_shares'] += quantity
                            pos['total_buys'] += quantity
                            pos['buy_value'] += total_value
                            pos['total_invested'] += total_value
                        else:  # SELL
                            pos['net_shares'] -= quantity
                            pos['total_sells'] += quantity
                            pos['sell_value'] += total_value
                            pos['total_invested'] -= total_value

                        # Calculate average price for current position
                        if pos['net_shares'] > 0 and pos['buy_value'] > 0:
                            pos['avg_price'] = pos['buy_value'] / pos['total_buys'] if pos['total_buys'] > 0 else price

                        # Store transaction
                        ticker_transactions[symbol].append({
                            'loop': loop_count,
                            'action': action,
                            'quantity': quantity,
                            'price': price,
                            'value': total_value,
                            'reasoning': reasoning,
                            'timestamp': loop_start
                        })

                    total_trades += loop_trades
                    total_opportunities += loop_opportunities

                    loop_stats = {
                        'loop_number': loop_count,
                        'timestamp': loop_start,
                        'duration': loop_duration,
                        'trades': loop_trades,
                        'opportunities': loop_opportunities,
                        'symbols_analyzed': max_symbols
                    }
                    loop_performance.append(loop_stats)

                    print(f"✅ Loop #{loop_count} complete: {loop_trades} trades, {loop_opportunities} opportunities ({loop_duration:.1f}s)")

                    # Show AI status at the end of each loop
                    self._show_ai_status(loop_count)

                    # End session
                    self.end_session()

                    # Execute any pending entry tranches (tranche 2 & 3 follow-ups)
                    try:
                        self._execute_pending_entry_tranches()
                    except Exception as e:
                        logging.debug(f"Pending tranche execution failed: {e}")

                    # Portfolio optimisation (every N loops)
                    if (self.portfolio_optimizer is not None
                            and loop_count % self.portfolio_opt_interval_loops == 0):
                        try:
                            opt_result = self.portfolio_optimizer.run_optimization_pass(self)
                            if opt_result and opt_result.get('rebalance_trades'):
                                print(
                                    f"📊 Portfolio Optimisation: "
                                    f"Sharpe {opt_result['current_sharpe']:.3f} → "
                                    f"{opt_result['optimal_sharpe']:.3f} "
                                    f"({len(opt_result['rebalance_trades'])} suggestions)"
                                )
                        except Exception as e:
                            logging.warning(f"Portfolio optimisation failed in loop: {e}")

                    # Adaptive learning (every N loops)
                    try:
                        if (loop_count % self.learning_interval_loops == 0
                                and hasattr(self, 'adaptive_learning')
                                and self.adaptive_learning is not None):
                            changes = self.adaptive_learning.run_analysis_and_apply(self)
                            if changes:
                                print(f"🧠 Adaptive learning updated {len(changes)} parameters")
                    except Exception as e:
                        logging.debug(f"Adaptive learning failed in loop: {e}")

                    # Show summary every N loops
                    if loop_count % summary_interval == 0:
                        self._show_performance_summary(loop_count, loop_performance, total_trades, total_opportunities, start_time, ticker_positions, ticker_transactions)

                        # Send Telegram summary notification
                        try:
                            account = self.trading_client.get_account()
                            portfolio_value = float(account.portfolio_value)
                            positions = len(self.trading_client.get_all_positions())
                            # Calculate unrealized P&L
                            unrealized_pl = sum(float(p.unrealized_pl) for p in self.trading_client.get_all_positions())
                            self.send_summary_notification(loop_count, total_trades, portfolio_value, unrealized_pl, positions)
                        except Exception as e:
                            logging.debug(f"Could not send summary: {e}")

                        # Keep only recent performance data (last 100 loops) to manage memory
                        if len(loop_performance) > 100:
                            loop_performance = loop_performance[-100:]

                except Exception as e:
                    print(f"❌ Loop #{loop_count} failed: {e}")
                    logging.error(f"Loop #{loop_count} failed: {e}")

                    # End session even if failed
                    try:
                        self.end_session()
                    except:
                        pass

                # Wait before next loop
                if loop_delay > 0:
                    print(f"🕰️ Waiting {loop_delay} seconds until next loop...")
                    time.sleep(loop_delay)

        except KeyboardInterrupt:
            print(f"\n\n🛑 CONTINUOUS MODE STOPPED BY USER")
            print(f"📈 Final Stats: {loop_count} loops, {total_trades} trades, {total_opportunities} opportunities")
            self._show_performance_summary(loop_count, loop_performance, total_trades, total_opportunities, start_time, ticker_positions, ticker_transactions, final=True)
            self._finalize_active_session_on_shutdown(reason="user-keyboard-interrupt")
        # BOT-002: systemd sends SIGTERM (not SIGINT) when `systemctl
        # stop` runs. KeyboardInterrupt does NOT fire on SIGTERM, so
        # the bot would die mid-loop with the in-progress session left
        # ACTIVE in the DB. Translate SIGTERM into the same graceful
        # shutdown path so end_session() always runs and the session
        # row is finalized cleanly.
        except SystemExit as _exc:
            self._finalize_active_session_on_shutdown(reason="system-exit")
            raise

    def _show_ai_status(self, loop_count: int):
        """Show AI provider status and health check"""
        if not self.ai or not self.ai.is_configured:
            print("\n🤖 AI STATUS: Not configured")
            return

        print("\n" + "="*50)
        print(f"🤖 AI PROVIDER STATUS - Loop #{loop_count}")
        print("="*50)

        # Check each provider status
        providers_status = {
            'openai': {'name': 'OpenAI GPT', 'emoji': '🟢'},
            'google': {'name': 'Google Gemini', 'emoji': '🟡'},
            'huggingface': {'name': 'Hugging Face', 'emoji': '🔴'},
            'openrouter': {'name': 'OpenRouter', 'emoji': '🟢'},
            'mistral': {'name': 'Mistral AI', 'emoji': '🟢'},
            'cohere': {'name': 'Cohere', 'emoji': '🟢'}
        }

        # Get failure information from AI agent
        failed_providers = set()
        failure_counts = {}
        if hasattr(self.ai, 'failed_providers'):
            failed_providers = self.ai.failed_providers
        if hasattr(self.ai, 'provider_failure_count'):
            failure_counts = self.ai.provider_failure_count

        # Get rate limit status
        rate_limit_info = ""
        if self.rate_limit_detected:
            rate_limit_info = " (RATE LIMITED)"

        # Check AI agent status
        ai_health = "🟢 Healthy" if self.ai.is_configured and not self.rate_limit_detected else "🟡 Limited"
        if self.rate_limit_detected:
            ai_health = "🔴 Rate Limited"

        print(f"Overall AI Health: {ai_health}{rate_limit_info}")

        # Show individual providers
        for provider_key, provider_info in providers_status.items():
            if provider_key == 'huggingface':
                status = "🔴 Disabled (API deprecated)"
            elif provider_key in failed_providers and provider_key in failure_counts:
                # Show rate limit or failure info
                fail_count = failure_counts[provider_key]
                status = f"🟡 Rate Limited ({fail_count} failures)"
            elif provider_key == 'google' and hasattr(self.ai, 'daily_request_count'):
                daily_count = getattr(self.ai, 'daily_request_count', 0)
                status = f"🟡 Active ({daily_count}/200 daily requests)"
            elif provider_key in ['openai', 'openrouter', 'mistral', 'cohere']:
                status = "🟢 Active" if not self.rate_limit_detected else "🟡 Standby"
            else:
                status = "🟢 Available"

            print(f"{provider_info['name']}: {status}")

        # Show current provider priority if available
        try:
            if hasattr(self.ai, 'provider_priority'):
                current_provider = getattr(self.ai, 'current_provider', 'Auto')
                print(f"Current Provider: {current_provider}")
        except:
            pass

        # Show request stats if available
        try:
            if hasattr(self.ai, 'total_requests'):
                total_requests = getattr(self.ai, 'total_requests', 0)
                successful_requests = getattr(self.ai, 'successful_requests', 0)
                success_rate = (successful_requests / total_requests * 100) if total_requests > 0 else 0
                print(f"Session Stats: {successful_requests}/{total_requests} requests ({success_rate:.1f}% success)")
        except:
            pass

        print("="*50)

    def _show_performance_summary(self, loop_count: int, performance_data: list, total_trades: int, total_opportunities: int, start_time: datetime, ticker_positions: dict = None, ticker_transactions: dict = None, final: bool = False):
        """Show detailed performance summary with ticker analysis"""
        current_time = datetime.now(timezone.utc)
        total_runtime = (current_time - start_time).total_seconds()

        summary_title = "FINAL PERFORMANCE SUMMARY" if final else f"PERFORMANCE SUMMARY - LOOP {loop_count}"
        print("\n" + "="*70)
        print(f"📈 {summary_title}")
        print("="*70)

        # Overall stats
        print(f"🕰️ Total Runtime: {total_runtime/3600:.1f} hours ({total_runtime/60:.1f} minutes)")
        print(f"🔄 Loops Completed: {loop_count}")
        print(f"💼 Total Trades: {total_trades}")
        print(f"📊 Total Opportunities: {total_opportunities}")
        print(f"🎯 Trade Rate: {(total_trades/loop_count):.2f} trades per loop")
        print(f"🔍 Opportunity Rate: {(total_opportunities/loop_count):.2f} opportunities per loop")

        # Recent performance (last 10 loops)
        if len(performance_data) >= 10:
            recent_data = performance_data[-10:]
            recent_trades = sum(loop['trades'] for loop in recent_data)
            recent_opportunities = sum(loop['opportunities'] for loop in recent_data)
            avg_duration = sum(loop['duration'] for loop in recent_data) / len(recent_data)

            print(f"\n🔥 RECENT PERFORMANCE (Last 10 loops):")
            print(f"   💼 Trades: {recent_trades} ({recent_trades/10:.2f} per loop)")
            print(f"   📊 Opportunities: {recent_opportunities} ({recent_opportunities/10:.2f} per loop)")
            print(f"   ⏱️ Avg Duration: {avg_duration:.1f} seconds per loop")

        # Portfolio status
        try:
            portfolio = self.analyze_portfolio()
            if portfolio:
                print(f"\n💰 CURRENT PORTFOLIO STATUS:")
                print(f"   Total Value: ${portfolio['total_value']:,.2f}")
                print(f"   Unrealized P&L: ${portfolio['total_unrealized_pnl']:,.2f}")
                print(f"   Win Rate: {portfolio['win_rate']:.1f}%")
                print(f"   Cash: {portfolio['cash_percentage']:.1f}%")
                print(f"   Concentration Risk: {portfolio['concentration_risk']:.1f}%")
        except Exception as e:
            print(f"   Portfolio analysis failed: {e}")

        # Ticker positions analysis
        if ticker_positions and len(ticker_positions) > 0:
            print(f"\n📈 TICKER POSITIONS SUMMARY ({len(ticker_positions)} tickers):")
            print("-" * 70)

            # Sort by absolute position value
            sorted_tickers = sorted(ticker_positions.items(),
                                  key=lambda x: abs(x[1]['total_invested']), reverse=True)

            for symbol, pos in sorted_tickers:
                net_shares = pos['net_shares']
                total_invested = pos['total_invested']
                avg_price = pos['avg_price']
                buys = pos['total_buys']
                sells = pos['total_sells']
                reasoning = pos['last_reasoning']
                loops_span = f"Loop {pos['first_loop']}-{pos['last_loop']}" if pos['first_loop'] != pos['last_loop'] else f"Loop {pos['first_loop']}"

                position_type = "🟢 LONG" if net_shares > 0 else "🔴 SHORT" if net_shares < 0 else "⚪ CLOSED"

                print(f"\n🎢 {symbol:6s} {position_type}")
                print(f"   📊 Position: {net_shares:+.0f} shares @ ${avg_price:.2f} avg = ${total_invested:+,.2f}")
                print(f"   📈 Activity: {buys} buys, {sells} sells over {loops_span}")
                print(f"   🧠 Last Reason: {reasoning}")

                # Show recent transactions for this ticker
                if ticker_transactions and symbol in ticker_transactions:
                    recent_trades = ticker_transactions[symbol][-3:]  # Last 3 trades
                    if len(ticker_transactions[symbol]) > 3:
                        print(f"   📉 Recent Trades (last 3 of {len(ticker_transactions[symbol])}):")
                    else:
                        print(f"   📉 All Trades:")

                    for trade in recent_trades:
                        action_emoji = "🟢" if trade['action'] == 'BUY' else "🔴"
                        print(f"      {action_emoji} Loop {trade['loop']:2d}: {trade['action']} {trade['quantity']:2.0f} @ ${trade['price']:.2f} (${trade['value']:,.2f})")

        # Trading activity timeline (if not final summary)
        if not final and len(performance_data) >= 5:
            print(f"\n📉 RECENT LOOP ACTIVITY:")
            for loop_data in performance_data[-5:]:
                timestamp = loop_data['timestamp'].strftime('%H:%M:%S')
                print(f"   Loop {loop_data['loop_number']:3d} ({timestamp}): {loop_data['trades']} trades, {loop_data['opportunities']} opportunities")

        print("="*70)
        if not final:
            print(f"🚀 Continuing trading loop...")

def main():
    """Main bot execution with option for continuous mode"""
    import sys
    import argparse

    try:
        _data_plan.resolve_plan()
    except _data_plan.AlpacaDataPlanError as _plan_err:
        print(f"FATAL: {_plan_err}", file=sys.stderr)
        logging.critical(f"FATAL: {_plan_err}")
        sys.exit(2)

    try:
        # Parse command line arguments
        parser = argparse.ArgumentParser(description='Enhanced Trading Bot with AI')
        parser.add_argument('--continuous', '-c', action='store_true',
                          help='Run in continuous mode (default: single session)')
        parser.add_argument('--delay', '-d', type=int, default=None,
                          help='Seconds between loops in continuous mode (default: configured loop_delay_seconds)')
        parser.add_argument('--max-symbols', type=int, default=30,
                          help='Maximum symbols to analyze per loop (default: 30)')
        parser.add_argument('--max-trades', type=int, default=2,
                          help='Maximum trades to execute per loop (default: 2)')
        parser.add_argument('--summary-interval', type=int, default=30,
                          help='Show/send summary every N loops (default: 30 = ~5 min)')
        parser.add_argument('--logs', '-l', type=int, default=0,
                          help='Show last N lines of logs (default: 0 = off, use 50 for last 50 lines)')
        parser.add_argument('--tail', '-t', action='store_true',
                          help='Tail the log file continuously (like tail -f)')

        # Stop-Loss Configuration
        parser.add_argument('--stop-loss', type=float, default=8.0,
                          help='Stop-loss percentage (default: 8.0)')
        parser.add_argument('--take-profit', type=float, default=15.0,
                          help='Take profit percentage (default: 15.0)')
        parser.add_argument('--no-stop-loss', action='store_true',
                          help='Disable stop-loss system')

        # ATR-based Position Sizing
        parser.add_argument('--risk-per-trade', type=float, default=2.0,
                          help='Risk percentage per trade (default: 2.0)')
        parser.add_argument('--max-position', type=float, default=5.0,
                          help='Max position size as %% of portfolio (default: 5.0)')
        parser.add_argument('--no-atr-sizing', action='store_true',
                          help='Disable ATR-based position sizing (use fixed instead)')

        # Max Drawdown Protection
        parser.add_argument('--max-drawdown', type=float, default=10.0,
                          help='Max drawdown %% before pausing trading (default: 10.0)')
        parser.add_argument('--no-drawdown-protection', action='store_true',
                          help='Disable max drawdown protection')

        # Daily Loss Limit
        parser.add_argument('--daily-loss-limit', type=float, default=5.0,
                          help='Daily loss %% limit - stop trading if exceeded (default: 5.0)')
        parser.add_argument('--no-daily-loss-limit', action='store_true',
                          help='Disable daily loss limit')

        # AI configuration flags
        parser.add_argument('--ai-ticker-analysis', action='store_true', default=False,
                          help='Enable AI to read articles for each ticker (slower, more detailed)')
        parser.add_argument('--ai-ticker-selection', action='store_true', default=False,
                          help='Enable AI-based ticker selection (default: off - use rolling list)')
        parser.add_argument('--no-ai-ticker-selection', action='store_true',
                          help='Disable AI-based ticker selection (use rolling list)')
        parser.add_argument('--ai-market-summary', action='store_true', default=False,
                          help='Enable AI market summary (reads 5 tickers for sentiment)')
        parser.add_argument('--no-ai-market-summary', action='store_true',
                          help='Disable AI market sentiment summaries')
        parser.add_argument('--no-ai', action='store_true',
                          help='Disable ALL AI features (pure technical analysis mode)')

        # Multi-timeframe analysis
        parser.add_argument('--multi-timeframe', action='store_true', default=True,
                          help='Use multi-timeframe analysis (daily + hourly)')
        parser.add_argument('--no-multi-timeframe', action='store_true', default=False,
                          help='Disable multi-timeframe analysis (use daily only)')

        # Volume confirmation
        parser.add_argument('--no-volume-confirmation', action='store_true', default=False,
                          help='Disable volume confirmation for signals')

        # Earnings filter
        parser.add_argument('--earnings-filter', type=int, default=3,
                          help='Days before earnings to skip trades (default: 3, 0 to disable)')

        # SPY Relative Strength filter
        parser.add_argument('--no-sp-filter', action='store_true', default=False,
                          help='Disable SPY relative strength filter (buy stocks outperforming SPY)')

        # Liquidity filter
        parser.add_argument('--no-liquidity-filter', action='store_true', default=False,
                          help='Disable liquidity filter (skip low-volume stocks)')
        parser.add_argument('--min-volume', type=int, default=1000000,
                          help='Minimum daily volume for liquidity filter (default: 1M)')

        # Sector rotation filter
        parser.add_argument('--no-sector-filter', action='store_true', default=False,
                          help='Disable sector rotation filter')

        # Correlation check
        parser.add_argument('--no-correlation-check', action='store_true', default=False,
                          help='Disable correlation check with existing positions')
        parser.add_argument('--max-correlation', type=float, default=0.7,
                          help='Maximum correlation allowed (default: 0.7)')

        # Beta exposure check
        parser.add_argument('--no-beta-check', action='store_true', default=False,
                          help='Disable portfolio beta check')
        parser.add_argument('--max-beta', type=float, default=1.5,
                          help='Maximum portfolio beta allowed (default: 1.5)')

        # ATR-based stop-loss
        parser.add_argument('--no-atr-stop', action='store_true', default=False,
                          help='Disable ATR-based stop-loss (use fixed percentage)')
        parser.add_argument('--atr-stop-multiplier', type=float, default=2.0,
                          help='ATR multiplier for stop-loss (default: 2.0)')

        # Historical data download
        parser.add_argument('--download-historical', type=str, default=None,
                          help='Download historical OHLCV data for symbol(s). Can be single symbol (AAPL) or comma-separated (AAPL,MSFT,GOOG)')
        parser.add_argument('--historical-years', type=int, default=3,
                          help='Number of years of historical data to download (default: 3)')

        # Data pipeline commands
        parser.add_argument('--backfill', action='store_true', default=False,
                          help='Run full backfill for all portfolio symbols')
        parser.add_argument('--backfill-symbol', type=str, default=None,
                          help='Backfill a single symbol')
        parser.add_argument('--sync', action='store_true', default=False,
                          help='Run incremental daily sync')
        parser.add_argument('--data-health', action='store_true', default=False,
                          help='Show data quality report')
        parser.add_argument('--list-gaps', action='store_true', default=False,
                          help='Show missing data ranges')
        parser.add_argument('--create-tables', action='store_true', default=False,
                          help='Create OHLCV database tables (prints SQL)')

        # Market Regime options
        parser.add_argument('--show-regime', action='store_true', default=False,
                          help='Show current market regime (ADX-based)')
        parser.add_argument('--regime-symbol', type=str, default='SPY',
                          help='Symbol for regime detection (default: SPY)')
        parser.add_argument('--adx-period', type=int, default=14,
                          help='ADX calculation period (default: 14)')
        parser.add_argument('--trend-threshold', type=float, default=25.0,
                          help='ADX threshold for trending (default: 25)')
        parser.add_argument('--range-threshold', type=float, default=20.0,
                          help='ADX threshold for ranging (default: 20)')
        parser.add_argument('--force-regime', type=str, default=None, choices=['TRENDING_BULLISH', 'TRENDING_BEARISH', 'RANGING', 'TRANSITIONING'],
                          help='Override regime detection for testing')
        parser.add_argument('--no-regime-filter', action='store_true', default=False,
                          help='Disable regime filtering')

        args = parser.parse_args()

        # Handle regime display
        if args.show_regime:
            from src.analysis.market_regime import MarketRegimeClassifier
            from src.database.simple_rest import SimpleSupabaseREST

            db = SimpleSupabaseREST()
            classifier = MarketRegimeClassifier(
                db=db,
                regime_symbol=args.regime_symbol,
                adx_period=args.adx_period,
                trend_threshold=args.trend_threshold,
                range_threshold=args.range_threshold
            )

            print(f"\\n📊 Market Regime for {args.regime_symbol}")
            print("=" * 40)

            result = classifier.calculate_current_regime()
            print(f"Regime:     {result['regime']}")
            print(f"ADX:        {result['adx']:.1f}")
            print(f"+DI:        {result['plus_di']:.1f}")
            print(f"-DI:        {result['minus_di']:.1f}")

            mods = classifier.get_strategy_modifiers(result['regime'])
            print(f"\\nStrategy Modifiers:")
            print(f"  Description: {mods['description']}")
            print(f"  RSI Buy Threshold: {mods['rsi_buy_threshold']}")
            print(f"  RSI Sell Threshold: {mods['rsi_sell_threshold']}")
            print(f"  Position Size: {mods['position_size_multiplier']}x")
            print(f"  Stop Loss Multiplier: {mods['stop_loss_multiplier']}x")
            return

        # Handle historical data download request
        if args.download_historical or args.backfill or args.backfill_symbol or args.sync or args.data_health or args.list_gaps or args.create_tables:
            from src.data.historical_pipeline import HistoricalDataPipeline
            from src.database.simple_rest import SimpleSupabaseREST

            # Initialize pipeline
            pipeline = HistoricalDataPipeline()

            # Try to get Supabase connection
            try:
                db = SimpleSupabaseREST()
                if db.is_available():
                    pipeline.db = db
            except:
                pass

            # Create tables
            if args.create_tables:
                print("📋 Creating OHLCV tables in Supabase...")
                pipeline.create_database_tables()
                return

            # Download single symbol(s)
            if args.download_historical:
                print(f"📥 Downloading historical data...")
                symbols = [s.strip() for s in args.download_historical.split(',')]

                for symbol in symbols:
                    print(f"   Downloading {symbol}...")
                    df = pipeline.fetch_daily_ohlcv(symbol)
                    if df is not None:
                        pipeline.save_to_csv(df, symbol, 'daily')
                        min_date = df['date'].min()
                        max_date = df['date'].max()
                        print(f"   ✓ {symbol}: {len(df)} days ({min_date} to {max_date})")
                    else:
                        print(f"   ✗ {symbol}: Failed to download")

                print("📥 Historical data download complete!")
                return

            # Backfill single symbol
            if args.backfill_symbol:
                print(f"🔄 Backfilling {args.backfill_symbol}...")
                success = pipeline.sync_symbol(args.backfill_symbol, years=args.historical_years)
                if success:
                    print(f"✅ Backfill complete for {args.backfill_symbol}")
                else:
                    print(f"❌ Backfill failed for {args.backfill_symbol}")
                return

            # Backfill all portfolio symbols
            if args.backfill:
                print("🔄 Running full backfill for portfolio...")
                try:
                    positions = self.trading_client.get_all_positions()
                    symbols = list(set([p.symbol for p in positions]))
                except:
                    symbols = []

                if symbols:
                    results = pipeline.backfill_symbols(symbols, years=args.historical_years, delay=0.5)
                    success = sum(1 for v in results.values() if v)
                    print(f"📥 Backfill complete: {success}/{len(symbols)} symbols")
                else:
                    print("❌ No positions found")
                return

            # Daily sync
            if args.sync:
                print("🔄 Running daily sync...")
                results = pipeline.daily_sync()
                success = sum(1 for v in results.values() if v)
                print(f"📥 Daily sync complete: {success} symbols updated")
                return

            # Data health check
            if args.data_health:
                print("📊 Data Health Report")
                print("=" * 50)

                # Get all downloaded symbols
                import os
                import glob
                files = glob.glob(f"{pipeline.data_dir}/*_daily_*.csv")
                symbols = list(set([os.path.basename(f).split('_')[0] for f in files]))

                for symbol in symbols[:20]:  # Limit to 20
                    health = pipeline.check_data_health(symbol)
                    status = "✅" if health['status'] == 'healthy' else "⚠️"
                    print(f"{status} {symbol}: {health.get('total_days', 0)} days, {health.get('date_range', 'N/A')}")
                    if health.get('issues'):
                        print(f"   Issues: {', '.join(health['issues'])}")
                return

            # List gaps
            if args.list_gaps:
                print("📋 Data Gaps")
                print("=" * 50)

                import os
                import glob
                files = glob.glob(f"{pipeline.data_dir}/*_daily_*.csv")
                symbols = list(set([os.path.basename(f).split('_')[0] for f in files]))

                for symbol in symbols[:20]:
                    gaps = pipeline.check_data_gaps(symbol)
                    if gaps and 'error' not in gaps[0]:
                        print(f"⚠️ {symbol}: {len(gaps)} gaps found")
                        for gap in gaps[:3]:
                            print(f"   {gap['start']} to {gap['end']}: {gap['missing_days']} days")
                return

        args = parser.parse_args()

        # Handle log viewing options
        log_file = 'trading_bot.log'
        if args.logs > 0 or args.tail:
            import os
            if os.path.exists(log_file):
                if args.tail:
                    # Tail mode - continuous follow
                    print(f"📜 Tailing {log_file} (Ctrl+C to stop)...\n")
                    try:
                        with open(log_file, 'r') as f:
                            # Seek to end of file
                            f.seek(0, 2)
                            while True:
                                line = f.readline()
                                if not line:
                                    time.sleep(0.5)
                                else:
                                    print(line.rstrip())
                    except KeyboardInterrupt:
                        print("\n👋 Log tailing stopped")
                        sys.exit(0)
                else:
                    # Show last N lines
                    with open(log_file, 'r') as f:
                        lines = f.readlines()
                    last_n = args.logs
                    print(f"📜 Last {last_n} lines of {log_file}:\n")
                    for line in lines[-last_n:]:
                        print(line.rstrip())
                    sys.exit(0)
            else:
                print(f"❌ Log file not found: {log_file}")
                sys.exit(1)

        bot = SmartTradingBot()

        # Configure AI settings based on command-line arguments
        if args.no_ai:
            # Disable all AI features
            bot.configure_ai_usage(
                ticker_analysis=False,
                ticker_selection=False,
                market_summary=False
            )
        else:
            # Configure individual AI features
            # Default: ticker analysis OFF (skip article reading), ticker selection OFF (use rolling list), market summary OFF
            # Use --ai-ticker-analysis to enable article reading
            # Use --ai-ticker-selection to enable AI ticker selection (not recommended)
            enable_ticker_analysis = getattr(args, 'ai_ticker_analysis', False)
            enable_market_summary = getattr(args, 'ai_market_summary', False)
            # Default to False for ticker selection - use rolling list instead
            enable_ticker_selection = getattr(args, 'ai_ticker_selection', False)
            bot.configure_ai_usage(
                ticker_analysis=enable_ticker_analysis,
                ticker_selection=enable_ticker_selection,
                market_summary=enable_market_summary
            )

        # Configure Stop-Loss settings
        if hasattr(args, 'stop_loss'):
            bot.stop_loss_pct = args.stop_loss
            bot.take_profit_pct = args.take_profit if hasattr(args, 'take_profit') else 15.0
            bot.enable_stop_loss = not args.no_stop_loss if hasattr(args, 'no_stop_loss') else True
            print(f"🛑 Stop-Loss: {'Enabled' if bot.enable_stop_loss else 'Disabled'}")
            if bot.enable_stop_loss:
                print(f"   Hard Stop: {bot.stop_loss_pct}% | Take Profit: {bot.take_profit_pct}%")

        # Configure ATR-based Position Sizing
        if hasattr(args, 'risk_per_trade'):
            bot.atr_position_size_pct = args.risk_per_trade
            bot.risk_per_trade = bot.atr_position_size_pct / 100  # Convert to decimal
            bot.max_position_pct = args.max_position / 100  # Convert to decimal
            bot.enable_atr_sizing = not args.no_atr_sizing if hasattr(args, 'no_atr_sizing') else True
            print(f"📊 ATR Position Sizing: {'Enabled' if bot.enable_atr_sizing else 'Disabled'}")
            if bot.enable_atr_sizing:
                print(f"   Risk/Trade: {args.risk_per_trade}% | Max Position: {args.max_position}%")

        # Configure Max Drawdown Protection
        if hasattr(args, 'max_drawdown'):
            bot.max_drawdown_pct = args.max_drawdown
            bot.enable_drawdown_protection = not args.no_drawdown_protection if hasattr(args, 'no_drawdown_protection') else True
            print(f"📉 Max Drawdown Protection: {'Enabled' if bot.enable_drawdown_protection else 'Disabled'}")
            if bot.enable_drawdown_protection:
                print(f"   Max Drawdown: {args.max_drawdown}%")

        # Configure Daily Loss Limit
        if hasattr(args, 'daily_loss_limit'):
            bot.daily_loss_limit_pct = args.daily_loss_limit
            bot.enable_daily_loss_limit = not args.no_daily_loss_limit if hasattr(args, 'no_daily_loss_limit') else True
            print(f"📊 Daily Loss Limit: {'Enabled' if bot.enable_daily_loss_limit else 'Disabled'}")
            if bot.enable_daily_loss_limit:
                print(f"   Max Daily Loss: {args.daily_loss_limit}%")

        # Multi-timeframe analysis
        if hasattr(args, 'no_multi_timeframe') and args.no_multi_timeframe:
            bot.enable_multi_timeframe = False

        if bot.enable_multi_timeframe:
            print(f"📊 Multi-Timeframe: Enabled (Daily 70% + Hourly 30%)")

        # Volume confirmation
        if hasattr(args, 'no_volume_confirmation') and args.no_volume_confirmation:
            bot.enable_volume_confirmation = False

        if bot.enable_volume_confirmation:
            print(f"📊 Volume Confirmation: Enabled (volume > 20-day avg required)")

        # Earnings filter
        if hasattr(args, 'earnings_filter'):
            bot.earnings_days_skip = args.earnings_filter
            if bot.earnings_days_skip > 0:
                print(f"📅 Earnings Filter: Enabled (skip {bot.earnings_days_skip} days before earnings)")
            else:
                print(f"📅 Earnings Filter: Disabled")

        # SPY Relative Strength filter
        if hasattr(args, 'no_sp_filter') and args.no_sp_filter:
            bot.enable_sp_filter = False

        if bot.enable_sp_filter:
            print(f"📈 SPY Filter: Enabled (only buy stocks outperforming SPY)")

        # Liquidity filter
        if hasattr(args, 'no_liquidity_filter') and args.no_liquidity_filter:
            bot.enable_liquidity_filter = False
        else:
            if hasattr(args, 'min_volume'):
                bot.min_daily_volume = args.min_volume

        if bot.enable_liquidity_filter:
            print(f"💧 Liquidity Filter: Enabled (min volume: {bot.min_daily_volume/1e6:.1f}M)")

        # Sector rotation filter
        if hasattr(args, 'no_sector_filter') and args.no_sector_filter:
            bot.enable_sector_filter = False

        if bot.enable_sector_filter:
            # Pre-calculate sector scores
            bot.sector_rotation_scores = bot.get_sector_rotation_scores()
            print(f"🏛️ Sector Filter: Enabled (prefer strong sectors)")

        # Correlation check
        if hasattr(args, 'no_correlation_check') and args.no_correlation_check:
            bot.max_correlation = 1.0  # Disable by setting to max
        else:
            if hasattr(args, 'max_correlation'):
                bot.max_correlation = args.max_correlation

        if bot.max_correlation < 1.0:
            print(f"📊 Correlation Check: Enabled (max correlation: {bot.max_correlation})")

        # Beta exposure check
        if hasattr(args, 'no_beta_check') and args.no_beta_check:
            bot.max_portfolio_beta = 99.0  # Disable by setting very high
        else:
            if hasattr(args, 'max_beta'):
                bot.max_portfolio_beta = args.max_beta

        if bot.max_portfolio_beta < 99.0:
            print(f"📈 Beta Check: Enabled (max portfolio beta: {bot.max_portfolio_beta})")

        # ATR-based stop-loss
        if hasattr(args, 'no_atr_stop') and args.no_atr_stop:
            bot.use_atr_stop_loss = False
            print(f"🛑 Stop-Loss: Using fixed {bot.stop_loss_pct}% (ATR disabled)")
        else:
            if hasattr(args, 'atr_stop_multiplier'):
                bot.atr_stop_multiplier = args.atr_stop_multiplier
            print(f"🛑 Stop-Loss: Using {bot.atr_stop_multiplier}x ATR")

        # Show setup instructions if database not available
        bot.show_database_setup()

        # Show database status
        bot.show_database_status()

        if args.continuous:
            print("🔄 Starting in CONTINUOUS mode...")
            resolved_delay = bot._resolve_loop_delay(args.delay)
            print(f"⏱️  Loop delay: {resolved_delay} seconds ({resolved_delay/60:.1f} minutes)")
            bot.run_continuous_loop(
                max_symbols=args.max_symbols,
                max_trades=args.max_trades,
                loop_delay=args.delay,
                summary_interval=args.summary_interval
            )
        else:
            print("🏁 Running SINGLE session (use --continuous for loop mode)...")
            # Start session
            bot.start_session()

            try:
                # Run analysis with AI if configured
                use_ai = bot.ai.is_configured
                if use_ai:
                    logging.info("🧠 AI-enhanced analysis enabled")
                bot.run_analysis(max_symbols=args.max_symbols, max_trades=args.max_trades, use_ai=use_ai)
            finally:
                bot.end_session()

            # Show final summary
            bot.show_database_status()

    except KeyboardInterrupt:
        logging.info("🛑 Bot stopped by user")
    except Exception as e:
        logging.error(f"❌ Bot failed: {e}")
        raise

if __name__ == "__main__":
    main()
