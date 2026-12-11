"""Drives Vest (next.vestmarkets.com) in the bot's own Edge window.

The browser (Edge on Windows, Chrome or Edge on macOS) is started by open_edge.ps1 / open_browser.sh
with its own profile and remote debugging on 127.0.0.1:9222;
this module attaches with Playwright's connect_over_cdp and never closes the browser.

Reading: positions, balances and prices come from the JSON the Vest page itself fetches
(we listen to its responses; we never call Vest's API ourselves). The order form is read
for the ticket's Fail Price.

Trading: only through the web page, only market orders with TP/SL, one account at a time.
Nothing that trades is clicked unless the venue was created with live=True AND the
config has live_trading = true. Otherwise every trading call stops right before the click
(DryRunStop) and leaves the form empty again.
"""
from __future__ import annotations

import asyncio
import os
import json
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from .models import Account, Kind, Position, Side
from .venue import AccountUnavailable, Fill, LegFailure, Snapshot, Ticket, WrongAccount

# Select-all in a text box: Ctrl+A on Windows/Linux, Cmd+A on macOS (plain Control+A does not select
# on a Mac, so typed digits would be appended to the old value). Needs Playwright >= 1.45.
SELECT_ALL = "ControlOrMeta+a"
BASE = "https://next.vestmarkets.com"
SYMBOL = "NDX-USD-PERP"            # Nasdaq 100 in the API (unchanged by the 2026-12-05 rename)
# The trade page's route. Vest renamed its markets on 2026-12-05 (~02:20 UTC): NQ-PERP became
# NAS100-PERP. Config `trade_routes` (first = the one to open); the old name stays accepted.
TRADE_ROUTES = ("NAS100-PERP", "NQ-PERP")
TRADE_URL = f"{BASE}/trade/{TRADE_ROUTES[0]}"
MARKET_TOLERANCE = 0.01            # page Mid Price vs the API's NDX-USD-PERP mark: same market if within 1%
# Fallback when /v3/ticker/latest is not seen (since the 2026-12-05 Vest release the page fetches it
# once at load in a way the bot does not see): the 24h average price (quoteVolume / volume) from
# /v3/ticker/24hr, which the page polls. Looser, as it trails the price; other markets are far off.
MARKET_TOLERANCE_24H = 0.05


def trade_urls(routes=TRADE_ROUTES) -> tuple[str, ...]:
    return tuple(f"{BASE}/trade/{r}" for r in (routes or TRADE_ROUTES))


def on_trade_page(url: str, routes=TRADE_ROUTES) -> bool:
    """The tab is on the Nasdaq 100 trade page under any accepted route name."""
    path = (url or "").split("?")[0].split("#")[0].rstrip("/")
    return path in trade_urls(routes)


def symbol_mark(ticker_js: Any, symbol: str = SYMBOL) -> float | None:
    """The API's mark (or index) price for `symbol` from /v3/ticker/latest, None if absent."""
    rows = ticker_js if isinstance(ticker_js, list) else (ticker_js or {}).get("tickers", [])
    for r in rows or []:
        if r.get("symbol") == symbol:
            return _f(r.get("markPrice")) or _f(r.get("indexPrice"))
    return None


PAGE_SYMBOLS_JS = """() => performance.getEntriesByType('resource').map(e => e.name)
    .filter(n => n.includes('vestmarkets.com'))"""


def symbols_in_urls(urls: list[str]) -> list[str]:
    """Market symbols the page's own market-data requests named, in order: klines?symbol=...,
    executions?...&symbol=..., /user-state/charts/<symbol>."""
    out = []
    for u in urls or []:
        m = re.search(r"[?&]symbol=([A-Za-z0-9_-]+)", u) or re.search(r"/charts/([A-Za-z0-9_-]+)", u.split("?")[0])
        if m:
            out.append(m.group(1))
    return out


def symbol_avg_24h(ticker_js: Any, symbol: str = SYMBOL) -> float | None:
    """24h average price for `symbol` from /v3/ticker/24hr (quoteVolume / volume), None if absent."""
    rows = ticker_js if isinstance(ticker_js, list) else (ticker_js or {}).get("tickers", [])
    for r in rows or []:
        if r.get("symbol") == symbol:
            vol, quote = _f(r.get("volume")), _f(r.get("quoteVolume"))
            return quote / vol if vol and quote else None
    return None

# Selectors mapped from the live pages on 2026-12-02.
SEL = {
    "acct_trigger": '[data-testid="account-selector-trigger"]',
    # funded and evaluation entries (account-item-funded / account-item-eval); never the Primary Account
    "acct_item": '[data-testid^="account-item-"]:not([data-testid="account-item-default"])',
    "tab_market": '[data-testid="ordertype-tab-market"]',
    "size": 'input[data-testid="size-input"]',
    "size_unit": '[data-testid="size-unit-select"]',    # NQ: USD / NQ / Minis / Micros
    "tpsl": '[data-testid="tpsl-toggle"]',
    "tif": '[data-testid="tif-select"]',
    "submit_long": 'button[type=submit][data-testid="submit-long"]',
    "submit_short": 'button[type=submit][data-testid="submit-short"]',
    "tab_positions": '[data-testid="account-tab-active-positions"]',
    "tpsl_unit_price": '[data-testid="tpsl-unit-price"]',
    "tpsl_unit_usd": '[data-testid="tpsl-unit-usd"]',       # "In $": TP/SL entered as Profit $ / Loss $
    "tp_price": 'input[data-testid="tpsl-input-tp"]',
    "sl_price": 'input[data-testid="tpsl-input-sl"]',
    "tpsl_limit": '[data-testid="tpsl-limit-switch"]',     # must stay off: TP/SL execute at market
    "row_close": '[data-testid="position-close-{pid}"]',   # opens a confirm dialog
    "row_tpsl_edit": '[data-testid="tpsl-edit-open-{pid}"]',   # the row's TP/SL edit dialog trigger
    # "Edit NAS100-PERP TP/SL" dialog, mapped 2026-12-08 on Account 155 (nothing saved)
    "edit_sl": 'input[data-testid="tpsl-edit-sl-input-0"]',
    "edit_sl_unit": '[data-testid="tpsl-edit-sl-unit-0"]',     # shows "Price" in price mode
    "edit_sl_qty": 'input[data-testid="tpsl-edit-sl-qty-0"]',  # closing size, % (100)
    "edit_tp": 'input[data-testid="tpsl-edit-tp-input-0"]',
    "edit_submit": '[data-testid="tpsl-edit-submit"]',         # "Apply Changes"
    "dialog": '[role="dialog"]',
    # Portfolio page (mapped 2026-12-02 on Account 76, $0 payout)
    "claim_open": 'button[data-testid="withdraw-open"]',       # card's "Claim Profit": opens the dialog
    "claim_pct": 'input[data-testid="claim-profit-amount-slider-percentage"]',   # disabled at $0
    "claim_amount": '[role="dialog"] input[name="amount"]',
    "claim_available": '[data-testid="claim-profit-available"]',               # "$0"
    "claim_submit": 'button[type=submit][data-testid="claim-profit-submit"]',  # moves money; disabled at $0
    "dialog_close": '[role="dialog"] button[data-slot="dialog-close"]',
}
PORTFOLIO_URL = f"{BASE}/portfolio"
# The only two "withdraw"/claim controls the guard lets through NEVER_CLICK; the submit is still a
# trading control, so it stops with DryRunStop unless live.
CLAIM_ALLOWED = (SEL["claim_open"], SEL["claim_submit"])
FORM_XPATH = "xpath=ancestor::*[.//*[@data-testid='submit-long']][1]"   # the order form has no <form>
NQ_FEE_FRAC = 0.000025                                       # "Fee 0.0025%" on NQ
NQ_TICK = 0.25                                               # "Price must be a multiple of 0.25"
SIZE_TOL = 0.0025          # Order Value must be within 0.25% of the planned notional
TYPE_DELAY_MS = 15         # per keystroke in the order form
LABEL_REFRESH_S = 60.0     # re-read the switcher for an unknown account at most this often


def parse_order_value(form_text: str) -> float | None:
    """The form's "Order Value $37,899.32" -> 37899.32 (None while it shows nothing)."""
    m = re.search(r"Order Value\s*\$?([\d,]+(?:\.\d+)?)", form_text)
    return float(m.group(1).replace(",", "")) if m else None


def corrected_amount(typed: float, target: float, order_value: float) -> float:
    """Vest turns the typed USD amount into a quantity using its own (margin) price, so the
    Order Value can differ from what was typed (2026-12-02: $37,500 typed -> $37,899 order).
    Scale the typed amount so the Order Value lands on the target."""
    if order_value <= 0:
        raise ValueError("order value must be positive")
    return round(typed * target / order_value, 2)


def slippage(side: Side, price: float, ref: float) -> float:
    """Fill vs reference as a fraction; positive = worse for us."""
    return side.sign * (price / ref - 1)


def round_brackets(tp: float, sl: float, tick: float = NQ_TICK) -> tuple[float, float]:
    """Snap TP/SL to the tick, both toward entry (a long has tp > sl): the SL then stays
    inside Vest's Fail Price and the TP is never further than planned."""
    import math
    if tp > sl:     # long
        return math.floor(tp / tick + 1e-9) * tick, math.ceil(sl / tick - 1e-9) * tick
    return math.ceil(tp / tick - 1e-9) * tick, math.floor(sl / tick + 1e-9) * tick


def usd_brackets(notional: float, ref: float, tp: float, sl: float) -> tuple[float, float]:
    """Engine prices -> the form's "In $" amounts (Profit $, Loss $) against the reference price.
    TP to the nearest cent; SL rounded DOWN to the cent so the stop stays inside the Fail Price."""
    import math
    tp_usd = round(notional * abs(tp / ref - 1) + 1e-9, 2)
    sl_usd = math.floor(notional * abs(sl / ref - 1) * 100 + 1e-6) / 100
    return tp_usd, sl_usd


def parse_usd_fill_prices(form_text: str) -> dict[str, tuple[float | None, float | None]]:
    """The "Long/Short Fill Price: $27,540.00 (+24.60%)" lines Vest shows under the TP and SL boxes
    in "In $" mode -> {"tp": (long, short), "sl": (long, short)}."""
    t = " ".join(form_text.split())
    out = {}
    for key, start, end in (("tp", "Take Profit", "Stop Loss"), ("sl", "Stop Loss", "Execute as limit")):
        m = re.search(re.escape(start) + r"(.*?)" + re.escape(end), t, re.I)
        sec = m.group(1) if m else ""
        get = lambda side: (lambda mm: float(mm.group(1).replace(",", "")) if mm else None)(
            re.search(side + r"\s*Fill Price:?\s*\$?([\d,]+(?:\.\d+)?)", sec, re.I))
        out[key] = (get("Long"), get("Short"))
    return out

# Controls that change money or the session. The guard refuses to click them in a dry run,
# and refuses some (log out, leverage, risk controls) always.
# "Close All" (positions tab, 2026-12-10): the tab lists every account's positions, so it would
# close all of them, other pairs and evaluations included. Never.
PANEL_COLLAPSED = ("Vest's Positions panel (under the chart) is collapsed, so Vest draws no position rows and "
                   "the bot can't set safety stops. Drag the divider between the chart and the Positions panel "
                   "up until a few rows show")
NEVER_CLICK = re.compile(r"log ?out|leverage|personal-risk|edit-account-name|withdraw|add funded|close.?all", re.I)
TRADING = re.compile(r"submit-long|submit-short|close|claim|cancel", re.I)


class DryRunStop(Exception):
    """Raised where a live run would have clicked a trading control."""


# Market orders go out as POST /v3/positions/open (seen on the first live pair with request logging,
# 2026-12-03 02:30 UTC): request {leverage, orderType, quantity, side, stopLosses, symbol,
# takeProfits, timeInForce}; 200 response {accountId, commandId, orderId, positionId, stopLossIds,
# takeProfitIds}, about 0.7 s after the click.
ORDER_PATH = "/v3/positions/open"
STATUS_ACTIVE, STATUS_PASSED = 2, 3     # /v3/capital/accounts/active "status"

# Vest's modal after an evaluation passes (captured 2026-12-03 on Account 83): role=dialog,
# data-slot=dialog-content, title "Evaluation Passed", buttons "Go to Funded Account" and
# "Go to Another Account" (data-slot=button, no testids), no close X. It covers the order form until
# a button is clicked. Adam: click "Go to Funded Account" (that promotes the account to funded).
PASSED_TITLE = "Evaluation Passed"
GRADUATE_BUTTON = "Go to Funded Account"


def order_post(t: float, status: int, req_body, resp_body) -> dict:
    """One order POST -> {t, status, account, side, symbol, order_id} (fields None if absent)."""
    def js(x):
        if isinstance(x, (str, bytes)):
            try:
                return json.loads(x)
            except Exception:
                return {}
        return x if isinstance(x, dict) else {}
    req, res = js(req_body), js(resp_body)
    return {"t": t, "status": status,
            "account": str(res["accountId"]) if res.get("accountId") else None,
            "side": str(req.get("side", "")).lower() or None,
            "symbol": req.get("symbol"),
            "order_id": res.get("orderId") or res.get("positionId")}


PREFS_PATH = "/v3/user-state/preferences"   # the page PATCHes {lastUsedAccountId} when the account changes
USER_STATE_PATH = "/v3/user-state"


def find_key(obj: Any, key: str, depth: int = 0) -> Any:
    """First value of `key` anywhere in a JSON body (dicts/lists, a few levels deep)."""
    if depth > 6:
        return None
    if isinstance(obj, dict):
        if obj.get(key):
            return obj[key]
        items = obj.values()
    elif isinstance(obj, list):
        items = obj
    else:
        return None
    for v in items:
        got = find_key(v, key, depth + 1)
        if got:
            return got
    return None


def last_used_account(req_body, resp_body) -> str | None:
    """Vest's own record of the selected account: lastUsedAccountId in a user-state body."""
    for b in (resp_body, req_body):
        if isinstance(b, (str, bytes)):
            try:
                b = json.loads(b)
            except Exception:
                continue
        got = find_key(b, "lastUsedAccountId")
        if got:
            return str(got)
    return None


def stray_post(posts: list[dict], since: float, account_id: str) -> dict | None:
    """An accepted order POST after `since` that Vest booked on a DIFFERENT account than ours."""
    for p in posts:
        if p["t"] >= since and 200 <= p["status"] < 300 and p["account"] and p["account"] != account_id:
            return p
    return None


def match_ack(posts: list[dict], since: float, account_id: str, side: Side) -> dict | None:
    """Vest's answer to OUR click: an order POST after `since` that is either a rejection (HTTP >= 400:
    Vest's error body has no account, and only one order is in flight) or a success for exactly
    this account, side and market. Anything else is not an acknowledgement."""
    for p in posts:
        if p["t"] < since:
            continue
        if p["status"] >= 400:
            return p
        if (200 <= p["status"] < 300 and p["account"] == account_id and p["side"] == side.value
                and p["symbol"] in (None, SYMBOL) and p["order_id"]):
            return p
    return None


class NotMapped(Exception):
    """A control the adapter needs was not found on the page."""


class SelectionUnconfirmed(NotMapped, AccountUnavailable):
    """Vest's own record of the selected account doesn't (yet) show the account the bot switched to."""

    def __init__(self, account_id: str, msg: str):
        AccountUnavailable.__init__(self, account_id, msg)


class UnknownAccount(NotMapped, AccountUnavailable):
    """An account id from Vest's data that has no entry in the account switcher."""

    def __init__(self, account_id: str, msg: str):
        AccountUnavailable.__init__(self, account_id, msg)


# ---------------------------------------------------------------------------
# Parsing the page's own JSON (pure functions, unit tested)
# ---------------------------------------------------------------------------

def _f(x: Any, default: float | None = None) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def parse_positions(js: dict) -> dict[str, Position]:
    """GET /v3/positions/opened -> {account_id: Position} for the NQ market."""
    out: dict[str, Position] = {}
    for p in (js or {}).get("positions") or []:
        if p.get("symbol") != SYMBOL:
            continue
        side = Side.LONG if str(p.get("side", "")).lower() == "long" else Side.SHORT
        qty, entry = _f(p.get("quantity"), 0.0), _f(p.get("openPrice"), 0.0)
        tps = [_f(t.get("triggerPrice")) for t in p.get("takeProfits") or []]
        sls = [_f(s.get("triggerPrice")) for s in p.get("stopLosses") or []]
        out[str(p["accountId"])] = Position(side=side, notional=abs(qty) * entry, entry=entry,
                                            tp=next((t for t in tps if t), None),
                                            sl=next((s for s in sls if s), None))
    return out


def position_ids(js: dict) -> dict[str, str]:
    """{account_id: positionId} for NQ positions (the row's close button carries it)."""
    return {str(p["accountId"]): str(p.get("positionId") or p.get("id") or "")
            for p in (js or {}).get("positions") or [] if p.get("symbol") == SYMBOL}


def other_symbols(js: dict) -> set[str]:
    """Accounts holding a position in any market other than NQ: the bot leaves those alone."""
    return {str(p["accountId"]) for p in (js or {}).get("positions") or [] if p.get("symbol") != SYMBOL}


def parse_accounts(capital: list | dict, positions: dict[str, Position],
                   equity: dict[str, float]) -> list[Account]:
    """GET /v3/capital/accounts/active (+ positions, + realised balances) -> Accounts.

    floor  = max_drawdown_limit (e.g. 4700 on a 5K account)
    target = target_equity while the account is in an evaluation stage
    """
    rows = capital.get("accounts", capital) if isinstance(capital, dict) else capital
    out = []
    for r in rows or []:
        aid = str(r.get("account_id") or r.get("accountId") or r.get("id"))
        size = _f(r.get("initial_capital"), 0.0)
        floor = _f(r.get("max_drawdown_limit"))
        if floor is None:
            floor = size * (1 - (_f(r.get("max_drawdown_pct"), 0.06)))
        raw_stage = r.get("stage") if r.get("stage") not in (None, "") else r.get("step")
        # live data: stage is the ordinal into stages[], whose "kind" is "eval" or "funded"
        kinds = {s.get("ordinal"): str(s.get("kind", "")).lower() for s in r.get("stages") or []}
        stage = kinds.get(raw_stage) or str(raw_stage or "").lower()
        is_eval = "eval" in stage or (r.get("target_equity") not in (None, "", "0") and "fund" not in stage)
        status = r.get("status", "active")
        # numeric status (seen live): 2 = active; 3 = evaluation passed and closed, still listed with
        # finalized_at until "Go to Funded Account" promotes it (2026-12-03). Failed accounts vanish.
        passed = False
        if isinstance(status, (int, float)):
            active, passed = status == STATUS_ACTIVE, status == STATUS_PASSED
        else:
            active = str(status).lower() in ("active", "")
            passed = str(status).lower() in ("passed", "completed")
        target = _f(r.get("target_equity")) if is_eval else None
        if is_eval and not target:
            # fall back to the eval stage's profit_target on top of the starting capital
            st = next((s for s in r.get("stages") or [] if s.get("ordinal") == raw_stage), {})
            pt = _f(st.get("profit_target"))
            target = size + pt if pt else None
        root = r.get("root_account_id")
        out.append(Account(id=aid, kind=Kind.EVAL if is_eval else Kind.FUNDED, size=size,
                           balance=equity.get(aid, size), floor=floor, target=target,
                           position=positions.get(aid),
                           active=active, passed=passed,
                           root_id=str(root) if root and str(root) != aid else None))
    return out


_MONEY = re.compile(r"-?\$?-?[\d,]+(?:\.\d+)?")


def money(text: str) -> float:
    m = _MONEY.search(text.replace("âˆ’", "-"))
    if not m:
        raise ValueError(f"no amount in {text!r}")
    return float(m.group(0).replace("$", "").replace(",", ""))


def parse_fail_prices(form_text: str) -> tuple[float | None, float | None]:
    """'Fail Price  Long $26,850.25  Short $27,950.00' -> (26850.25, 27950.0); N/A -> None."""
    m = re.search(r"Fail Price\s*Long\s*(\S+(?:\s*N/A)?)\s*/?\s*Short\s*(\S+)", " ".join(form_text.split()), re.I)
    if not m:
        return None, None
    conv = lambda s: None if "n/a" in s.lower() else money(s)
    return conv(m.group(1)), conv(m.group(2))


# ---------------------------------------------------------------------------
# The venue
# ---------------------------------------------------------------------------

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def redact_path(url: str) -> str:
    """'https://api-gateway.hz.vestmarkets.com/v3/x/<uuid>?q=1' -> 'api-gateway.hz.vestmarkets.com/v3/x/<id>'."""
    u = url.split("?")[0].split("#")[0]
    u = re.sub(r"^\w+://", "", u)
    return re.sub(r"/\d{6,}(?=/|$)", "/<n>", _UUID.sub("<id>", u))


def _keys(body) -> list[str] | None:
    """Top-level key names of a JSON body (and of its "params"/"data" object), never the values."""
    if not body:
        return None
    try:
        js = json.loads(body) if isinstance(body, (str, bytes)) else body
    except Exception:
        return ["<non-json>"]
    if isinstance(js, list):
        js = js[0] if js and isinstance(js[0], dict) else {}
    if not isinstance(js, dict):
        return None
    out = sorted(js)
    for inner in ("params", "data", "order"):
        v = js.get(inner)
        if isinstance(v, list) and v and isinstance(v[0], dict):
            v = v[0]
        if isinstance(v, dict):
            out += [f"{inner}.{k}" for k in sorted(v)]
    return out


def ws_frame_summary(url: str, payload) -> dict | None:
    """A sent websocket frame -> {"ws", "method", "keys"}; subscriptions and pings are skipped."""
    try:
        js = json.loads(payload)
    except Exception:
        return None
    if not isinstance(js, dict):
        return None
    method = str(js.get("method") or js.get("type") or js.get("op") or "")
    if method.upper() in ("SUBSCRIBE", "UNSUBSCRIBE", "PING", "PONG"):
        return None
    return {"ws": redact_path(url), "method": method or None, "keys": _keys(js)}


@dataclass
class _Seen:
    """Latest JSON bodies the page fetched, keyed by path."""
    bodies: dict[str, Any] = field(default_factory=dict)
    at: dict[str, float] = field(default_factory=dict)
    posts: list[dict] = field(default_factory=list)      # order POSTs the page sent: see order_post()
    # (time, account id, source): Vest's lastUsedAccountId from the preferences PATCH or user-state GET
    selected: list[tuple] = field(default_factory=list)
    closing: bool = False        # set on Ctrl+C: responses arriving during shutdown are ignored

    WATCH = ("/v3/positions/opened", "/v3/capital/accounts/active", "/v3/accounts",
             "/v3/ticker/latest", "/v3/ticker/24hr", "/v3/user-state", "/v3/positions/opened-orders")

    # Passive record of every non-GET request to Vest and every frame the page sends on its
    # websockets, so the real order request can be identified from the trade log (the ack
    # detector above never matched on the first live pairs). Paths only, ids masked, and only
    # the top-level KEY NAMES of bodies: never values, headers or tokens.
    traffic: list[dict] = field(default_factory=list)

    def on_response(self, resp) -> None:
        # Stopping the bot (Ctrl+C) cancels body reads still in flight: Playwright then raises
        # asyncio.CancelledError (not an Exception) inside this callback and prints a traceback.
        # Harmless; ignore it quietly (2026-12-08).
        if self.closing:
            return
        try:
            self._on_response(resp)
        except asyncio.CancelledError:
            pass

    def _on_response(self, resp) -> None:
        url = resp.url.split("?")[0]
        try:
            if resp.request.method == "POST" and url.endswith(ORDER_PATH):
                body = None
                try:
                    body = resp.json()
                except Exception:
                    pass
                self.posts.append(order_post(time.time(), resp.status, resp.request.post_data, body))
        except Exception:
            pass
        try:
            if 200 <= resp.status < 300 and (url.endswith(PREFS_PATH) or url.endswith(USER_STATE_PATH)):
                body = None
                try:
                    body = resp.json()
                except Exception:
                    pass
                req = resp.request.post_data if resp.request.method != "GET" else None
                aid = last_used_account(req, body)
                if aid:
                    src = "get" if resp.request.method == "GET" else "prefs"
                    self.selected.append((time.time(), aid, src))
                    del self.selected[:-50]
        except Exception:
            pass
        try:
            method = resp.request.method
            if method != "GET" and "vestmarkets.com" in url:
                rec = {"t": time.time(), "kind": "http", "method": method, "path": redact_path(url),
                       "status": resp.status, "req_keys": _keys(resp.request.post_data)}
                try:
                    rec["resp_keys"] = _keys(resp.text())
                except Exception:
                    pass
                self.traffic.append(rec)
                del self.traffic[:-200]
        except Exception:
            pass
        for w in self.WATCH:
            if url.endswith(w):
                try:
                    self.bodies[w] = resp.json()
                    self.at[w] = time.time()
                except Exception:
                    pass


class EdgeVenue:
    eval_without_brackets = True     # the engine must not treat bare eval positions as broken
    funded_tp_only = True            # funded legs carry a take-profit only; no stop-loss

    def __init__(self, page, *, live: bool = False, cfg=None, log: Callable[[str], None] = print,
                 max_age_s: float = 20.0):
        self.page = page
        self.live = bool(live and cfg is not None and getattr(cfg, "live_trading", False))
        self.log = log
        self.max_age_s = max_age_s
        self.seen = _Seen()
        page.on("response", self.seen.on_response)
        page.on("websocket", self._watch_ws)
        self.cfg = cfg
        self.routes = tuple(getattr(cfg, "trade_routes", None) or TRADE_ROUTES)
        self.trade_url = trade_urls(self.routes)[0]
        self.labels: dict[str, str] = {}          # account id -> "Account 74"
        self.kinds: dict[str, Kind] = {}          # account id -> EVAL / FUNDED, filled by snapshot()
        self.SEL_SUBMIT = {Side.LONG: SEL["submit_long"], Side.SHORT: SEL["submit_short"]}
        self.emit: Callable[..., None] = lambda kind, **data: None   # trade log hook: emit("plan", ...)
        self.last_amount: float | None = None
        self.last_order_value: float | None = None
        self.leg_info: dict[str, dict] = {}
        self.fills_logged: set[str] = set()      # accounts whose fill this submit_pair already logged
        self._labels_refreshed: dict[str, float] = {}   # unknown account id -> last switcher re-read
        self._switched_at: dict[str, float] = {}        # account id -> when the bot last switched to it
        self._reloaded_at = 0.0                         # last reload_page(): older confirmations don't count
        self.select_timeout_s = 5.0      # wait for Vest to confirm the selected account before a click
        self.notices: list[str] = []          # messages for Adam; the engine sends them each tick
        self.dialogs_alerted: set[str] = set()
        self.dialog_timeout_s = 5.0
        # Off until the runner's trading loop starts (after YES): attach, the startup summary, dryrun
        # and pair leave the "Evaluation Passed" dialog alone instead of clicking or stopping.
        self.allow_graduate = False

    def _watch_ws(self, ws) -> None:
        def sent(payload):
            rec = ws_frame_summary(ws.url, payload)
            if rec:
                self.seen.traffic.append({"t": time.time(), "kind": "ws", **rec})
                del self.seen.traffic[:-200]
        try:
            ws.on("framesent", sent)
        except Exception:
            pass

    def _order_request_sent(self, since: float, window_s: float = 5.0) -> bool:
        """Did the page send anything in the few seconds after the click other than Vest's analytics
        (/mtx/)? Any other request or websocket frame counts as a possible order: then the leg is
        never sent again. Only the click's own window counts: later background traffic (the page
        polling) blocked the retry at 23:37 on 2026-12-10."""
        return any("/mtx/" not in str(r.get("path") or r.get("ws") or "")
                   for r in self.traffic_since(since - 0.5) if r["t"] <= since + window_s)

    def new_version_offered(self) -> bool:
        """Vest's "A new version is available / Reload" toast (seen 2026-12-10 23:37, when the click
        sent no order): the page is running an old build."""
        try:
            return bool(self.page.evaluate(
                "() => /a new version is available/i.test(document.body.innerText || '')"))
        except Exception:
            return False

    def reload_page(self) -> None:
        """A fresh trade page: reload, then wait until Vest has fetched positions and accounts again
        (Adam, 2026-12-10: after a claim, refresh rather than wait)."""
        self.goto_trade()
        t0 = time.time()
        self.page.reload(wait_until="domcontentloaded")
        deadline = time.time() + 30
        while time.time() < deadline and any(self.seen.at.get(w, 0) < t0 for w in
                                             ("/v3/positions/opened", "/v3/capital/accounts/active")):
            self.page.wait_for_timeout(250)
        self._reloaded_at = t0               # Vest must confirm the selected account again after this
        self.emit("page_reloaded")

    def traffic_since(self, since: float) -> list[dict]:
        return [{**r, "dt": round(r["t"] - since, 3)} for r in self.seen.traffic if r["t"] >= since]

    # ---- connection -------------------------------------------------------
    @classmethod
    def attach(cls, pw, cdp_url: str = "http://127.0.0.1:9222", **kw) -> "EdgeVenue":
        browser = pw.chromium.connect_over_cdp(cdp_url)
        pages = [p for c in browser.contexts for p in c.pages if p.url.startswith(BASE)]
        if not pages:
            raise RuntimeError("No Vest tab in the bot's browser window. Run open_edge.ps1 (Windows) or "
                               "./open_browser.sh (macOS) and log in.")
        v = cls(pages[0], **kw)
        v.goto_trade()
        return v

    def on_trade_page(self) -> bool:
        return on_trade_page(self.page.url, self.routes)

    def market_reference(self) -> tuple[float, str, float] | None:
        """(price, source, tolerance) for NDX-USD-PERP from what the page fetched: the live mark from
        /v3/ticker/latest, else the 24h average from /v3/ticker/24hr. None if neither has the symbol."""
        mark = symbol_mark(self.seen.bodies.get("/v3/ticker/latest"))
        if mark is not None:
            return mark, "mark", MARKET_TOLERANCE
        avg = symbol_avg_24h(self.seen.bodies.get("/v3/ticker/24hr"))
        if avg is not None:
            return avg, "24h average", MARKET_TOLERANCE_24H
        return None

    def page_symbols(self) -> list[str]:
        """Symbols in the page's own market-data requests since it loaded (read from the browser's
        resource timing list: no request is made). [] if unavailable."""
        try:
            return symbols_in_urls(self.page.evaluate(PAGE_SYMBOLS_JS))
        except Exception:
            return []

    def check_market(self, wait_s: float = 10.0) -> float:
        """Refuse to trade unless the tab is the Nasdaq 100 market (NDX-USD-PERP):
        1. an accepted trade-page route;
        2. the page's own chart/candle/trade-history requests name NDX-USD-PERP (the latest one);
        3. the page's Mid Price close to Vest's NDX-USD-PERP price: the live mark if the bot saw
           /v3/ticker/latest, else the 24h average from /v3/ticker/24hr. With the market shut long
           enough for the 24h volume to be 0 (weekends) there is no such price: then 2 alone decides.
        Waits up to `wait_s` for the page's requests. Returns the page mid."""
        if not self.on_trade_page():
            raise NotMapped(f"not on the Nasdaq 100 trade page ({self.page.url}); accepted: {', '.join(self.routes)}")
        deadline = time.time() + wait_s
        while True:
            ref, syms = self.market_reference(), self.page_symbols()
            if (ref is not None and syms) or time.time() >= deadline:
                break
            self.page.wait_for_timeout(250)
        if syms and syms[-1] != SYMBOL:
            raise NotMapped(f"the page is showing {syms[-1]}, not {SYMBOL}: wrong market, not trading")
        mid = self.mid_price()
        if ref is not None:
            price, source, tol = ref
            if abs(mid / price - 1) > tol:
                raise NotMapped(f"page Mid Price {mid:,.2f} is not {SYMBOL} ({source} {price:,.2f}): wrong market "
                                f"on the order form, not trading")
            return mid
        if syms:
            return mid          # no traded price in the lists (24h volume 0): the page's requests confirm it
        have = sorted(w for w in ("/v3/ticker/latest", "/v3/ticker/24hr") if w in self.seen.bodies)
        raise NotMapped(f"could not confirm the page is {SYMBOL}: no price for it in {', '.join(have) or 'no price list'} "
                        f"and no market-data request naming it. Not trading")

    def goto_trade(self) -> None:
        if not self.on_trade_page():
            self.page.goto(self.trade_url, wait_until="domcontentloaded")
        self.handle_dialogs()
        self.page.locator(SEL["size"]).wait_for(timeout=20_000)

    # ---- Vest's own modals ------------------------------------------------
    def _dialog_title(self, d) -> str:
        try:
            return (d.inner_text().strip().split("\n") or [""])[0].strip()
        except Exception:
            return ""

    def handle_dialogs(self) -> list[str]:
        """Deal with modals Vest opens by itself, which cover the order form.
        "Evaluation Passed": click "Go to Funded Account" (live only; a dry run stops before it).
        Anything else: Escape, then the dialog's own close X; never any other button inside it.
        Returns the titles handled. Raises NotMapped if a dialog will not go away."""
        handled = []
        for _ in range(3):
            dialogs = self._visible_dialogs()
            if not dialogs:
                return handled
            d = dialogs[0]
            title = self._dialog_title(d)
            label = self.active_label()
            if title == PASSED_TITLE:
                if not self.allow_graduate:
                    return handled       # startup summary, before YES: leave the dialog for the engine
                btn = d.get_by_role("button", name=GRADUATE_BUTTON, exact=True)
                if not (btn.count() == 1 and btn.is_visible() and btn.is_enabled()):
                    # 2026-12-07 01:06 UTC, Account 111: a variant with an "I Understand" button and no
                    # "Go to Funded Account". Its wording is not mapped yet, so nothing inside it is
                    # clicked: record the text, tell Adam once, close it like an unknown dialog (Escape,
                    # then its X). Only a dialog that will not close stops the loop.
                    text = self._dialog_text(d)
                    self.emit("dialog", title=title, account=label, variant="passed_without_graduate",
                              text=text, buttons=self._dialog_buttons(d))
                    self._evidence("passed-dialog-" + re.sub(r"\W+", "_", label))
                    key = f"{PASSED_TITLE}:{label}"
                    if key not in self.dialogs_alerted:
                        self.dialogs_alerted.add(key)
                        self.notices.append(f"ACTION NEEDED: {label} passed, but Vest's '{PASSED_TITLE}' dialog has "
                                            f"no '{GRADUATE_BUTTON}' button. The bot closed it without clicking "
                                            f"anything in it; check the account on Vest. Dialog text: {text[:300]}")
                    self.page.keyboard.press("Escape")
                    if not self._wait_dialog_gone(d, title, raise_=False):
                        x = d.locator('[data-slot="dialog-close"]')
                        if x.count():
                            x.first.click(force=True)
                        if not self._wait_dialog_gone(d, title, raise_=False):
                            raise NotMapped(f"'{PASSED_TITLE}' dialog without a '{GRADUATE_BUTTON}' button "
                                            f"did not close")
                    handled.append(title)
                    continue
                if not self.live:
                    self.emit("dry_click", what=f"{GRADUATE_BUTTON} ({label})")
                    raise DryRunStop(f"dry run: would click '{GRADUATE_BUTTON}' on {label}")
                btn.click(force=True)
                self._wait_dialog_gone(d, title)
                self.emit("graduated", account=label)
                if not self.on_trade_page():
                    self.page.goto(self.trade_url, wait_until="domcontentloaded")
                self.notices.append(f"Eval passed on {label}; clicked '{GRADUATE_BUTTON}', "
                                    f"the funded account is now live")
                self.labels.clear()               # the switcher changes: re-read it on next use
                self.seen.at.clear()              # and refetch accounts/positions
            else:
                self.emit("dialog", title=title, account=label)
                if title not in self.dialogs_alerted:
                    self.dialogs_alerted.add(title)
                    self.notices.append(f"Vest showed a '{title}' dialog on {label}; the bot closed it "
                                        f"without clicking anything in it")
                self.page.keyboard.press("Escape")
                if not self._wait_dialog_gone(d, title, raise_=False):
                    x = d.locator('[data-slot="dialog-close"]')
                    if x.count():
                        x.first.click(force=True)
                    self._wait_dialog_gone(d, title)
            handled.append(title)
        return handled

    def _dialog_text(self, d) -> str:
        try:
            return " ".join(d.inner_text().split())
        except Exception:
            return ""

    def _dialog_buttons(self, d) -> list[str]:
        try:
            return [" ".join(b.inner_text().split()) for b in d.locator("button").all()]
        except Exception:
            return []

    def _wait_dialog_gone(self, d, title: str, timeout_s: float | None = None, raise_: bool = True) -> bool:
        deadline = time.time() + (self.dialog_timeout_s if timeout_s is None else timeout_s)
        while time.time() < deadline:
            try:
                if not d.is_visible():
                    return True
            except Exception:
                return True
            self.page.wait_for_timeout(100)
        if raise_:
            raise NotMapped(f"Vest's '{title}' dialog did not close")
        return False

    def graduate(self, account_id: str) -> bool:
        """Promote a passed evaluation: select it so Vest shows its "Evaluation Passed" modal, then
        handle_dialogs clicks "Go to Funded Account". True if that happened."""
        before = len(self.notices)
        self.goto_trade()
        self.select_account(account_id)
        deadline = time.time() + 5
        while time.time() < deadline and not any(
                d.is_visible() for d in self.page.locator('[role="dialog"]').all()):
            self.page.wait_for_timeout(100)
        self.handle_dialogs()
        return len(self.notices) > before

    def refresh_data(self) -> None:
        """Reload so the page refetches positions/accounts (only when our copy is stale)."""
        now = time.time()
        stale = [w for w in ("/v3/positions/opened", "/v3/capital/accounts/active")
                 if now - self.seen.at.get(w, 0) > self.max_age_s]
        if stale:
            # A slow reload occasionally misses the 15 s wait (2026-12-08 11:26 and 12:58 UTC: one tick
            # each, fine on the next). Reload once more and wait longer before calling it logged out.
            for wait_s in (15, 30):
                self.page.reload(wait_until="domcontentloaded")
                deadline = time.time() + wait_s
                while time.time() < deadline and any(now >= self.seen.at.get(w, 0) for w in stale):
                    self.page.wait_for_timeout(250)
                missing = [w for w in stale if now >= self.seen.at.get(w, 0)]
                if not missing:
                    return
            raise RuntimeError(f"Vest page did not fetch {missing}; logged out?")

    # ---- reading ----------------------------------------------------------
    def mid_price(self, timeout_s: float = 3.0) -> float:
        """The header's Mid Price. Right after a reload it can be missing for a moment, so retry."""
        deadline = time.time() + timeout_s
        while True:
            try:
                txt = self.page.locator('[data-testid="market-midPrice"]').first.inner_text(timeout=500)
                m = re.search(r"\$?([\d,]+(?:\.\d+)?)", txt.replace("Mid Price", ""))
                if m:
                    return float(m.group(1).replace(",", ""))
            except Exception:
                pass
            m = re.search(r"Mid Price\s*\$?([\d,]+(?:\.\d+)?)", self.page.locator("body").inner_text())
            if m:
                return float(m.group(1).replace(",", ""))
            if time.time() > deadline:
                raise NotMapped("Mid Price not on page")
            self.page.wait_for_timeout(200)

    def snapshot(self) -> Snapshot:
        # "Go to Funded Account" (and anything Adam clicks) can leave the tab on another page, e.g.
        # /portfolio (2026-12-03): always read from the NQ trade page
        if not self.on_trade_page():
            self.page.goto(self.trade_url, wait_until="domcontentloaded")
            self.seen.at.clear()
        self.refresh_data()
        if self.handle_dialogs():
            self.refresh_data()
        self._check_panel()
        b = self.seen.bodies
        positions = parse_positions(b.get("/v3/positions/opened") or {})
        equity: dict[str, float] = {}
        acc = b.get("/v3/accounts") or []
        for r in (acc.get("accounts") or [] if isinstance(acc, dict) else acc):
            # live data: {"accounts": [{"account_id", "amount", ...}], "next": null}
            v = _f(r.get("amount") or r.get("balance") or r.get("equity"))
            if v is not None:
                equity[str(r.get("account_id"))] = v
        # "amount" is free collateral: margin locked in open positions is not in it, so add it back
        # (Account 74 on 2026-12-02: amount 3900.97 + collateral 1097.51 = 4998.48 realised balance)
        for p in (b.get("/v3/positions/opened") or {}).get("positions") or []:
            aid = str(p.get("accountId"))
            if aid in equity:
                equity[aid] += _f(p.get("collateral"), 0.0)
        cap = b.get("/v3/capital/accounts/active") or []
        accts = parse_accounts(cap, positions, equity)
        self.kinds = {a.id: a.kind for a in accts}
        self._log_new_accounts(cap, accts)
        return Snapshot(ts=datetime.now(timezone.utc), price=self.mid_price(),
                        market_open=self.market_open(), accounts=accts)

    ROW_FIELDS = ("plan_name", "plan_id", "initial_capital", "max_drawdown_pct", "max_drawdown_limit",
                  "max_daily_loss_pct", "daily_loss_floor", "daily_reset_balance", "daily_reset_equity",
                  "daily_reset_base_limit", "max_leverage", "target_equity", "status", "stage", "origin")

    def _log_new_accounts(self, cap, accts: list[Account]) -> None:
        """Log Vest's rules for each account the first time it is seen (sizes, limits, plan: no ids
        beyond the account's own), so a Fail Price that disagrees can be explained from the log."""
        seen = getattr(self, "_rows_logged", None)
        if seen is None:
            seen = self._rows_logged = set()
        parsed = {a.id: a for a in accts}
        rows = cap.get("accounts", cap) if isinstance(cap, dict) else cap
        for r in rows or []:
            aid = str(r.get("account_id") or r.get("accountId") or r.get("id"))
            if aid in seen or aid not in parsed:
                continue
            seen.add(aid)
            a = parsed[aid]
            self.emit("account_rules", account=self.labels.get(aid, aid), account_id=aid,
                      parsed={"size": a.size, "balance": a.balance, "floor": a.floor, "target": a.target,
                              "kind": a.kind.value},
                      **{k: r.get(k) for k in self.ROW_FIELDS if k in r})

    def market_open(self) -> bool:
        t = self.seen.bodies.get("/v3/ticker/latest")
        rows = t if isinstance(t, list) else (t or {}).get("tickers", [])
        for r in rows or []:
            if r.get("symbol") == SYMBOL:
                return str(r.get("status", "")).upper() in ("TRADING", "OPEN", "ACTIVE")
        return True     # unknown: the schedule's calendar still blocks closed hours

    # ---- account switching ------------------------------------------------
    def active_label(self) -> str:
        # .first: /portfolio also has a second (drawer) trigger with the same testid
        return " ".join(self.page.locator(SEL["acct_trigger"]).first.inner_text().split())

    def _item_for(self, account_id: str):
        """The switcher entry for an account id: each entry holds an edit-account-name-<uuid> button."""
        return self.page.locator(SEL["acct_item"]).filter(
            has=self.page.locator(f'[data-testid="edit-account-name-{account_id}"]'))

    def _open_switcher(self) -> None:
        """Open the account switcher. The trigger's middle holds a copy-id icon that swallows a
        centred click (2026-12-02, with the wider "Evaluation" badge), so click its left edge, and
        fall back to the menu's keyboard opener (ArrowDown on the focused trigger)."""
        trig = self.page.locator(SEL["acct_trigger"]).first
        trig.click(position={"x": 8, "y": 12}, force=True)
        try:
            self.page.locator(SEL["acct_item"]).first.wait_for(timeout=2_000)
            return
        except Exception:
            pass
        if trig.get_attribute("aria-expanded") != "true":
            trig.focus()
            trig.press("ArrowDown")
        self.page.locator(SEL["acct_item"]).first.wait_for(timeout=5_000)

    def _visible_dialogs(self) -> list:
        try:
            return [d for d in self.page.locator('[role="dialog"]').all() if d.is_visible()]
        except Exception:
            return []

    def dialog_open(self) -> bool:
        return bool(self._visible_dialogs())

    def account_names(self) -> dict[str, str]:
        """{account id: 'Account 74'} read from the switcher (opened, then closed with Escape).
        While a Vest modal covers the page the switcher can't open: return {} and read the
        names later (select_account re-reads them once the modal is handled)."""
        if self.dialog_open():
            self.emit("names_deferred", reason="a Vest dialog covers the page")
            return {}
        try:
            self._open_switcher()
            names = {}
            for it in self.page.locator(SEL["acct_item"]).all():
                btn = it.locator('[data-testid^="edit-account-name-"]').first
                aid = (btn.get_attribute("data-testid") or "").removeprefix("edit-account-name-")
                m = re.search(r"Account\s+\S+", it.inner_text())
                if aid and m:
                    names[aid] = m.group(0)
            return names
        finally:
            self.page.keyboard.press("Escape")
            # let the switcher finish closing, or an immediate re-open (select_account) toggles it shut
            try:
                self.page.locator(SEL["acct_item"]).first.wait_for(state="hidden", timeout=3_000)
            except Exception:
                pass
            self.page.wait_for_timeout(300)

    def select_account(self, account_id: str) -> None:
        self.handle_dialogs()
        if not self.labels:
            self.labels.update(self.account_names())
        label = self.labels.get(account_id)
        if label is None and time.time() - self._labels_refreshed.get(account_id, 0) > LABEL_REFRESH_S:
            # a new account (bought, or promoted from an eval) since the switcher was last read
            self._labels_refreshed[account_id] = time.time()
            self.labels.update(self.account_names())
            label = self.labels.get(account_id)
            if label is None:
                # the switcher keeps the list it loaded with: reload the page so it fetches the new
                # accounts (2026-12-03 15:20: 6 evals bought mid-run, 2 missing from the switcher)
                self.emit("switcher_reload", account=account_id)
                self.page.reload(wait_until="domcontentloaded")
                self.page.locator(SEL["size"]).wait_for(timeout=20_000)
                self.handle_dialogs()
                self.labels.update(self.account_names())
                label = self.labels.get(account_id)
        if label is None:
            raise UnknownAccount(account_id, f"account {account_id} is not in the switcher")
        if re.search(rf"\b{re.escape(label)}(?!\d)", self.active_label()):
            return
        item = self._item_for(account_id)
        try:
            self._open_switcher()
            item.wait_for(timeout=5_000)
        except Exception:
            self.page.keyboard.press("Escape")
            raise NotMapped(f"no switcher entry for {label}")
        # click the entry's left edge (its name), away from the edit-name / risk-control buttons
        self._switched_at[account_id] = time.time()
        item.click(position={"x": 10, "y": 10}, force=True)
        deadline = time.time() + 10
        while not re.search(rf"\b{re.escape(label)}(?!\d)", self.active_label()):
            if time.time() > deadline:
                raise RuntimeError(f"switcher did not change to {label}")
            self.page.wait_for_timeout(200)
        self.page.locator(SEL["size"]).wait_for(timeout=10_000)
        self.page.wait_for_timeout(500)     # the page fetches a fresh token for the account

    # ---- order form ------------------------------------------------------
    def _form(self):
        return self.page.locator(SEL["size"]).locator(FORM_XPATH)

    def _type_size(self, value: str) -> None:
        """Real keystrokes (the field ignores fill()). Digits and '.' only: never Enter,
        because Enter in this form would submit an order."""
        assert re.fullmatch(r"[0-9.]*", value), value
        box = self.page.locator(SEL["size"])
        box.click(force=True)
        box.press(SELECT_ALL)
        box.press("Backspace")
        if value:
            box.press_sequentially(value, delay=TYPE_DELAY_MS)

    def _type_price(self, selector: str, value: float) -> None:
        txt = f"{value:.2f}"
        box = self.page.locator(selector)
        box.click(force=True)
        box.press(SELECT_ALL)
        box.press("Backspace")
        box.press_sequentially(txt, delay=TYPE_DELAY_MS)
        got = box.input_value().replace(",", "")
        if abs(float(got or 0) - value) > 0.01:
            raise NotMapped(f"{selector} shows {got!r}, expected {txt}")

    def _wait_order_value(self, typed: float, timeout_s: float = 3.0, notional: float | None = None) -> float:
        """Poll until the size box shows `typed` and the Order Value has settled (two equal reads), or,
        given `notional`, until the first Order Value already within SIZE_TOL of it."""
        deadline, last = time.time() + timeout_s, None
        while time.time() < deadline:
            got = self.page.locator(SEL["size"]).input_value().replace(",", "")
            ov = parse_order_value(self._form().inner_text())
            if got and abs(float(got) - typed) <= 0.01 and ov:
                if ov == last or (notional and abs(ov / notional - 1) <= SIZE_TOL):
                    return ov
                last = ov
            self.page.wait_for_timeout(100)
        got = self.page.locator(SEL["size"]).input_value().replace(",", "")
        if abs(float(got or 0) - typed) > 0.01:
            raise NotMapped(f"size box shows {got!r}, expected {typed:.2f}")
        raise NotMapped("Order Value did not settle")

    def _fill_form(self, side: Side, notional: float, amount: float | None = None) -> str:
        """Type the USD amount so Vest's Order Value matches `notional` (within SIZE_TOL).
        `amount` (from prepare) is typed first; one correction is allowed if the Order Value is off."""
        self.goto_trade()
        tab = self.page.locator(SEL["tab_market"])
        if tab.get_attribute("data-state") != "active":
            tab.click(force=True)
        unit = self.page.locator(SEL["size_unit"]).inner_text()
        if "USD" not in unit:
            raise NotMapped(f"size unit is {unit!r}, expected USD")
        typed = amount or notional
        self._type_size(f"{typed:.2f}")
        ov = self._wait_order_value(typed, notional=notional)
        if abs(ov / notional - 1) > SIZE_TOL:
            typed = corrected_amount(typed, notional, ov)
            self._type_size(f"{typed:.2f}")
            ov = self._wait_order_value(typed)
            if abs(ov / notional - 1) > SIZE_TOL:
                raise NotMapped(f"Order Value ${ov:,.2f} still off target ${notional:,.2f} after typing {typed:.2f}")
        self.last_amount, self.last_order_value = typed, ov
        return self._form().inner_text()

    def clear_form(self) -> None:
        self._type_size("")
        box = self.page.locator(SEL["tpsl"])
        if box.count() and box.get_attribute("data-state") == "checked":
            box.click(force=True)

    def prepare(self, account_id: str, side: Side, notional: float) -> Ticket:
        """Fill the form (no click) to read Vest's Fail Price for this account at `notional`.
        The Fail Price is only read once Vest confirms this account is the selected one (its Fail Price
        depends on the account's balance and drawdown) and the figure has stopped changing; it is
        logged with the amount, Order Value and mid so a disagreement can be explained afterwards."""
        if self.new_version_offered():
            # before the pair, never between its two clicks
            self.emit("new_version_reload", account=self.labels.get(account_id))
            self.reload_page()
        self.select_account(account_id)
        self.check_market()
        try:
            self._fill_form(side, notional)
            self._confirm_selected(account_id)
            fl, fs, reads = self._stable_fail_prices()
            ref = self.mid_price()
        finally:
            self.clear_form()
        fail = fl if side is Side.LONG else fs
        latest = self.seen.selected[-1][1] if self.seen.selected else None
        self.emit("prepared", account=self.labels.get(account_id, account_id), side=side.value,
                  notional=notional, amount=self.last_amount, order_value=self.last_order_value,
                  fail_price=fail, ref=ref, fail_reads=reads,
                  vest_selected=self.labels.get(latest, latest) if latest else None)
        if fail is None:
            raise NotMapped(f"no Fail Price shown for {side.value} on {account_id}")
        return Ticket(account_id=account_id, side=side, notional=notional, ref_price=ref, fail_price=fail,
                      amount=self.last_amount)

    def _stable_fail_prices(self, timeout_s: float = 2.0) -> tuple[float | None, float | None, int]:
        """Read the form's Fail Prices until two reads 100 ms apart agree (they can trail the Order
        Value by a moment). Returns (long, short, number of reads)."""
        deadline, last, n = time.time() + timeout_s, None, 0
        while True:
            got = parse_fail_prices(self._form().inner_text())
            n += 1
            if got == last and None not in got:
                return got[0], got[1], n
            if time.time() > deadline:
                return got[0], got[1], n
            last = got
            self.page.wait_for_timeout(100)

    def _untick_tpsl(self) -> None:
        box = self.page.locator(SEL["tpsl"])
        if box.get_attribute("data-state") == "checked":
            box.click(force=True)
            self.page.wait_for_timeout(100)
        if box.get_attribute("data-state") == "checked":
            raise NotMapped("TP/SL would not untick")

    def _set_brackets(self, side: Side, tp: float, sl: float, *, notional: float | None = None,
                      ref: float | None = None, mode: str = "usd") -> dict:
        """Funded accounts: tick TP/SL and enter the take-profit only, leaving the Stop Loss box
        empty (Vest closes the account at its drawdown). mode "usd" (Adam's way: Profit $ in the
        "In $" tab) or "price" (snapped to the 0.25 tick). `sl` is accepted but not entered."""
        self._tick_tpsl()
        if self.page.locator(SEL["tpsl_limit"]).get_attribute("data-state") == "checked":
            raise NotMapped("'Execute as limit order' is on; the bot only uses market TP/SL")
        if mode == "price":
            unit = self.page.locator(SEL["tpsl_unit_price"])
            if unit.get_attribute("data-state") != "active":
                unit.click(force=True)
            tp, _ = round_brackets(tp, sl)
            self._type_price(SEL["tp_price"], tp)
            self._clear_sl()
            return {"mode": "price", "tp": tp, "sl": None}
        if mode != "usd" or notional is None or ref is None:
            raise ValueError("usd mode needs notional and ref")
        unit = self.page.locator(SEL["tpsl_unit_usd"])
        if unit.get_attribute("data-state") != "active":
            unit.click(force=True)
        deadline = time.time() + 2
        while unit.get_attribute("data-state") != "active" and time.time() < deadline:
            self.page.wait_for_timeout(50)
        if unit.get_attribute("data-state") != "active":
            raise NotMapped("could not switch TP/SL to 'In $'")
        tp_usd, _ = usd_brackets(notional, ref, tp, sl)
        self._type_price(SEL["tp_price"], tp_usd)
        self._clear_sl()      # funded: take-profit only; Vest closes the account at its drawdown
        deadline, tp_fill = time.time() + 3, None
        while time.time() < deadline:
            form = self._form().inner_text()
            tp_fill = parse_usd_fill_prices(form)["tp"][0 if side is Side.LONG else 1]
            if tp_fill is not None:
                break
            self.page.wait_for_timeout(100)
        fl, fs = parse_fail_prices(form)
        info = {"mode": "usd", "tp_usd": tp_usd, "sl_usd": None, "tp_fill": tp_fill,
                "fail": fl if side is Side.LONG else fs}
        if tp_fill is None:
            raise NotMapped(f"could not read the TP Fill Price from the form: {info}")
        return info

    def _tick_tpsl(self) -> None:
        """Tick TP/SL and wait for the Take Profit box. 2026-12-03 14:43: after the force click the
        box never appeared on the new funded accounts, so: confirm the checkbox state, fall back to a
        normal click, and keep a screenshot if it still fails."""
        box = self.page.locator(SEL["tpsl"])
        tp = self.page.locator(SEL["tp_price"])
        # a direct DOM click is near-instant; if the box hasn't opened within 0.3 s, Playwright's
        # normal click (slow in the background window, ~2 s, but reliable) gets 3 s
        for attempt, wait_ms in (("js", 300), ("normal", 3_000)):
            if box.get_attribute("data-state") != "checked":
                if attempt == "js":
                    box.evaluate("e => e.click()")
                else:
                    box.click()
            try:
                tp.wait_for(timeout=wait_ms)
                return
            except Exception:
                pass
        self._evidence("tpsl")
        raise NotMapped(f"TP/SL box did not open (checkbox state {box.get_attribute('data-state')!r})")

    NO_ACK_JS = r"""() => {
        const txt = e => (e.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 300);
        const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
        const q = s => [...document.querySelectorAll(s)].filter(vis);
        return {dialogs: q('[role="dialog"],[role="alertdialog"]').map(txt),
                toasts: q('[data-notification-toaster] > *, [data-sonner-toast], [role="status"]').map(txt).filter(Boolean),
                amount: (document.querySelector('[data-testid="order-amount-input"], input[name="amount"]') || {}).value,
                buttons: q('button[type=submit]').map(b => [txt(b), b.disabled]),
                // what a click on each order button's centre would actually hit (an overlay?)
                hit: q('button[type=submit]').map(b => { const r = b.getBoundingClientRect();
                    const e = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
                    return [txt(b), !!e && (e === b || b.contains(e)), e ? (e.tagName + ' ' + (e.getAttribute('data-testid') || '') + ' ' + txt(e).slice(0, 60)) : null]; }),
                banner: txt([...document.querySelectorAll('body *')].find(e => /payouts? processing/i.test(e.innerText || '') && e.children.length < 3) || null)};
    }"""

    def _no_ack_evidence(self, t) -> None:
        """2026-12-08 18:27 and 19:17: a Buy click sent no order to Vest at all, and the screenshot
        taken 20 s later showed nothing. Record the page right after the click instead."""
        try:
            self.emit("no_ack_page", account=self.labels.get(t.account_id, t.account_id),
                      **self.page.evaluate(self.NO_ACK_JS))
        except Exception as e:
            self.emit("no_ack_page", account=self.labels.get(t.account_id, t.account_id), error=str(e)[:200])
        self._evidence("no-ack")

    def _evidence(self, what: str) -> None:
        """Screenshot for diagnosing a failed step (logs/fail-<what>-<time>.png); best effort."""
        try:
            import os
            d = getattr(self.cfg, "log_dir", "logs") or "logs"
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, f"fail-{what}-{time.strftime('%Y%m%d-%H%M%S')}.png")
            self.page.screenshot(path=path)
            self.emit("evidence", what=what, path=path)
        except Exception:
            pass

    def _clear_sl(self) -> None:
        box = self.page.locator(SEL["sl_price"])
        if box.input_value():
            box.click(force=True)
            box.press(SELECT_ALL)
            box.press("Backspace")
        if box.input_value():
            raise NotMapped(f"Stop Loss box would not clear: {box.input_value()!r}")

    def _guarded_click(self, selector: str, what: str) -> None:
        if NEVER_CLICK.search(selector) and selector not in CLAIM_ALLOWED:
            raise PermissionError(f"refusing to click {selector}")
        if TRADING.search(selector) and not self.live:
            raise DryRunStop(f"dry run: would click {what}")
        loc = self.page.locator(selector)
        # Playwright's actionability wait costs ~2 s per click in the bot's (background) Edge window,
        # so check the control ourselves and click without it.
        if not (loc.is_visible() and loc.is_enabled()):
            raise NotMapped(f"{what}: control not visible/enabled")
        loc.click(force=True)

    # ---- trading ---------------------------------------------------------
    def _send_leg(self, t: Ticket, tp: float, sl: float) -> float:
        """Fill the form for one leg and click Buy/Sell (DryRunStop instead, unless live).
        Returns the click time. Does not wait for the fill."""
        kind = self.kinds.get(t.account_id)
        if kind is None:
            raise NotMapped(f"kind of {t.account_id} unknown; take a snapshot first")
        self.select_account(t.account_id)
        try:
            self._fill_form(t.side, t.notional, amount=t.amount)
            info = {"amount": self.last_amount, "order_value": self.last_order_value}
            if kind is Kind.EVAL:
                self._untick_tpsl()      # evaluations: no TP/SL, Vest closes the account at pass/fail
            else:
                info.update(self._set_brackets(t.side, tp, sl, notional=t.notional, ref=t.ref_price))
            info["selected_dt"] = round(time.time() - self._confirm_selected(t.account_id), 3)
            self.leg_info[t.account_id] = info
            btn = SEL["submit_long"] if t.side is Side.LONG else SEL["submit_short"]
            t_click = time.time()
            brk = "no TP/SL, evaluation" if kind is Kind.EVAL else f"TP {tp:.2f}, no SL"
            self._guarded_click(btn, f"{t.side.value} ${t.notional:,.0f} on {self.labels.get(t.account_id)}"
                                     f" ({brk})")
            return t_click
        finally:
            if not self.live:
                self.clear_form()

    def _confirm_selected(self, account_id: str) -> float:
        """Before any Buy/Sell click: Vest's own record of the selected account (lastUsedAccountId, from
        the preferences PATCH the page sends on a switch, or the user-state GET on load) must be this
        account, and newer than the bot's last switch to it. The header label alone is not enough:
        2026-12-03 14:55 the header read Account 81 but Vest booked the order on Account 86.
        Waits up to select_timeout_s (the PATCH comes a moment after the switch, while the form is
        being filled); otherwise NotMapped, before anything is clicked. Returns the confirmation time."""
        since = max(self._switched_at.get(account_id, 0.0), self._reloaded_at)
        deadline = time.time() + self.select_timeout_s
        while True:
            latest = self.seen.selected[-1] if self.seen.selected else None
            if latest and latest[1] == account_id and latest[0] >= since:
                return latest[0]
            if time.time() > deadline:
                break
            self.page.wait_for_timeout(50)
        self._evidence("selected")
        got = latest[1] if latest else None
        raise SelectionUnconfirmed(account_id, f"Vest has not confirmed {self.labels.get(account_id, account_id)} "
                                   f"as the selected account (Vest's last used account: "
                                   f"{self.labels.get(got, got) if got else 'unknown'})")

    def _order_ack(self, since: float, account_id: str, side: Side, timeout_s: float = 3.0,
                   ignore: set | None = None) -> dict | None:
        """Vest's response to the order POST for this account and side after `since` (see match_ack).
        An accepted order booked on ANOTHER account comes back as {"wrong_account": id, ...}."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            stray = self._stray(since, account_id, ignore)
            if stray:
                return stray
            hit = match_ack(self.seen.posts, since, account_id, side)
            if hit:
                return {"status": hit["status"], "dt": round(hit["t"] - since, 3),
                        "order_id": hit["order_id"]}
            self.page.wait_for_timeout(25)
        return self._stray(since, account_id, ignore)

    def _stray(self, since: float, account_id: str, ignore: set | None = None) -> dict | None:
        posts = [p for p in self.seen.posts if not (ignore and p.get("order_id") in ignore)]
        p = stray_post(posts, since, account_id)
        if p is None:
            return None
        return {"status": p["status"], "dt": round(p["t"] - since, 3), "order_id": p["order_id"],
                "wrong_account": p["account"]}

    def _collect_fills(self, tickets: list[Ticket], timeout_s: float = 10.0) -> list[Fill]:
        """Reload until every ticket's account shows a position (or time runs out)."""
        deadline, got = time.time() + timeout_s, {}
        while time.time() < deadline and len(got) < len(tickets):
            self.seen.at.pop("/v3/positions/opened", None)
            self.refresh_data()
            raw = self.seen.bodies.get("/v3/positions/opened") or {}
            pos = parse_positions(raw)
            qty = {str(r.get("accountId")): (_f(r.get("quantity")), _f(r.get("fee")))
                   for r in raw.get("positions") or [] if r.get("symbol") == SYMBOL}
            for t in tickets:
                p = pos.get(t.account_id)
                if p is not None and t.account_id not in got:
                    q, fee = qty.get(t.account_id, (None, None))
                    f = Fill(account_id=t.account_id, side=t.side, price=p.entry, notional=p.notional,
                             fee=fee if fee is not None else p.notional * NQ_FEE_FRAC, ref_price=t.ref_price)
                    got[t.account_id] = f
                    if t.account_id in self.fills_logged:
                        continue     # already logged (leg 1 is re-read after leg 2): one line per fill
                    self.fills_logged.add(t.account_id)
                    self.emit("fill", account=self.labels.get(t.account_id, t.account_id), side=t.side.value,
                              price=f.price, qty=q, notional=round(f.notional, 2), fee=f.fee, ref=t.ref_price,
                              slippage_frac=slippage(t.side, f.price, t.ref_price),
                              slippage_pts=t.side.sign * (f.price - t.ref_price))
        return [got[t.account_id] for t in tickets if t.account_id in got]

    def submit_pair(self, legs: list[tuple[Ticket, float, float]]) -> list[Fill]:
        """Both legs back to back: leg 2 is filled in and clicked as soon as Vest has accepted
        leg 1's order (its POST came back OK), without waiting for leg 1's fill. Fills are checked
        afterwards. Dry run: both legs are walked to the click and DryRunStop reports the gap."""
        self.check_market()                       # before any click: never on another market
        held = parse_positions(self.seen.bodies.get("/v3/positions/opened") or {})
        self.fills_logged = set()
        for t, _, _ in legs:
            if held.get(t.account_id):
                raise LegFailure(f"{t.account_id} already has a position", [])
        name = lambda t: self.labels.get(t.account_id, t.account_id)
        self.emit("plan", live=self.live, legs=[{
            "account": name(t), "side": t.side.value, "notional": t.notional, "amount": t.amount,
            "ref": t.ref_price, "fail_price": t.fail_price,
            "tp": None if self.kinds.get(t.account_id) is Kind.EVAL else tp, "sl": None} for t, tp, _ in legs])
        clicks: list[float] = []
        stops: list[str] = []
        sent: list[Ticket] = []
        acked: set = set()          # order ids already matched to one of our legs
        for t, tp, sl in legs:
            try:
                retried = False
                while True:
                    t_click = self._send_leg(t, tp, sl)
                    clicks.append(t_click)
                    sent.append(t)
                    self.emit("click", account=name(t), side=t.side.value, t=t_click, **self.leg_info.get(t.account_id, {}))
                    ack = self._order_ack(t_click, t.account_id, t.side, ignore=acked)
                    self.emit("order_ack", account=name(t), ack=ack,
                              traffic=[{k: v for k, v in r.items() if k != "t"} for r in self.traffic_since(t_click - 0.5)])
                    if ack is not None and ack.get("wrong_account"):
                        self._wrong_account(t, ack, sent)
                    if ack is not None and ack["status"] >= 400:
                        raise RuntimeError(f"Vest rejected the order (HTTP {ack['status']})")
                    if ack is not None and ack.get("order_id"):
                        acked.add(ack["order_id"])
                    if ack is None:
                        self._no_ack_evidence(t)
                    if ack is None and len(sent) < len(legs):
                        # order request not recognised: confirm this leg filled before sending the next
                        if not self._collect_fills([t], timeout_s=10.0):
                            late = self._stray(t_click, t.account_id, acked)
                            if late:
                                self._wrong_account(t, late, sent)
                            # Adam, 2026-12-10: the click sent nothing at all (after a claim, twice).
                            # Reload the page and send this first leg once more. Only when nothing
                            # was sent: no order request and no position, and no other leg yet.
                            if not retried and len(sent) == 1 and not self._order_request_sent(t_click):
                                retried = True
                                sent.pop()
                                clicks.pop()
                                self.emit("leg_retry", account=name(t), reason="the click sent no order; page reloaded")
                                self.reload_page()
                                continue
                            raise RuntimeError("no position appeared after the click"
                                               + (" (also after a page reload)" if retried else ""))
                    break
            except WrongAccount:
                raise
            except DryRunStop as e:
                clicks.append(time.time())
                stops.append(str(e))
                self.emit("dry_click", account=name(t), side=t.side.value, t=clicks[-1],
                          **self.leg_info.get(t.account_id, {}))
            except Exception as e:
                filled = self._collect_fills(sent, timeout_s=10.0) if sent else []
                self.emit("error", where="submit_pair", error=str(e),
                          filled=[name(f) for f in filled])
                self._evidence("entry")
                raise LegFailure(f"{name(t)}: {e}", filled, clicked=len(sent)) from e
        gap = clicks[-1] - clicks[0] if len(clicks) > 1 else 0.0
        self.last_gap_s = gap
        self.emit("gap", seconds=round(gap, 3))
        if stops:
            raise DryRunStop("; ".join(stops) + f" (gap between clicks {gap:.2f}s)")
        fills = self._collect_fills(sent, timeout_s=10.0)
        if len(fills) < len(legs):
            got = {f.account_id for f in fills}
            for t, c in zip(sent, clicks):
                late = self._stray(c, t.account_id, acked) if t.account_id not in got else None
                if late:
                    self._wrong_account(t, late, sent, fills=fills)
            self.emit("error", where="fills", error="not every leg filled",
                      filled=[name(f) for f in fills])
            raise LegFailure("not every leg filled", fills)
        return fills

    def _wrong_account(self, t: Ticket, ack: dict, sent: list[Ticket], fills: list[Fill] | None = None):
        """Vest booked this leg's order on another account: stop sending legs and report it. Nothing is
        closed by the bot; the engine alerts Adam and creates the STOP file."""
        actual = ack["wrong_account"]
        intended, booked = self.labels.get(t.account_id, t.account_id), self.labels.get(actual, actual)
        others = [s for s in sent if s.account_id != t.account_id]
        if fills is None:
            fills = self._collect_fills(others, timeout_s=5.0) if others else []
        fills = [f for f in fills if f.account_id != t.account_id]
        self.emit("wrong_account", intended=intended, actual=booked, actual_id=actual, side=t.side.value,
                  notional=t.notional, order_id=ack.get("order_id"), filled=[self.labels.get(f.account_id, f.account_id)
                                                                              for f in fills])
        self._evidence("wrong-account")
        raise WrongAccount(f"order for {intended} ({t.side.value} ${t.notional:,.0f}) was booked on {booked}",
                           intended=t.account_id, actual=actual, filled=fills, clicked=len(sent))

    def close_position(self, account_id: str, show_dialog: bool = False) -> Fill | None:
        """Close this account's NQ position with its own row's Close button on the Positions tab
        (never "Close All": the tab lists every account's positions). The row must be the one for
        this position id, with this account's name and Vest's side for it; it is scrolled into view
        inside the table (2026-12-10 13:05: the row was out of view and the wait timed out). Live:
        click Close; an (unmapped) confirmation is recorded and backed out of, nothing confirmed;
        otherwise Vest's position list must show the position gone. Dry run: stop before the click,
        or with show_dialog open the confirmation only to record it, then back out."""
        positions = (self.seen.bodies.get("/v3/positions/opened") or {}).get("positions") or []
        pid = position_ids({"positions": positions}).get(account_id)
        if not pid:
            return None
        label = self.labels.get(account_id, account_id)
        row_data = next(r for r in positions if str(r.get("positionId") or r.get("id")) == pid)
        self.goto_trade()
        self.select_account(account_id)
        self._show_positions_tab()
        self._require_positions_panel()
        sel = SEL["row_close"].format(pid=pid)
        btn = self.page.locator(sel)
        try:
            btn.wait_for(state="attached", timeout=5_000)
        except Exception:
            self.emit("close_row_dom", account=label, **self._row_dom(pid))
            self._evidence("close-row")
            raise NotMapped(f"no Close button found on {label}'s position row (recorded for mapping)")
        row = self._row_dom(pid)
        self.emit("close_row", account=label, **row)
        want_side = str(row_data.get("side") or "").lower()
        if not re.search(rf"\b{re.escape(label)}(?!\d)", row.get("account_text") or ""):
            raise NotMapped(f"the Close button's row is not {label}'s (row shows {row.get('account_text')!r})")
        if want_side and want_side not in (row.get("side_text") or "").lower():
            raise NotMapped(f"{label}'s row shows side {row.get('side_text')!r}, Vest's data says {want_side}")
        if row.get("dialog_trigger") is not True:
            raise NotMapped(f"{label}'s Close button is no longer a dialog trigger; not clicking it")
        others = {r.get("positionId") or r.get("id") for r in positions} - {pid}
        if not self.live and not show_dialog:
            raise DryRunStop(f"dry run: would click Close on {label}'s row")
        if self.live and not getattr(self.cfg, "auto_close_enabled", False):
            # Adam, 2026-12-10: no Close click until he has seen what it does. Off by default.
            raise NotMapped("automatic closing is off (auto_close_enabled = false)")
        # the sticky header / toasts can cover the row (setsl, 2026-12-08): click the trigger itself
        btn.evaluate("e => { e.scrollIntoView({block: 'center'}); e.click(); }")
        self.page.wait_for_timeout(800)
        dlg = self.page.locator(SEL["dialog"]).last
        if self.page.locator(SEL["dialog"]).count():
            # Vest's close confirmation. Not mapped yet: record it exactly and leave it unanswered.
            text, buttons = self._dialog_text(dlg), self._dialog_buttons(dlg)
            self.emit("close_dialog", account=label, text=text[:600], buttons=buttons)
            self._evidence("close-dialog")
            self.page.keyboard.press("Escape")
            self.page.wait_for_timeout(300)
            if self.page.locator(SEL["dialog"]).count():
                raise NotMapped(f"the close confirmation on {label} did not close after Escape")
            if not self.live:
                raise DryRunStop(f"dry run: opened and closed {label}'s close confirmation; "
                                 f"text {text[:200]!r}, buttons {buttons}")
            raise NotMapped(f"Vest's close confirmation is not mapped yet (recorded: {text[:120]!r}, "
                            f"buttons {buttons}); nothing was confirmed")
        if not self.live:
            raise NotMapped(f"no confirmation opened on {label}: check Vest's position list by hand")
        if not self._position_gone(account_id, pid):
            raise NotMapped(f"clicked Close on {label} but Vest still shows the position")
        now_ids = {r.get("positionId") or r.get("id")
                   for r in (self.seen.bodies.get("/v3/positions/opened") or {}).get("positions") or []}
        self.emit("closed", account=label, position=pid, others_gone=sorted(others - now_ids))
        return None

    CLOSE_ALL = 'button[data-slot="dialog-trigger"]:text-is("Close All")'

    def close_all(self, reason: str, show_dialog: bool = False) -> set[str]:
        """Flat windows only (Adam, 2026-12-10: "if we're closing due to EOD Friday or pre-news,
        closing all would be fine"): the Positions tab's Close All, which closes every account's
        positions. Records every position Vest lists first. Live, and only with auto_close_enabled:
        click it; a confirmation is recorded and backed out of (not mapped yet), nothing confirmed.
        Returns the accounts Vest still shows with an NQ position afterwards (all of them if
        nothing was clicked). Dry run: stops before the click, or with show_dialog opens the
        confirmation only to record it."""
        positions = (self.seen.bodies.get("/v3/positions/opened") or {}).get("positions") or []
        listed = [{"account": self.labels.get(str(r.get("accountId")), str(r.get("accountId"))),
                   "symbol": r.get("symbol"), "side": r.get("side"), "quantity": r.get("quantity"),
                   "position": r.get("positionId") or r.get("id")} for r in positions]
        self.emit("close_all_plan", reason=reason, positions=listed)
        before = set(position_ids({"positions": positions}))
        if not positions:
            return set()
        self.goto_trade()
        self._show_positions_tab()
        btn = self.page.locator(self.CLOSE_ALL)
        if btn.count() != 1:
            self._evidence("close-all")
            raise NotMapped(f"found {btn.count()} 'Close All' buttons on the Positions tab, expected 1")
        if not self.live and not show_dialog:
            raise DryRunStop(f"dry run: would click Close All, closing {len(listed)} position(s): "
                             + ", ".join(f"{x['account']} {x['side']}" for x in listed))
        if self.live and not getattr(self.cfg, "auto_close_enabled", False):
            raise NotMapped("automatic closing is off (auto_close_enabled = false)")
        btn.evaluate("e => { e.scrollIntoView({block: 'center'}); e.click(); }")
        self.page.wait_for_timeout(800)
        dlg = self.page.locator(SEL["dialog"]).last
        if self.page.locator(SEL["dialog"]).count():
            text, buttons = self._dialog_text(dlg), self._dialog_buttons(dlg)
            self.emit("close_all_dialog", text=text[:600], buttons=buttons)
            self._evidence("close-all-dialog")
            self.page.keyboard.press("Escape")
            self.page.wait_for_timeout(300)
            if self.page.locator(SEL["dialog"]).count():
                raise NotMapped("the Close All confirmation did not close after Escape")
            if not self.live:
                raise DryRunStop(f"dry run: opened and closed the Close All confirmation; text "
                                 f"{text[:200]!r}, buttons {buttons}")
            raise NotMapped(f"Vest's Close All confirmation is not mapped yet (recorded: {text[:120]!r}, "
                            f"buttons {buttons}); nothing was confirmed")
        if not self.live:
            raise NotMapped("no confirmation opened: check Vest's position list by hand")
        deadline, left = time.time() + 20, before
        while time.time() < deadline:
            self.seen.at.pop("/v3/positions/opened", None)
            try:
                self.refresh_data()
            except Exception:
                pass
            left = set(position_ids(self.seen.bodies.get("/v3/positions/opened") or {}))
            if not left:
                break
            self.page.wait_for_timeout(1_000)
        self.emit("close_all_done", closed=sorted(self.labels.get(a, a) for a in before - left),
                  still_open=sorted(self.labels.get(a, a) for a in left))
        return left

    def _position_gone(self, account_id: str, pid: str, timeout_s: float = 15.0) -> bool:
        """Vest's own data, not the page: the position is no longer in /v3/positions/opened."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            self.seen.at.pop("/v3/positions/opened", None)
            try:
                self.refresh_data()
            except Exception:
                pass
            if position_ids(self.seen.bodies.get("/v3/positions/opened") or {}).get(account_id) != pid:
                return True
            self.page.wait_for_timeout(1_000)
        return False

    ROW_DOM_JS = r"""pid => {
        const hits = [...document.querySelectorAll('[data-testid]')].filter(e => e.getAttribute('data-testid').includes(pid));
        const row = hits.length ? (hits[0].closest('tr') || hits[0].parentElement) : null;
        const els = row ? [...row.querySelectorAll('[data-testid], button')] : hits;
        const txt = e => e ? (e.innerText || '').replace(/\s+/g, ' ').trim() : null;
        const close = document.querySelector('[data-testid="position-close-' + pid + '"]');
        return {found: hits.length,
                account_text: row && row.querySelector('td') ? txt(row.querySelector('td')) : null,
                side_text: txt(document.querySelector('[data-testid="position-side-' + pid + '"]')),
                market_text: txt(document.querySelector('[data-testid="position-symbol-' + pid + '"]')),
                dialog_trigger: !!close && close.getAttribute('aria-haspopup') === 'dialog',
                testids: els.map(e => (e.getAttribute('data-testid') || '').replace(pid, '{pid}')).filter(Boolean),
                buttons: els.filter(e => e.tagName === 'BUTTON').map(e => [(e.innerText || e.getAttribute('aria-label') || '').trim().slice(0, 40),
                         (e.getAttribute('data-testid') || '').replace(pid, '{pid}')])};
    }"""

    def _row_dom(self, pid: str) -> dict:
        try:
            return self.page.evaluate(self.ROW_DOM_JS, pid)
        except Exception as e:
            return {"error": str(e)[:200]}

    def _show_positions_tab(self, timeout_s: float = 5.0) -> None:
        """Make the account panel's Positions tab the selected one, without a pointer click.
        2026-12-08 17:56 UTC: a Vest notification toast covered the tab and three pointer clicks
        each timed out after 30 s, so three breakeven stops were never set. Already selected: nothing
        to do. Otherwise a Radix tab selects on mousedown, so dispatch that on the tab itself."""
        tab = self.page.locator(SEL["tab_positions"])
        tab.wait_for(timeout=timeout_s * 1000)
        if tab.get_attribute("aria-selected") == "true":
            return
        tab.evaluate("""e => { for (const t of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'])
            e.dispatchEvent(new MouseEvent(t, {bubbles: true, cancelable: true, button: 0})); e.focus(); }""")
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if tab.get_attribute("aria-selected") == "true":
                return
            self.page.wait_for_timeout(200)
        raise NotMapped("the Positions tab did not open")

    PANEL_JS = """() => { const th = document.querySelector('[data-testid=th-tpsl]');
        if (!th) return null;
        for (let e = th.closest('table'); e && e !== document.body; e = e.parentElement) {
            if (/(auto|scroll)/.test(getComputedStyle(e).overflowY)) return e.clientHeight; }
        return null; }"""
    MIN_PANEL_PX = 40

    def _check_panel(self) -> None:
        """Once a minute: tell Adam (once) if the Positions panel is collapsed; again after it was fixed."""
        now = time.time()
        if now - getattr(self, "_panel_checked", 0.0) < 60:
            return
        self._panel_checked = now
        h = self.positions_panel_px()
        bad = h is not None and h < self.MIN_PANEL_PX
        if bad and not getattr(self, "_panel_alerted", False):
            self.notices.append("ACTION NEEDED: " + PANEL_COLLAPSED + ".")
            self.emit("positions_panel", px=h)
        if not bad and getattr(self, "_panel_alerted", False):
            self.notices.append("Vest's Positions panel shows rows again; safety stops can be set.")
        self._panel_alerted = bad

    def positions_panel_px(self) -> float | None:
        """Height of the Positions table's scroll area. Vest only draws the rows it can show:
        2026-12-11 the panel had been squeezed to ~0 px, no row existed, and every safety stop failed."""
        try:
            v = self.page.evaluate(self.PANEL_JS)
            return float(v) if v is not None else None
        except Exception:
            return None

    def _require_positions_panel(self) -> None:
        h = self.positions_panel_px()
        if h is not None and h < self.MIN_PANEL_PX:
            self._evidence("positions-panel")
            raise NotMapped(PANEL_COLLAPSED)

    def set_position_sl(self, account_id: str, price: float) -> dict:
        """Add a stop-loss at `price` to the account's open NQ position, keeping its take-profit:
        the positions row's "Edit NAS100-PERP TP/SL" dialog (mapped 2026-12-08), Stop Losses #1 in
        Price mode at 100% closing size, then "Apply Changes". Dry run: everything up to that button,
        then DryRunStop. Live: Vest's /v3/positions/opened must then show the stop on that position."""
        pid = position_ids(self.seen.bodies.get("/v3/positions/opened") or {}).get(account_id)
        if not pid:
            raise NotMapped(f"no open position on {self.labels.get(account_id, account_id)}")
        label = self.labels.get(account_id, account_id)
        price = round(price / NQ_TICK) * NQ_TICK
        self.goto_trade()
        self.select_account(account_id)
        self._show_positions_tab()
        self._require_positions_panel()
        opener = self.page.locator(SEL["row_tpsl_edit"].format(pid=pid))
        opener.wait_for(timeout=5_000)
        # The table's sticky header sits over the row's icon, so a pointer click lands on the header
        # (2026-12-08 dry run): dispatch the click on the trigger itself. It only opens the editor.
        opener.evaluate("e => e.click()")
        dlg = self.page.locator(SEL["dialog"]).last
        try:
            dlg.wait_for(timeout=5_000)
            self.page.wait_for_timeout(300)
            text = self._dialog_text(dlg)
            self.emit("sl_dialog", account=label, text=text[:400], buttons=self._dialog_buttons(dlg))
            if "TP/SL" not in text or dlg.locator(f'[data-testid="position-entry-{pid}"]').count() != 1:
                raise NotMapped(f"the TP/SL editor that opened is not for {label}'s position")
            unit = dlg.locator(SEL["edit_sl_unit"])
            if unit.count() != 1 or " ".join(unit.inner_text().split()) != "Price":
                raise NotMapped(f"Stop Loss is not in Price mode on {label}")
            qty = dlg.locator(SEL["edit_sl_qty"])
            if qty.count() == 1 and _f(qty.input_value()) != 100.0:
                raise NotMapped(f"Stop Loss closing size is {qty.input_value()!r}%, not 100%, on {label}")
            sl_box, tp_box = dlg.locator(SEL["edit_sl"]), dlg.locator(SEL["edit_tp"])
            if sl_box.count() != 1:
                raise NotMapped(f"no Stop Loss box in the TP/SL editor on {label}")
            tp_before = tp_box.input_value() if tp_box.count() == 1 else None
            sl_box.focus()                     # no pointer click: a toast may cover the box
            sl_box.press(SELECT_ALL)
            sl_box.press("Backspace")
            sl_box.press_sequentially(f"{price:.2f}", delay=20)        # digits only, never Enter
            self.page.wait_for_timeout(300)
            typed = _f(sl_box.input_value().replace(",", ""))
            if typed is None or abs(typed - price) > NQ_TICK / 2:
                raise NotMapped(f"Stop Loss box on {label} shows {typed!r}, expected {price:.2f}")
            if tp_box.count() == 1 and tp_box.input_value() != tp_before:
                raise NotMapped(f"take-profit changed while setting the stop on {label}")
            btn = dlg.locator(SEL["edit_submit"])
            try:
                self.page.screenshot(path=os.path.join(getattr(self.cfg, "log_dir", "logs") or "logs",
                                                       f"setsl-{re.sub(r'[^A-Za-z0-9]+', '_', label)}.png"))
            except Exception:
                pass
            if not self.live:
                self.emit("dry_click", what=f"Apply Changes: stop {price:.2f} on {label}")
                raise DryRunStop(f"dry run: would click 'Apply Changes' to set the stop {price:,.2f} on {label}")
            if not (btn.count() == 1 and btn.is_visible() and btn.is_enabled()):
                raise NotMapped(f"'Apply Changes' not clickable on {label}")
            btn.evaluate("e => e.click()")
            self._wait_dialog_gone(dlg, "TP/SL editor", timeout_s=10)
        finally:
            if self.page.locator(SEL["dialog"]).count():
                self.page.keyboard.press("Escape")
                self.page.wait_for_timeout(300)
        # live: Vest must now show the stop on that position
        deadline = time.time() + 15
        while time.time() < deadline:
            self.seen.at.pop("/v3/positions/opened", None)
            self.refresh_data()
            for r in (self.seen.bodies.get("/v3/positions/opened") or {}).get("positions") or []:
                if str(r.get("accountId")) == account_id and str(r.get("positionId") or r.get("id")) == pid:
                    sls = [_f(x.get("triggerPrice")) for x in r.get("stopLosses") or []]
                    if any(x is not None and abs(x - price) <= NQ_TICK for x in sls):
                        info = {"account": label, "position": pid, "sl": price,
                                "tp": [_f(x.get("triggerPrice")) for x in r.get("takeProfits") or []]}
                        self.emit("sl_set", **info)
                        return info
            self.page.wait_for_timeout(1_000)
        raise NotMapped(f"Vest does not show the stop {price:,.2f} on {label} after saving")

    def claim(self, account_id: str, force_dialog: bool = False) -> float:
        """Adam's flow on /portfolio: read Available Payout; if worth claiming, open Claim Profit,
        set the % to 100, check Amount == Available to Claim, click the dialog's Claim Profit.
        That last click goes through the guard (DryRunStop unless live). force_dialog=True (dry
        run only) walks the dialog even at $0 payout, up to the guarded submit."""
        if force_dialog and self.live:
            raise ValueError("force_dialog is for dry runs only")
        self.goto_trade()
        self.select_account(account_id)
        label = self.labels.get(account_id, account_id)
        self.page.goto(PORTFOLIO_URL, wait_until="domcontentloaded")
        try:
            self.page.locator(SEL["claim_open"]).wait_for(timeout=20_000)
            self.page.wait_for_timeout(1_000)
            if not re.search(rf"\b{re.escape(label)}(?!\d)", self.active_label()):
                raise RuntimeError(f"portfolio shows {self.active_label()!r}, expected {label}")
            payout = money(self.page.get_by_text("Available Payout", exact=True)
                           .locator("xpath=..").inner_text().replace("Available Payout", ""))
            minimum = getattr(self.cfg, "claim_min_usd", 1.0)
            if payout < minimum and not force_dialog:
                return 0.0
            self._guarded_click(SEL["claim_open"], f"open Claim Profit on {label}")
            self.page.locator(SEL["dialog"]).first.wait_for(timeout=5_000)
            self.page.wait_for_timeout(500)
            avail = money(self.page.locator(SEL["claim_available"]).inner_text())
            pct = self.page.locator(SEL["claim_pct"])
            if pct.is_enabled():
                pct.click()
                pct.press(SELECT_ALL)
                pct.press("Backspace")
                pct.press_sequentially("100", delay=30)       # digits only, never Enter
                self.page.wait_for_timeout(500)
                amount = _f(self.page.locator(SEL["claim_amount"]).input_value().replace(",", ""), 0.0)
                if abs(amount - avail) > 0.01:
                    raise NotMapped(f"claim Amount {amount} != Available to Claim {avail}")
            elif not force_dialog:
                raise NotMapped("claim % input is disabled")
            self._guarded_click(SEL["claim_submit"], f"Claim Profit ${avail:,.2f} on {label}")
            # live only from here
            self.page.locator(SEL["dialog"]).first.wait_for(state="detached", timeout=15_000)
            return avail
        finally:
            if self.page.locator(SEL["dialog"]).count():
                self.page.keyboard.press("Escape")
                self.page.wait_for_timeout(500)
            if self.page.locator(SEL["dialog"]).count():
                self.page.locator(SEL["dialog_close"]).first.click()
            self.page.goto(self.trade_url, wait_until="domcontentloaded")
            self.page.locator(SEL["size"]).wait_for(timeout=20_000)


def dump(obj) -> str:
    return json.dumps(obj, indent=2, default=str)
