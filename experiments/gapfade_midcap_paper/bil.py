"""GFCASH-BIL — park idle GAPFADE midcap paper cash in BIL (paper only).

Flag-gated cash management for the GAPFADE midcap paper sleeve. The flag
``GAPFADE_PARK_IDLE_IN_BIL`` DEFAULT OFF: unset / empty / "0" / "false"
keeps today's behaviour byte for byte (no BIL orders, no new events, the
runner takes the pre-GFCASH-BIL code path).

When ON, BIL (SPDR 1-3 month T-bill ETF) is a CASH MANAGEMENT INSTRUMENT,
never a gap-fade position:

  - park:      at the open, with no gap-fade candidates that morning and
               no gap-fade buys to fund, buy BIL up to the park target
               (``target_shares``) as a MOO order, whole shares;
  - fund:      on a morning WITH gap-fade buys, sell BIL as a MOO order
               sized to cover planned buys beyond what the cash buffer
               already covers (``funding_shares``); a gap-fade buy is
               NEVER skipped or shrunk because of BIL — the buffer and
               the existing cash still fund today's buys exactly as
               before, and a failed/short sale only logs a warning;
  - re-park:   after gap-fade exits settle, the freed cash is parked
               again at the next open (same park target);
  - buffer:    ``GAPFADE_BIL_CASH_BUFFER_PCT`` (default 3) percent of the
               sleeve's idle cash at decision time stays in cash;
  - records use ``kind="bil"`` so exits, stops, the 3-name cap, open
               exposure and P&L attribution ignore them, and every BIL
               order is logged to events.log as ONE event type
               (``BIL_ORDER``) with side, shares and reason.

The sleeve's capital is GAPFADE's own share of the PAPER account:
``rules.TOTAL_EXPOSURE_CAP_FRACTION`` (30%) of account equity. BIL always
lives inside it: an order's notional can never exceed the sleeve's cash.

Every decision is made from data the caller passes in (no network here);
``bil_price`` is the same pre-market snapshot quote the sleeve uses for
``expected_open``. No BIL quote at decision time => that park/re-park is
skipped with a warning (gap-fade trading is never blocked).
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from datetime import timezone
from pathlib import Path

from experiments.gapfade_midcap_paper import rules

# GFCASH-BIL staleness: a state file older than this (calendar days,
# America/New_York dates) is treated as ABSENT by every reader -- it
# neutralizes the last value left behind when the flag is turned off.
SLEEVE_STATE_MAX_AGE_DAYS = 5

PARK_IDLE_ENV = "GAPFADE_PARK_IDLE_IN_BIL"
CASH_BUFFER_PCT_ENV = "GAPFADE_BIL_CASH_BUFFER_PCT"
DEFAULT_CASH_BUFFER_PCT = 3.0
BIL_SYMBOL = "BIL"
#: GAPFADE-SPARK: the parking ETF is configurable (BIL default; SPY to park
#: idle sleeve cash in SPY). The on/off gate stays GAPFADE_PARK_IDLE_IN_BIL
#: so today's bil.conf drop-ins keep working unchanged.
PARK_SYMBOL_ENV = "GAPFADE_PARK_SYMBOL"
PARKING_SYMBOLS: tuple[str, ...] = ("BIL", "SPY")
BIL_EVENT = "BIL_ORDER"
BIL_KIND = "bil"
# Read-only hand-off file for the MAIN bot (see write_sleeve_state): the
# sleeve's BIL holding after reconcile, at a fixed path inside the state
# dir. BIL-safety is enforced in read_sleeve_state_qty.
SLEEVE_STATE_FILENAME = "bil_sleeve_state.json"
SLEEVE_STATE_PATH_ENV = "GAPFADE_SLEEVE_BIL_STATE"
DEFAULT_STATE_DIR = "/root/trading-data/gapfade-midcap-paper"

# one frozen cash buffer for the whole run so plan() (target math, used for
# sizing and the plan) and the executor (stale-quote re-check) agree.
_buffer_pct_cache: float | None = None


def sleeve_state_path(path=None, state_dir=None) -> Path:
    """Fixed path of the read-only sleeve BIL state file (main-bot input).

    Explicit ``path`` wins, then ``GAPFADE_SLEEVE_BIL_STATE``, then
    ``state_dir`` -- defaulting to the same directory the runner's
    StateStore uses (``GAPFADE_MIDCAP_STATE_DIR`` env or
    ``/root/trading-data/gapfade-midcap-paper``).
    """
    if path:
        return Path(path)
    env = os.environ.get(SLEEVE_STATE_PATH_ENV)
    if env:
        return Path(env)
    if state_dir:
        return Path(state_dir) / SLEEVE_STATE_FILENAME
    runner_dir = os.environ.get("GAPFADE_MIDCAP_STATE_DIR")
    return Path(runner_dir or DEFAULT_STATE_DIR) / SLEEVE_STATE_FILENAME


def _now_ny(now=None):
    return (now or rules.etc_now()).astimezone(rules.ET)


def ny_trading_date(now=None) -> str:
    """Trading date (``YYYY-MM-DD``) in America/New_York, for ``day``."""
    return _now_ny(now).date().isoformat()


def sleeve_state_is_fresh(raw, now=None) -> bool:
    """True when a parsed state payload carries a ``day`` within the window.

    Stale semantics (GFCASH-BIL, both readers): a payload with NO ``day``,
    or whose ``day`` is a malformed date / older than
    :data:`SLEEVE_STATE_MAX_AGE_DAYS` calendar days (America/New_York) than
    the trading date, is ignored -- "no state file" (0 sleeve BIL). This
    neutralizes a file written before the flag was turned off.
    """
    if not isinstance(raw, dict):
        return False
    day = raw.get("day")
    if not isinstance(day, str) or not day.strip():
        return False
    try:
        from datetime import date
        written = date.fromisoformat(day.strip())
    except (TypeError, ValueError):
        return False
    try:
        today = _now_ny(now).date()
    except Exception:
        today = date.today()
    age = (today - written).days
    return 0 <= age <= SLEEVE_STATE_MAX_AGE_DAYS


def parking_symbol(override=None) -> str:
    """The parking ETF: GAPFADE_PARK_SYMBOL (default BIL; BIL or SPY).

    An unrecognised value falls back to BIL (fail safe: never park in an
    arbitrary equity the main bot cannot classify as sleeve cash).
    """
    if override is not None:
        raw = str(override)
    else:
        raw = os.environ.get(PARK_SYMBOL_ENV) or ""
    sym = str(raw).strip().upper()
    return sym if sym in PARKING_SYMBOLS else BIL_SYMBOL


def is_parking_symbol(symbol, override=None) -> bool:
    """True when ``symbol`` is the configured parking ETF."""
    return str(symbol or "").strip().upper() == parking_symbol(override)


def write_sleeve_state(qty: int, *, path=None, state_dir=None,
                       day=None, now=None, symbol=None) -> bool:
    """Persist the sleeve's BIL holding for the main bot (read-only file).

    Atomic replace (tmp + os.replace); ``qty`` is clamped to >= 0. The
    payload ALWAYS carries ``day`` (trading date, America/New_York) and
    ``updated_at`` (UTC ISO timestamp) so the readers can expire it. Never
    raises: a write failure only means the main bot keeps seeing the old
    (or no) value. Returns True on success.
    """
    target = sleeve_state_path(path=path, state_dir=state_dir)
    try:
        n = max(0, int(qty or 0))
    except (TypeError, ValueError):
        n = 0
    moment = _now_ny(now)
    sym = parking_symbol(symbol)
    payload = {
        # legacy BIL-named fields are kept byte-compatible; the extra
        # parking_symbol + symbol fields let a SPY-aware reader know which
        # instrument the qty refers to (current BIL readers ignore them).
        "bil_symbol": sym,
        "bil_qty": n,
        "parking_symbol": sym,
        "symbol": sym,
        "day": str(day if day is not None else moment.date().isoformat()),
        "updated_at": moment.astimezone(timezone.utc).isoformat(),
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(target.parent),
                                   prefix=target.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return True
    except Exception:
        return False


def read_sleeve_state_qty(path=None, state_dir=None, now=None) -> int:
    """BIL qty the sleeve recorded for the main bot (0 when unknown).

    Missing / unreadable / malformed / non-BIL / stale (no ``day``, or a
    ``day`` older than :data:`SLEEVE_STATE_MAX_AGE_DAYS` calendar days)
    file => 0 (flag OFF means the runner never writes it, so the main bot
    is identical to main).
    """
    target = sleeve_state_path(path=path, state_dir=state_dir)
    try:
        raw = json.loads(Path(target).read_text(encoding="utf-8"))
    except Exception:
        return 0
    if not isinstance(raw, dict) or not sleeve_state_is_fresh(raw, now=now):
        return 0
    sym = str(raw.get("parking_symbol") or raw.get("bil_symbol")
              or BIL_SYMBOL).upper()
    if sym not in PARKING_SYMBOLS:
        return 0
    try:
        n = int(float(raw.get("bil_qty") or 0))
    except (TypeError, ValueError):
        return 0
    return max(0, n)


def reset_buffer_pct_cache() -> None:
    """Forget the cached buffer (tests, and anything changing the env)."""
    global _buffer_pct_cache
    _buffer_pct_cache = None


def park_idle_enabled(override=None) -> bool:
    """True only when GFCASH-BIL is explicitly switched ON (default OFF).

    Accepts "1"/"true"/"yes"/"on" (case-insensitive) as ON. Unset, empty,
    "0", "false", "no", "off" and any unrecognised value mean OFF.
    """
    if override is not None:
        return bool(override)
    raw = str(os.environ.get(PARK_IDLE_ENV, "")).strip().lower()
    return raw in ("1", "true", "yes", "on")


def cash_buffer_pct(override=None) -> float:
    """GAPFADE_BIL_CASH_BUFFER_PCT, default 3.0 (0..100, else default)."""
    global _buffer_pct_cache
    if override is None and _buffer_pct_cache is not None:
        return _buffer_pct_cache
    if override is None:
        env = os.environ.get(CASH_BUFFER_PCT_ENV)
        if env is None or not str(env).strip():
            value = DEFAULT_CASH_BUFFER_PCT
        else:
            try:
                value = float(str(env).strip())
            except (TypeError, ValueError):
                value = DEFAULT_CASH_BUFFER_PCT
    else:
        try:
            value = float(override)
        except (TypeError, ValueError):
            value = DEFAULT_CASH_BUFFER_PCT
    if not math.isfinite(value) or value < 0.0 or value > 100.0:
        value = DEFAULT_CASH_BUFFER_PCT
    if override is None:
        _buffer_pct_cache = value
    return value


def cash_buffer(idle_cash: float, pct: float | None = None) -> float:
    """Dollars that stay in cash: pct% of the sleeve's idle cash."""
    pct = cash_buffer_pct() if pct is None else float(pct)
    return max(0.0, float(idle_cash)) * pct / 100.0


def _whole_floor(dollars: float, price: float) -> int:
    """floor(dollars / price), whole shares, never negative/NaN."""
    try:
        dollars = float(dollars)
        price = float(price)
    except (TypeError, ValueError):
        return 0
    if not (math.isfinite(dollars) and math.isfinite(price)) or price <= 0:
        return 0
    return max(0, int(math.floor(dollars / price + 1e-9)))


def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    try:
        return list(value)
    except TypeError:
        return []


def bil_qty(intents, *, broker_held=None, prefix: str | None = None,
            symbol: str | None = None) -> int:
    """Parking-ETF shares the sleeve actually holds FOR ONE SYMBOL.

    The sleeve's OWN holding is min(broker position of that symbol, sleeve
    ledger qty of that symbol): a funding sale must never sell shares the
    sleeve does not own (the main bot can hold BIL or SPY in the same
    account). Without a broker value the ledger is used alone; without any
    ledger evidence (no submitted ``<prefix>bil-`` intents for that symbol)
    the sleeve owns nothing here, so the symbol is never attributed to a
    sleeve that never traded it. Rejected / never-submitted records are
    ignored (a rejected order never bought a share).

    Symbol-aware (GAPFADE SPY parking): only intents for ``symbol``
    (default the current parking symbol) count, so a BIL ledger can never
    be read as SPY shares or the reverse. A switch BIL -> SPY leaves the
    BIL ledger alone (it stays sleeve-owned BIL and is sold first by the
    funding sale), and the SPY ledger starts clean at 0.
    """
    want = parking_symbol(symbol)
    qty = 0
    for rec in _as_list(intents):
        if not isinstance(rec, dict) or rec.get("kind") != BIL_KIND:
            continue
        if not rec.get("submitted"):
            continue                      # rejected / never sent
        rec_sym = str(rec.get("symbol") or "").strip().upper()
        # A record without a symbol predates symbol-aware ledgers: it is
        # historical BIL, never whatever the current parking symbol is.
        if not rec_sym:
            rec_sym = "BIL"
        if rec_sym != want:
            continue                      # a different parking instrument
        side = str(rec.get("side", "")).lower()
        filled = rec.get("fill_qty")
        qty_raw = filled if filled not in (None, "") else rec.get("qty")
        try:
            n = int(qty_raw or 0)
        except (TypeError, ValueError):
            continue
        if side == "buy":
            qty += n
        elif side == "sell":
            qty -= n
    qty = max(0, qty)
    if broker_held is not None:
        try:
            broker = max(0, int(broker_held))
        except (TypeError, ValueError):
            broker = 0
        return min(broker, qty)
    return qty


def bil_qty_for(intents, sym, *, broker_held=None) -> int:
    """``bil_qty`` for an explicit instrument (used when switching away)."""
    return bil_qty(intents, broker_held=broker_held, symbol=sym)


def prior_parking_symbol(current=None) -> str | None:
    """The parking instrument a switch leaves behind, else None.

    SPY parking ships after BIL: with ``GAPFADE_PARK_SYMBOL=SPY`` the sleeve
    may still hold BIL bought while the default was BIL, so BIL is the prior
    instrument to flatten. With the default (BIL) there is no prior.
    """
    cur = parking_symbol(current)
    return BIL_SYMBOL if cur != BIL_SYMBOL else None


def prior_parking_qty(intents, *, broker_held=None, symbol=None,
                      prior_symbol=None) -> tuple[str | None, int]:
    """Sleeve-owned qty of a PREVIOUS parking instrument (switch BIL -> SPY).

    Returns ``(prior_symbol, qty)`` when the sleeve still holds a
    DIFFERENT parking instrument than the current one (or has unfilled
    orders in it), else ``(None, 0)``. ``qty`` is always capped at the
    broker's position in that symbol by the caller's ``broker_held``.
    """
    cur = parking_symbol(symbol)
    prior = str(prior_symbol or "").strip().upper() or prior_parking_symbol(symbol)
    if prior is None or prior == cur:
        return None, 0
    qty = bil_qty(intents, broker_held=broker_held, symbol=prior)
    if qty <= 0:
        pending = any(
            isinstance(r, dict) and r.get("kind") == BIL_KIND
            and r.get("submitted") and not r.get("fill_price")
            and str(r.get("symbol") or "").strip().upper() == prior
            for r in _as_list(intents))
        if not pending:
            return None, 0
    return prior, qty


def _positions(buy_intents, day: str) -> set[str]:
    """Symbols a gap-fade BUY already owns that day (held + already bought):
    one planned name per symbol, never a second buy for the same name."""
    held = set()
    for rec in _as_list(buy_intents):
        try:
            if str(rec.get("day")) == str(day):
                held.add(str(rec.get("symbol", "")).upper())
        except AttributeError:
            continue
    return held


def sleeve_floor_breach(sleeve_open_notional: float | None,
                        sleeve_equity: float, bil_value: float = 0.0
                        ) -> bool:
    """True when funding gap-fade buys from parked cash would breach the
    sleeve cap (GAPFADE_SLEEVE_CAP_FRACTION, default 30%). FAIL-CLOSED: an
    unreadable exposure is a breach."""
    try:
        if sleeve_open_notional is None:
            return True
        return not (float(sleeve_open_notional) + float(bil_value)
                    <= sleeve_equity + 1e-9)
    except (TypeError, ValueError):
        return True


def plan(*, day: str, sleeve_equity: float, buying_power: float,
         sleeve_cash: float | None, buys, sells, buy_intents=None,
         bil_shares_held: int = 0, bil_price: float | None,
         sleeve_open_notional: float | None = None,
         buffer_pct: float | None = None, symbol: str | None = None,
         prior_symbol: str | None = None, prior_held: int = 0,
         unfilled_sells: int = 0, prior_price: float | None = None) -> dict:
    """Decide the BIL orders for one morning (pure).

    Returns ``{"orders": [PlannedOrder], "events": [event dict],
    "target_shares", "buffer", ...}``. ``orders`` are the BIL MOO orders to
    submit BEFORE/BESIDE the gap-fade buys; ``events`` describe every BIL
    order or skip for the events.log.
    """
    from experiments.gapfade_midcap_paper.runner import PlannedOrder

    pct = cash_buffer_pct() if buffer_pct is None else float(buffer_pct)
    sym = parking_symbol(symbol)
    equity = max(0.0, float(sleeve_equity or 0.0))
    from_cap = sleeve_cash is None
    cash = (float(sleeve_cash) if not from_cap
            else max(0.0, float(buying_power or 0.0)))
    # negative = idle cash OWED (never clamped before the funding test)
    buffer = cash_buffer(max(0.0, cash), pct)
    held = max(0, int(bil_shares_held or 0))
    # Switching the parking instrument (BIL -> SPY): the PREVIOUS ETF is
    # sleeve-owned cash still parked, so it counts with ``held`` for the
    # funding test, and when this pass sells nothing the old shares are
    # flattened (sleeve-owned only) so the re-park can start in the new one.
    prior = str(prior_symbol or "").strip().upper() or None
    if prior == sym:
        prior = None
    prior_held = max(0, int(prior_held or 0)) if prior else 0
    unfilled_sells = max(0, int(unfilled_sells or 0))
    parked = held + prior_held

    def _ev(side, shares, reason, **extra):
        ev_sym = extra.pop("_symbol", None) or sym
        rec = {"event": BIL_EVENT, "symbol": ev_sym, "side": side,
               "shares": int(shares),
               "reason": reason, "day": str(day),
               "price": float(price) if price is not None else None,
               "client_order_id": (bil_client_order_id(
                   side, day, reason, symbol=ev_sym)
                   if int(shares) > 0 else None),
               "parking_symbol": ev_sym}
        rec.update(extra)
        return rec

    quotes_ok = False
    try:
        q = float(bil_price)
        quotes_ok = math.isfinite(q) and q > 0
    except (TypeError, ValueError):
        quotes_ok = False
    price = float(bil_price) if quotes_ok else None

    buys = list(buys or [])
    if buys:
        # --- funding sell --------------------------------------------------
        buy_total = 0.0
        for b in buys:
            q = int(getattr(b, "qty", 0) or 0)
            ref = getattr(b, "price_ref", None)
            try:
                ref = float(ref)
            except (TypeError, ValueError):
                ref = None
            if ref is not None and math.isfinite(ref) and ref > 0:
                buy_total += q * ref
            else:
                # no reference price: cannot size a sale for it, so only the
                # names we can value count (the buys still run as today;
                # buffer + cash absorb the gap, never a skipped buy)
                continue
        headroom = max(0.0, cash - buffer)
        needed = max(0.0, buy_total - headroom)
        # FAIL-CLOSED 30% cap: when sleeve cash comes from the cap (no
        # explicit idle-cash input) an unreadable exposure must not sell.
        # Inside sleeve-own cash the sale only frees cash already held in
        # BIL (gap-fade exposure + BIL market value <= the cap by
        # construction), so there is nothing to breach.
        if needed > 0 and from_cap and sleeve_floor_breach(
                sleeve_open_notional, equity,
                parked * (price or 0.0) if quotes_ok else 0.0):
            return {"orders": [], "buffer": buffer, "target_shares": 0,
                    "cash": cash, "buy_total": buy_total,
                    "cash_needed": needed,
                    "events": [_ev("sell", 0, "funding",
                                   note="sleeve exposure at/over the 30% "
                                        "cap; BIL sale skipped so it can "
                                        "never push the sleeve past it")]}
        if not quotes_ok:
            return {"orders": [], "buffer": buffer, "target_shares": None,
                    "cash": cash, "buy_total": buy_total, "cash_needed":
                    needed,
                    "events": [_ev("sell", 0, "no_bil_quote",
                                   note="funding sell skipped; gap-fade "
                                        "buys use cash + buffer as today")]}
        want = int(math.ceil(needed / price - 1e-9)) if needed > 0 else 0
        qty = max(0, min(want, held))
        if qty < want:
            note = ("bil_held_short: buffer + cash fund the gap-fade buys "
                    "exactly as today")
        else:
            note = None
        if qty > 0:
            return {"orders": [_bil_order("sell", qty, "funding", day, price, sym)],
                    "buffer": buffer, "target_shares": 0, "cash": cash,
                    "buy_total": buy_total, "cash_needed": needed,
                    "events": [_ev("sell", qty, "funding",
                                   cash_needed=needed, note=note)]}
        return {"orders": [], "buffer": buffer, "target_shares": 0,
                "cash": cash, "buy_total": buy_total, "cash_needed": needed,
                "events": [_ev("sell", 0, "funding", note=note or
                               "no BIL sale needed")]}

    # --- switch: flatten the old instrument ------------------------------
    if prior and (prior_held > 0 or unfilled_sells > 0):
        if unfilled_sells > 0:
            # one order per symbol per day: the pending sale keeps its
            # client order id; the rest of the old shares go tomorrow.
            return {"orders": [], "buffer": buffer, "target_shares": held,
                    "cash": cash, "prior_symbol": prior,
                    "prior_held": prior_held,
                    "events": [_ev("sell", 0, "switch_funding",
                                   _symbol=prior,
                                   note="previous parking instrument has "
                                        "an unfilled sale; re-park after "
                                        "it settles")]}
        sold = min(prior_held, parked)
        # the flatten sells the OLD instrument at ITS OWN quote (never the
        # new parking symbol's price); no prior quote = re-park later.
        try:
            pp = float(prior_price)
            prior_ok = math.isfinite(pp) and pp > 0
        except (TypeError, ValueError):
            prior_ok = False
        if not prior_ok:
            return {"orders": [], "buffer": buffer,
                    "target_shares": held, "cash": cash,
                    "prior_symbol": prior, "prior_held": prior_held,
                    "events": [_ev("sell", 0, "switch_funding",
                                   _symbol=prior,
                                   note="no quote for the previous parking "
                                        "instrument; flatten skipped")]}
        return {"orders": [_bil_order("sell", sold, "switch_funding",
                                      day, pp, prior)],
                "buffer": buffer, "target_shares": held, "cash": cash,
                "prior_symbol": prior, "prior_held": prior_held,
                "events": [_ev("sell", sold, "switch_funding",
                               _symbol=prior, switch_to=sym,
                               note="sleeve-owned shares of the previous "
                                    "parking instrument only; re-park in "
                                    f"{sym} after the sale settles")]}

    # --- park / re-park ----------------------------------------------------
    if not quotes_ok:
        return {"orders": [], "buffer": buffer, "target_shares": None,
                "cash": cash, "events": [_ev(
                    "buy", 0, "park_no_quote" if held == 0 else
                    "repark_no_quote",
                    note="no BIL quote at decision time; park skipped")]}
    # ``sleeve_cash`` is the sleeve's IDLE cash, already NET of the BIL
    # market value (runner: cap - exposure - held * price). The target is
    # therefore the TOTAL holding: what is already parked plus what the
    # freed idle cash can still buy. Treating ``cash`` as the whole target
    # never re-parked after exits (209 held, $9,100 idle -> target 91 <
    # held -> no order).
    # A negative idle cash means settled gap-fade exits are still OWED
    # cash: sell BIL to fund them (same path as a funding sale). NOTE
    # (GFCASH-BIL): IN PRODUCTION THIS BRANCH IS UNREACHABLE -- the runner
    # clamps sleeve idle cash at 0 (``max(0.0, cap - exposure - held *
    # price)`` in runner._real_bil_fields), so cash is never negative here;
    # the sleeve simply STOPS BUYING BIL when it is over its cap. Kept for
    # callers that pass a negative idle cash explicitly (unit tests).
    if cash < 0:
        want = int(math.ceil((buffer - cash) / price - 1e-9))
        qty = max(0, min(want, held))
        if qty > 0:
            return {"orders": [_bil_order("sell", qty, "funding", day,
                                          price, sym)],
                    "buffer": buffer, "target_shares": 0, "cash": cash,
                    "buy_total": 0.0, "cash_needed": -cash,
                    "events": [_ev("sell", qty, "funding",
                                   cash_needed=-cash)]}
        return {"orders": [], "buffer": buffer, "target_shares": 0,
                "cash": cash, "buy_total": 0.0, "cash_needed": -cash,
                "events": [_ev("sell", 0, "funding",
                               note="no BIL held to fund the shortfall")]}
    idle = max(0.0, cash - buffer)
    target = held + _whole_floor(idle, price)
    # sleeve capital only bounds the park when cash is NOT the sleeve's own
    # idle cash; inside sleeve cash the order loop below caps at cash.
    if sleeve_cash is None:
        target = min(target, _whole_floor(equity, price))
    excess = max(0, target - held)
    if excess <= 0:
        return {"orders": [], "buffer": buffer, "target_shares": target,
                "cash": cash,
                "events": [_ev("buy", 0, "park" if held == 0 else "repark",
                               note="already at target")]}
    qty = excess
    while qty > 0 and qty * price > cash:
        qty -= 1
    reason = "park" if held == 0 else "repark"
    if qty <= 0:
        return {"orders": [], "buffer": buffer, "target_shares": target,
                "cash": cash,
                "events": [_ev("buy", 0, reason,
                               note="sleeve cash cannot buy one share")]}
    return {"orders": [_bil_order("buy", qty, reason, day, price, sym)],
            "buffer": buffer, "target_shares": target, "cash": cash,
            "events": [_ev("buy", qty, reason, target_shares=target)]}


def _bil_order(side, qty, reason, day, ref_price, symbol=None):
    from experiments.gapfade_midcap_paper.runner import PlannedOrder
    # an explicit symbol is used AS GIVEN (the flatten sells the PREVIOUS
    # instrument); only the default (current parking) goes through
    # parking_symbol().
    want = (str(symbol).strip().upper() if symbol else parking_symbol())
    return PlannedOrder(side=side, symbol=want, qty=int(qty),
                        reason=reason,
                        client_order_id=bil_client_order_id(
                            side, day, reason, symbol=want),
                        price_ref=float(ref_price))


def bil_client_order_id(side, day, reason, qty=None,
                        symbol=None) -> str:
    """Stable BIL order key: side + day + reason, NEVER the quantity.

    A forced rerun with a changed size or price must reuse the same key so
    the executor/broker idempotency returns the existing order instead of
    placing a second one. When ``symbol`` is an instrument OTHER than the
    current parking symbol (the BIL -> SPY flatten), the symbol is part of
    the key: "sell/switch_funding" for the old and the new instrument must
    never share one key.
    """
    d = str(day).replace("-", "")
    key = f"{rules.COID_PREFIX}bil-{str(side).lower()}-{d}-{reason}"
    cur = parking_symbol()
    sym = str(symbol).strip().upper() if symbol else cur
    if sym != cur:
        key = f"{key}-{sym.lower()}"
    return key


def bil_client_order_prefix(day) -> str:
    """Every BIL client_order_id of one day starts with this."""
    return f"{rules.COID_PREFIX}bil-"


def sleeve_capital(equity: float) -> float:
    """GAPFADE's share of the PAPER account (the sleeve's own capital)."""
    try:
        frac = float(rules.sleeve_cap_fraction())
    except Exception:
        frac = float(rules.TOTAL_EXPOSURE_CAP_FRACTION)
    try:
        return max(0.0, float(equity or 0.0) * frac)
    except (TypeError, ValueError):
        return 0.0


def repark_plan(*, day: str, sleeve_equity: float, sleeve_cash: float,
                bil_shares_held: int = 0, bil_price: float | None,
                buffer_pct: float | None = None) -> dict:
    """Re-park freed cash after gap-fade exits settle (no buys that morning).

    Same target as plan(): sleeve cash minus the buffer, whole shares,
    never more than the sleeve's cash. Kept as a thin explicit entry point
    so the re-park path is testable on its own.
    """
    return plan(day=day, sleeve_equity=sleeve_equity,
                buying_power=sleeve_cash, sleeve_cash=sleeve_cash,
                buys=[], sells=[], bil_shares_held=bil_shares_held,
                bil_price=bil_price, buffer_pct=buffer_pct)
