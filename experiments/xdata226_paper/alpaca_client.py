"""XDATA-226 Alpaca PAPER client: trading + market data + asset flags.

PAPER ONLY, ENFORCED. ``PAPER_BASE_URL`` (https://paper-api.alpaca.markets) is
the only trading base URL this module can use. Every construction and every
request re-validates the URL and raises :class:`PaperOnlyError` for anything
else (explicitly including the live endpoint https://api.alpaca.markets) --
there is no code path that can be pointed at a live account.

Orders are DAY market orders ONLY: every submission is ``type=market`` with
``time_in_force=day`` and ``extended_hours=False``. A module-level guard
refuses ``opg``/``cls``/``gtc``/``ioc``/``fok`` and refuses ``extended_hours``
(Alpaca paper does not simulate opening auctions, so no ``opg``).

Credentials come from the environment (``APCA_API_KEY_ID`` /
``APCA_API_SECRET_KEY``) or from an explicit config object; they are never
hardcoded, logged, echoed or committed.

Order tags (``client_order_id``): long leg ``x226-<pair_id>-L``, short leg
``x226-<pair_id>-S``, flatten orders ``x226-<pair_id>-FLAT-L`` and
``x226-<pair_id>-FLAT-S`` (the SUFFIX names the leg being flattened).

Paired execution: :func:`execute_pair` submits both legs, polls them to a
bounded deadline and, when exactly one leg exists at the broker (filled or
partially filled, or created and still open such as ``new``/``pending_new``)
and the other failed/rejected/cancelled/timed out, immediately flattens the
created leg with an opposite-side/day-market order tagged
``x226-<pair_id>-FLAT-...`` so net cash does not drift. A leg whose order was
never created at Alpaca is never selected.

Market data feed: the data feed is explicitly configurable (``feed=`` or env
``X226_DATA_FEED``) with ``sip`` as the intended default. Availability of SIP
depends on the account's Alpaca data plan: a basic/free account gets an error
or delayed data from the SIP feed, which the caller sees as
:class:`AlpacaDataError` -- the feed is never silently downgraded here.
Endpoints follow the repo's v2 data plan (``/v2/stocks/snapshots``,
``/v2/stocks/bars``); the dead beta ``/v1beta1`` snapshots endpoint is not used.
"""

from __future__ import annotations

import json
import os
import time
import calendar
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

# ---------------------------------------------------------------------------
# Frozen constants
# ---------------------------------------------------------------------------
PAPER_BASE_URL = "https://paper-api.alpaca.markets"
DATA_BASE_URL = "https://data.alpaca.markets"

PAPER_ONLY_ENV = "TRADING_BOT_PAPER_ONLY"

ORDER_PREFIX = "x226-"
SPY = "SPY"                      # never traded by this strategy (hard constant)

ORDER_TYPE_MARKET = "market"
TIME_IN_FORCE_DAY = "day"
ALLOWED_TIME_IN_FORCE = frozenset({TIME_IN_FORCE_DAY})
FORBIDDEN_TIME_IN_FORCE = ("opg", "cls", "gtc", "ioc", "fok")

_FEED_ENV = "X226_DATA_FEED"
DEFAULT_FEED = "sip"             # intended production default (needs a SIP plan)

# /v2/stocks/bars: ``limit`` is a TOTAL across symbols and ``start``
# defaults to the beginning of today when omitted -> always send both.
BARS_LOOKBACK_CALENDAR_DAYS = 75      # +70 calendar days > 100 sessions
BARS_PAGE_LIMIT = 10000               # max bars per page (cross-symbol)
BARS_MAX_PAGES = 100                  # hard stop for a token loop

DEFAULT_PAIR_TIMEOUT_S = 30.0
DEFAULT_POLL_INTERVAL_S = 1.0
DEFAULT_POLL_DEADLINE_S = 30.0

# Alpaca order statuses
TERMINAL_ORDER_STATUSES = frozenset({
    "filled", "canceled", "cancelled", "expired", "rejected", "replaced",
    "pending_cancel", "done_for_day",
})
FILLED_ORDER_STATUS = "filled"
OPEN_ORDER_STATUSES = frozenset({"new", "accepted", "pending_new",
                                 "partially_filled", "pending_cancel",
                                 "pending_replace", "calculated", "held"})


class AlpacaError(RuntimeError):
    """Any Alpaca client failure."""


class PaperOnlyError(AlpacaError):
    """Raised for any trading base URL that is not the paper endpoint."""


class CredentialsError(AlpacaError):
    """Raised when paper credentials are missing or unusable."""


class OrderGuardError(AlpacaError):
    """Raised when an order violates the DAY-market-order rules."""


class AlpacaDataError(AlpacaError):
    """Raised when a market-data request fails (e.g. feed not in the plan)."""


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------
def check_paper_base_url(base_url: Optional[str] = None) -> str:
    """Return the paper base URL or raise :class:`PaperOnlyError`.

    ``None`` means "use the paper default". ANY other value -- including the
    live endpoint https://api.alpaca.markets -- is refused outright.
    """
    if base_url is None:
        return PAPER_BASE_URL
    url = str(base_url).strip()
    if url.endswith("/"):
        url = url[:-1]
    if url != PAPER_BASE_URL:
        raise PaperOnlyError(
            f"REFUSING: trading base URL must be exactly {PAPER_BASE_URL} "
            f"(got {base_url!r}); this module can only talk to paper.")
    return url


def check_order_guard(*, order_type: str, time_in_force: str,
                      extended_hours: bool = False) -> None:
    """Refuse anything but a plain DAY market order (no opg/cls/gtc/ioc/fok)."""
    if str(order_type).strip().lower() != ORDER_TYPE_MARKET:
        raise OrderGuardError(
            f"REFUSING: only market orders are allowed (got {order_type!r})")
    tif = str(time_in_force).strip().lower()
    if tif in FORBIDDEN_TIME_IN_FORCE or tif not in ALLOWED_TIME_IN_FORCE:
        raise OrderGuardError(
            f"REFUSING: time_in_force must be 'day' (got {time_in_force!r}); "
            "opg/market-on-open is not simulated by Alpaca paper")
    if extended_hours:
        raise OrderGuardError(
            "REFUSING: extended_hours order; only regular-session DAY market "
            "orders are allowed")


def order_tag(pair_id: str, leg: str, flatten: bool = False) -> str:
    """Build the client_order_id: x226-<pair_id>-<L|S|FLAT-L|FLAT-S>."""
    pid = str(pair_id).strip()
    if not pid or any(ch.isspace() for ch in pid):
        raise OrderGuardError(f"invalid pair_id {pair_id!r}")
    leg_u = str(leg).strip().upper()
    if leg_u not in ("L", "S"):
        raise OrderGuardError(f"invalid leg {leg!r} (expected 'L' or 'S')")
    mid = f"FLAT-{leg_u}" if flatten else leg_u
    return f"{ORDER_PREFIX}{pid}-{mid}"


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Credentials:
    """Paper API key pair. ``repr`` never shows the secret."""

    key_id: str
    secret_key: str = field(repr=False)

    def __post_init__(self):
        if not self.key_id or not self.secret_key:
            raise CredentialsError(
                "Alpaca paper credentials are empty (APCA_API_KEY_ID / "
                "APCA_API_SECRET_KEY)")


def credentials_from_env(env: Optional[Mapping[str, str]] = None) -> Credentials:
    """Read APCA_API_KEY_ID / APCA_API_SECRET_KEY from the environment."""
    src = os.environ if env is None else env
    key = str(src.get("APCA_API_KEY_ID", "") or "").strip()
    secret = str(src.get("APCA_API_SECRET_KEY", "") or "").strip()
    if not key or not secret:
        raise CredentialsError(
            "Alpaca paper credentials missing: set APCA_API_KEY_ID and "
            "APCA_API_SECRET_KEY (no secrets are read from code)")
    return Credentials(key, secret)


# ---------------------------------------------------------------------------
# HTTP transport
# ---------------------------------------------------------------------------
@dataclass
class HttpResult:
    status: int
    text: str

    def json(self) -> Any:
        if not self.text:
            return {}
        try:
            return json.loads(self.text)
        except ValueError as exc:
            raise AlpacaError(f"invalid JSON from Alpaca ({exc})") from exc


class HttpTransport:
    """Thin stdlib transport; every call goes through ``request``."""

    def __init__(self, timeout: float = 20.0):
        self.timeout = timeout

    def request(self, method: str, url: str, headers: Mapping[str, str],
                params: Optional[Mapping[str, Any]] = None,
                body: Optional[Mapping[str, Any]] = None) -> HttpResult:
        if params:
            query = urllib.parse.urlencode(
                {k: v for k, v in params.items() if v is not None})
            if query:
                url = f"{url}?{query}"
        data = None
        hdrs = dict(headers)
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=hdrs,
                                     method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                status = int(getattr(resp, "status", 200) or 200)
                text = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:      # type: ignore[attr-defined]
            status = int(getattr(exc, "code", 500) or 500)
            text = ""
            try:
                text = exc.read().decode("utf-8", "replace")
            except Exception:
                pass
        return HttpResult(status, text)


class FakeTransport:
    """In-memory transport for tests: records calls, returns canned replies.

    ``handler(method, url, params, body) -> (status, payload)`` decides each
    reply; ``calls`` keeps every request for assertions. No network.
    """

    def __init__(self, handler: Callable[..., tuple[int, Any]]):
        self.handler = handler
        self.calls: list[dict] = []

    def request(self, method: str, url: str, headers: Mapping[str, str],
                params: Optional[Mapping[str, Any]] = None,
                body: Optional[Mapping[str, Any]] = None) -> HttpResult:
        self.calls.append({"method": method, "url": url,
                           "params": dict(params or {}),
                           "body": dict(body or {})})
        status, payload = self.handler(method, url, params or {}, body or {})
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return HttpResult(int(status), text)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------
class AlpacaPaperClient:
    """Paper-only Alpaca REST client (trading API + v2 data API)."""

    def __init__(self, credentials: Credentials,
                 base_url: Optional[str] = None,
                 transport: Any = None,
                 data_url: str = DATA_BASE_URL,
                 feed: Optional[str] = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self.base_url = check_paper_base_url(base_url)   # raises unless paper
        self.data_url = str(data_url).rstrip("/")
        if not isinstance(credentials, Credentials):
            raise CredentialsError("credentials must be a Credentials instance")
        self._creds = credentials
        self._transport = transport or HttpTransport()
        self._feed = (feed or os.environ.get(_FEED_ENV) or DEFAULT_FEED).lower()
        self._clock = clock
        self._sleep = sleep
        self._asset_cache: dict[str, dict] = {}

    # -- plumbing ---------------------------------------------------------
    def __repr__(self) -> str:                       # never expose secrets
        return (f"AlpacaPaperClient(base_url={self.base_url!r}, "
                f"feed={self._feed!r})")

    def _headers(self) -> dict[str, str]:
        return {
            "APCA-API-KEY-ID": self._creds.key_id,
            "APCA-API-SECRET-KEY": self._creds.secret_key,
            "Accept": "application/json",
        }

    def _request(self, method: str, path: str,
                 params: Optional[Mapping[str, Any]] = None,
                 body: Optional[Mapping[str, Any]] = None,
                 *, trading: bool = True, base: Optional[str] = None) -> HttpResult:
        root = self.base_url if trading else self.data_url
        if trading:
            check_paper_base_url(self.base_url)       # belt and braces
        url = f"{base or root}{path}"
        return self._transport.request(method, url, self._headers(), params, body)

    def _get_json(self, path: str, params: Optional[Mapping[str, Any]] = None,
                  *, trading: bool = True) -> Any:
        res = self._request("GET", path, params, trading=trading)
        if res.status >= 400:
            raise AlpacaError(f"GET {path} failed ({res.status}): {res.text[:200]}")
        return res.json()

    # -- account / positions / orders -------------------------------------
    def account(self) -> dict:
        return self._get_json("/v2/account")

    def equity(self) -> float:
        return float(self.account().get("equity") or 0.0)

    def positions(self) -> list[dict]:
        out = self._get_json("/v2/positions")
        return out if isinstance(out, list) else []

    def open_orders(self) -> list[dict]:
        out = self._get_json("/v2/orders", {"status": "open", "limit": 500})
        return out if isinstance(out, list) else []

    def order(self, order_id: str) -> dict:
        return self._get_json(f"/v2/orders/{order_id}")

    def order_by_client_id(self, client_order_id: str) -> Optional[dict]:
        res = self._request("GET", "/v2/orders:by_client_order_id",
                            {"client_order_id": client_order_id})
        if res.status == 404:
            return None
        if res.status >= 400:
            raise AlpacaError(
                f"lookup {client_order_id} failed ({res.status}): {res.text[:200]}")
        return res.json()

    # -- order build + submit ---------------------------------------------
    def build_order(self, *, symbol: str, qty: int, side: str,
                    client_order_id: str, order_type: str = ORDER_TYPE_MARKET,
                    time_in_force: str = TIME_IN_FORCE_DAY,
                    extended_hours: bool = False) -> dict:
        """Build an order body through the guards (DAY market only)."""
        check_order_guard(order_type=order_type,
                          time_in_force=time_in_force,
                          extended_hours=extended_hours)
        sym = str(symbol).strip().upper()
        if not sym:
            raise OrderGuardError("empty symbol")
        if sym == SPY:
            raise OrderGuardError("REFUSING: SPY is never traded by x226")
        if not str(client_order_id).startswith(ORDER_PREFIX):
            raise OrderGuardError(
                f"client_order_id must start with {ORDER_PREFIX!r}")
        side_u = str(side).strip().lower()
        if side_u not in ("buy", "sell"):
            raise OrderGuardError(f"invalid side {side!r}")
        qty_i = int(qty)
        if qty_i <= 0:
            raise OrderGuardError(f"qty must be positive (got {qty!r})")
        return {"symbol": sym, "qty": str(qty_i), "side": side_u,
                "type": ORDER_TYPE_MARKET, "time_in_force": TIME_IN_FORCE_DAY,
                "client_order_id": client_order_id, "extended_hours": False}

    def submit_order(self, body: Mapping[str, Any]) -> dict:
        """POST /v2/orders after re-running the guards on the body."""
        check_order_guard(order_type=body.get("type", ""),
                          time_in_force=body.get("time_in_force", ""),
                          extended_hours=bool(body.get("extended_hours", False)))
        if not str(body.get("client_order_id", "")).startswith(ORDER_PREFIX):
            raise OrderGuardError("order without the x226- tag")
        if str(body.get("symbol", "")).upper() == SPY:
            raise OrderGuardError("REFUSING: SPY is never traded by x226")
        payload = dict(body)
        payload["type"] = ORDER_TYPE_MARKET
        payload["time_in_force"] = TIME_IN_FORCE_DAY
        payload["extended_hours"] = False
        res = self._request("POST", "/v2/orders", body=payload)
        if res.status >= 400:
            raise AlpacaError(
                f"order rejected ({res.status}): {res.text[:300]}")
        return res.json()

    # -- asset flags -------------------------------------------------------
    def asset_flags(self, symbol: str) -> dict:
        """{'symbol','shortable','easy_to_borrow','tradable'} from /v2/assets."""
        sym = str(symbol).strip().upper()
        if sym in self._asset_cache:
            return self._asset_cache[sym]
        asset = self._get_json(f"/v2/assets/{sym}")
        flags = {"symbol": sym,
                 "shortable": bool(asset.get("shortable", False)),
                 "easy_to_borrow": bool(asset.get("easy_to_borrow", False)),
                 "tradable": bool(asset.get("tradable", False))}
        self._asset_cache[sym] = flags
        return flags

    # -- market data (v2 data API, feed configurable, sip default) ---------
    def _data_params(self, extra: Optional[Mapping[str, Any]] = None) -> dict:
        params = {"feed": self._feed}
        if extra:
            params.update({k: v for k, v in extra.items() if v is not None})
        return params

    def _data_get(self, path: str, params: Mapping[str, Any]) -> Any:
        res = self._request("GET", path, params, trading=False)
        if res.status in (401, 403):
            raise AlpacaDataError(
                f"data request {path} refused ({res.status}); feed "
                f"{self._feed!r} may not be in this account's data plan")
        if res.status >= 400:
            raise AlpacaDataError(
                f"data request {path} failed ({res.status}): {res.text[:200]}")
        return res.json()

    def snapshots(self, symbols: Sequence[str]) -> dict:
        """GET /v2/stocks/snapshots?feed=<feed> -> {SYMBOL: snapshot}."""
        syms = [str(s).strip().upper() for s in symbols if str(s).strip()]
        if not syms:
            return {}
        page = self._data_get("/v2/stocks/snapshots",
                              self._data_params({"symbols": ",".join(syms)}))
        return page if isinstance(page, dict) else {}

    def last_price(self, symbol: str) -> Optional[float]:
        """Latest trade (or minute close) from the v2 snapshot."""
        snap = (self.snapshots([symbol]) or {}).get(str(symbol).upper(), {})
        trade = snap.get("latestTrade") or {}
        if trade.get("p") is not None:
            return float(trade["p"])
        bar = snap.get("minuteBar") or {}
        if bar.get("c") is not None:
            return float(bar["c"])
        return None

    def previous_close(self, symbol: str) -> Optional[float]:
        """Previous daily close from the v2 snapshot's prevDailyBar."""
        snap = (self.snapshots([symbol]) or {}).get(str(symbol).upper(), {})
        bar = snap.get("prevDailyBar") or {}
        if bar.get("c") is not None:
            return float(bar["c"])
        return None

    # -- daily bars --------------------------------------------------------
    def _bars_window(self, days: int, end: Optional[str]) -> tuple[str, str]:
        """(start, end) for a daily-bars request: ``days`` completed bars.

        ``end`` is STRICTLY before today (Alpaca's ``end`` is inclusive at
        day granularity) so only completed daily bars are returned, and
        ``start`` is well before the requested window (``limit`` is a
        cross-symbol TOTAL cap, so the window, not the limit, bounds the
        history).
        """
        if end is not None:
            raw = str(end).strip()
            try:
                end_day = datetime.strptime(raw[:10], "%Y-%m-%d").date()
            except ValueError:
                raise AlpacaDataError(
                    f"bars end must be YYYY-MM-DD (got {end!r})")
        else:
            end_day = date.today() - timedelta(days=1)
        # generous calendar lookback (145 calendar days >= ~100 trading days)
        start_day = end_day - timedelta(
            days=max(int(days) * 2, BARS_LOOKBACK_CALENDAR_DAYS) + 70)
        return start_day.isoformat(), end_day.isoformat()

    def _bars_pages(self, symbols: Sequence[str], *, start: str,
                    end: str) -> dict[str, list[dict]]:
        """One /v2/stocks/bars query, following ``next_page_token``."""
        wanted = [str(s).strip().upper() for s in symbols if str(s).strip()]
        out: dict[str, list[dict]] = {sym: [] for sym in wanted}
        token: Optional[str] = None
        for _ in range(BARS_MAX_PAGES):
            params = self._data_params({
                "symbols": ",".join(wanted),
                "timeframe": "1Day",
                "start": start,
                "end": end,
                "limit": BARS_PAGE_LIMIT,
                "adjustment": "raw",
                "page_token": token,
            })
            page = self._data_get("/v2/stocks/bars", params) or {}
            bars = page.get("bars") or {}
            if isinstance(bars, dict):
                for sym in wanted:
                    got = bars.get(sym) or []
                    if isinstance(got, list):
                        out[sym].extend(got)
            token = page.get("next_page_token")
            if not token:
                break
        else:
            raise AlpacaDataError(
                f"bars pagination exceeded {BARS_MAX_PAGES} pages")
        return out

    def _trim_days(self, bars: Sequence[Mapping[str, Any]], days: int,
                   end: str) -> list[dict]:
        """Keep completed bars (date <= end), last ``days``, oldest first."""
        keep = [dict(b) for b in (bars or ())
                if str(b.get("t") or "")[:10] and str(b.get("t"))[:10] <= end]
        keep.sort(key=lambda b: str(b.get("t")))
        return keep[-max(int(days), 1):]

    def daily_bars(self, symbol: str, *, days: int = 30,
                   end: Optional[str] = None) -> list[dict]:
        """Last ``days`` completed daily bars (oldest first) via pagination.

        ``start``/``end`` are always sent; ``limit`` is 10000 per page and
        ``next_page_token`` is followed until exhausted; the result is then
        trimmed to the last ``days`` bars.
        """
        sym = str(symbol).strip().upper()
        if not sym:
            return []
        start, end_iso = self._bars_window(days, end)
        got = self._bars_pages([sym], start=start, end=end_iso)
        return self._trim_days(got.get(sym) or [], days, end_iso)

    def daily_bars_multi(self, symbols: Sequence[str], *, days: int = 30,
                         end: Optional[str] = None) -> dict:
        """ADDITIVE batched helper: multi-symbol /v2/stocks/bars.

        Same request semantics as ``daily_bars`` (explicit ``start``/``end``,
        ``limit=10000``, ``next_page_token`` followed), trimmed per symbol to
        the last ``days`` completed bars, oldest first, ``adjustment=raw``.
        Symbols with no bars map to ``[]``.
        """
        syms = [str(s).strip().upper() for s in symbols if str(s).strip()]
        if not syms:
            return {}
        start, end_iso = self._bars_window(days, end)
        got = self._bars_pages(syms, start=start, end=end_iso)
        return {sym: self._trim_days(got.get(sym) or [], days, end_iso)
                for sym in syms}

    def assets_list(self) -> dict:
        """ADDITIVE helper: /v2/assets -> {SYMBOL: asset} (active assets).

        Used by the pre-market prep pass to read shortable /
        easy_to_borrow for the whole universe in one request instead of
        one call per symbol.  Returns {} on any failure so the caller can
        fall back to per-symbol ``asset_flags``.
        """
        try:
            res = self._request("GET", "/v2/assets",
                                {"status": "active", "asset_class": "us_equity"})
            if res.status >= 400:
                return {}
            rows = res.json()
        except Exception:
            return {}
        out: dict = {}
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").strip().upper()
            if sym:
                out[sym] = row
        return out


# ---------------------------------------------------------------------------
# Paired execution
# ---------------------------------------------------------------------------
@dataclass
class PairExecutionResult:
    """Outcome of :func:`execute_pair`.

    ``outcome`` is one of ``both_filled``, ``one_sided_flattened``,
    ``both_failed``. ``flatten`` carries the flatten order (or None) and
    ``error`` any unexpected problem.
    """

    outcome: str
    pair_id: str
    long_order: Optional[dict] = None
    short_order: Optional[dict] = None
    flatten: Optional[dict] = None
    flattened_leg: Optional[str] = None
    reason: Optional[str] = None
    error: Optional[str] = None


def _filled_qty(order: Optional[dict]) -> float:
    try:
        return float((order or {}).get("filled_qty") or 0)
    except (TypeError, ValueError):
        return 0.0


def _is_filled(order: Optional[dict]) -> bool:
    return str((order or {}).get("status", "")).lower() == FILLED_ORDER_STATUS


def _is_dead(order: Optional[dict]) -> bool:
    """Terminal and not filled (rejected / canceled / expired)."""
    st = str((order or {}).get("status", "")).lower()
    return st in TERMINAL_ORDER_STATUSES and st != FILLED_ORDER_STATUS


def execute_pair(client: AlpacaPaperClient, pair_id: str,
                 long_sym: str, long_shares: int,
                 short_sym: str, short_shares: int,
                 *, timeout_s: float = DEFAULT_PAIR_TIMEOUT_S,
                 poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
                 sleep: Optional[Callable[[float], None]] = None) -> PairExecutionResult:
    """Submit both legs, wait for both, flatten a lone filled leg.

    Long leg is tagged ``x226-<pair_id>-L`` (buy), short leg
    ``x226-<pair_id>-S`` (sell). Both are DAY market orders. Polling is
    bounded by ``timeout_s``. If one leg is filled (fully or partially) and
    the other failed, was rejected, cancelled or missed the deadline, an
    opposite-side DAY market flatten order tagged
    ``x226-<pair_id>-FLAT-<leg>`` is submitted for the filled leg so net cash
    does not drift.
    """
    sleep_fn = sleep or client._sleep
    requested = {"L": int(long_shares), "S": int(short_shares)}
    specs = {
        "L": {"symbol": long_sym, "qty": int(long_shares), "side": "buy",
              "client_order_id": order_tag(pair_id, "L")},
        "S": {"symbol": short_sym, "qty": int(short_shares), "side": "sell",
              "client_order_id": order_tag(pair_id, "S")},
    }
    orders: dict[str, Optional[dict]] = {"L": None, "S": None}
    try:
        for leg in ("L", "S"):
            body = client.build_order(**specs[leg])
            orders[leg] = client.submit_order(body)
    except Exception as exc:                     # first leg may already live
        if orders["L"] is not None or orders["S"] is not None:
            return _flatten_lone_leg(client, pair_id, specs, orders,
                                     requested, "submit_error", str(exc),
                                     sleep_fn)
        return PairExecutionResult("both_failed", pair_id, None, None,
                                   error=str(exc))

    deadline = client._clock() + float(timeout_s)
    while True:
        for leg in ("L", "S"):
            current = orders.get(leg)
            if current is None:
                continue
            if not _is_filled(current) and not _is_dead(current):
                try:
                    orders[leg] = client.order(str(current.get("id")))
                except AlpacaError:
                    pass
        long_o, short_o = orders["L"], orders["S"]
        if _is_filled(long_o) and _is_filled(short_o):
            return PairExecutionResult("both_filled", pair_id, long_o, short_o)
        if (_is_filled(long_o) and _is_dead(short_o)) or \
            (_is_filled(short_o) and _is_dead(long_o)):
            return _flatten_lone_leg(client, pair_id, specs, orders,
                                     requested, "other_leg_dead", None, sleep_fn)
        if _is_dead(long_o) and _is_dead(short_o):
            return PairExecutionResult("both_failed", pair_id, long_o, short_o,
                                       reason="both_legs_dead")
        if client._clock() >= deadline:
            return _handle_timeout(client, pair_id, specs, orders, requested,
                                   sleep_fn)
        sleep_fn(float(poll_interval_s))


def _handle_timeout(client, pair_id, specs, orders, requested, sleep_fn):
    long_o, short_o = orders["L"], orders["S"]
    long_fill, short_fill = _filled_qty(long_o), _filled_qty(short_o)
    if long_fill > 0 and short_fill > 0 and _is_filled(long_o) and _is_filled(short_o):
        return PairExecutionResult("both_filled", pair_id, long_o, short_o)
    if long_fill > 0 and short_fill == 0:
        return _flatten_lone_leg(client, pair_id, specs, orders, requested,
                                 "timeout", "short leg did not fill", sleep_fn)
    if short_fill > 0 and long_fill == 0:
        return _flatten_lone_leg(client, pair_id, specs, orders, requested,
                                 "timeout", "long leg did not fill", sleep_fn)
    if long_fill > 0 and short_fill > 0:
        # partially filled on both legs; flatten the larger remainder
        leg = "L" if long_fill >= short_fill else "S"
        return _flatten_lone_leg(client, pair_id, specs, orders, requested,
                                 "timeout", "both legs partially filled",
                                 sleep_fn, force_leg=leg)
    # cancel anything still live, then report both_failed
    for leg in ("L", "S"):
        o = orders.get(leg)
        if o is not None and not _is_dead(o):
            try:
                client._request("DELETE", f"/v2/orders/{o.get('id')}")
            except AlpacaError:
                pass
    return PairExecutionResult("both_failed", pair_id, long_o, short_o,
                               reason="timeout_no_fill")


# Statuses that mean the order exists at Alpaca but is dead and unfilled:
# nothing to flatten for that leg. Anything else (new, pending_new, accepted,
# partially_filled, filled, ...) is a created-and-open order. This is a
# deny-list on purpose: a narrow whitelist drops statuses Alpaca returns right
# after submit ("new" / "pending_new") and flattens the wrong stock.
TERMINAL_UNFILLED_STATUSES = frozenset({"rejected", "canceled", "cancelled",
                                        "expired", "suspended"})


def _leg_has_order(orders: dict, leg: str) -> bool:
    """True when the leg has a created order that is still open or filled.

    An order that exists at Alpaca counts unless its status is
    terminal-unfilled (rejected / canceled / expired / suspended); a leg whose
    order was never created (``None``) never counts.
    """
    o = orders.get(leg)
    if not o:
        return False
    if _filled_qty(o) > 0:
        return True
    return str(o.get("status", "")).lower() not in TERMINAL_UNFILLED_STATUSES


def _flatten_lone_leg(client, pair_id, specs, orders, requested, why, detail,
                      sleep_fn, force_leg: Optional[str] = None):
    """Flatten the leg of a pair that actually has a live/filled order.

    The leg is chosen by which side really exists at the broker -- filled, or
    created and not terminal-unfilled (new / pending_new / accepted / ...) --
    never by filled_qty alone. A long leg that was just created with
    filled_qty 0 and status "new" right after submit must win over a short leg
    that was never created (submit_error path), otherwise the flatten order
    would be sent for the wrong symbol/side and leave a one-sided leg open.
    """
    leg = force_leg
    if leg is None:
        long_qty, short_qty = _filled_qty(orders["L"]), _filled_qty(orders["S"])
        if long_qty > short_qty:
            leg = "L"
        elif short_qty > long_qty:
            leg = "S"
        elif _leg_has_order(orders, "L") and not _leg_has_order(orders, "S"):
            leg = "L"
        elif _leg_has_order(orders, "S") and not _leg_has_order(orders, "L"):
            leg = "S"
        else:
            leg = "L" if _leg_has_order(orders, "L") else "S"
    filled = _filled_qty(orders[leg]) or requested[leg]
    other = "S" if leg == "L" else "L"
    spec = specs[leg]
    flat_side = "sell" if spec["side"] == "buy" else "buy"
    flat_body = {
        "symbol": spec["symbol"], "qty": str(int(filled)), "side": flat_side,
        "type": ORDER_TYPE_MARKET, "time_in_force": TIME_IN_FORCE_DAY,
        "client_order_id": order_tag(pair_id, leg, flatten=True),
        "extended_hours": False,
    }
    flatten_order = None
    error = None
    try:
        flatten_order = client.submit_order(flat_body)
    except Exception as exc:
        error = f"flatten submit failed: {exc}"
    return PairExecutionResult(
        "one_sided_flattened", pair_id,
        long_order=orders["L"], short_order=orders["S"],
        flatten=flatten_order, flattened_leg=leg,
        reason=f"{leg} filled, {other} not filled ({why})" + (
            f": {detail}" if detail else ""),
        error=error)


# ---------------------------------------------------------------------------
# Collision guard
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Skip:
    """A candidate that the collision guard refused, with the reason."""

    symbol: str
    reason: str


def collision_guard(candidates: Iterable[str],
                    *,
                    live_positions: Sequence[Mapping[str, Any]] = (),
                    open_orders: Sequence[Mapping[str, Any]] = (),
                    open_pair_symbols: Iterable[str] = (),
                    directions: Optional[Mapping[str, str]] = None) -> tuple[list[str], list[Skip]]:
    """Filter candidates that cannot be traded without a position collision.

    ``live_positions``  Alpaca position dicts (symbol) or bare symbols.
    ``open_orders``     Alpaca open-order dicts (symbol + side), or bare syms.
    ``open_pair_symbols`` symbols held by currently open x226 pairs.
    ``directions``      optional {symbol: 'buy'|'sell'} desired direction; an
                        open order in the OPPOSITE direction skips the symbol.

    Rules (Alpaca cannot hold the same symbol long and short at once):
      * SPY is NEVER traded (hard constant, always skipped);
      * a symbol already held (either direction) is skipped;
      * a symbol with an open order in the opposite direction is skipped;
      * a symbol already in an open x226 pair is skipped.

    Returns ``(surviving_symbols, skips)`` with one :class:`Skip` per refused
    candidate (deduplicated, order preserved).
    """
    held: set[str] = set()
    for pos in live_positions or ():
        if isinstance(pos, Mapping):
            sym = pos.get("symbol")
            if sym:
                held.add(str(sym).upper())
        elif pos:
            held.add(str(pos).upper())

    open_by_symbol: dict[str, set[str]] = {}
    for order in open_orders or ():
        if isinstance(order, Mapping):
            sym = str(order.get("symbol") or "").upper()
            side = str(order.get("side") or "").lower()
        else:
            sym, side = str(order or "").upper(), ""
        if sym:
            open_by_symbol.setdefault(sym, set()).add(side)

    paired = {str(s).upper() for s in (open_pair_symbols or ()) if str(s).strip()}
    dirs = {str(k).upper(): str(v).lower()
            for k, v in (directions or {}).items()}

    surviving: list[str] = []
    skips: list[Skip] = []
    seen: set[str] = set()
    for raw in candidates or ():
        sym = str(raw).strip().upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        if sym == SPY:
            skips.append(Skip(sym, "spy_never_traded"))
        elif sym in paired:
            skips.append(Skip(sym, "already_in_open_pair"))
        elif sym in held:
            skips.append(Skip(sym, "already_held"))
        elif _opposite_open_order(sym, open_by_symbol, dirs):
            skips.append(Skip(sym, "open_order_opposite_direction"))
        else:
            surviving.append(sym)
    return surviving, skips


def _opposite_open_order(sym: str, open_by_symbol: Mapping[str, set[str]],
                         dirs: Mapping[str, str]) -> bool:
    sides = open_by_symbol.get(sym)
    if not sides:
        return False
    want = dirs.get(sym)
    if not want:
        # unknown direction: any open order on the symbol is a collision
        return True
    opposite = "sell" if want == "buy" else "buy"
    return opposite in sides or "" in sides
