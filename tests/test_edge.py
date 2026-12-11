"""Edge adapter: parsing Vest's JSON and form text, and the click guard (no browser needed)."""
import pytest

from vestbot.config import Config
from vestbot.edge import (DryRunStop, EdgeVenue, SEL, money, parse_accounts, parse_fail_prices,
                          parse_positions, position_ids)
from vestbot.models import Kind, Side

POS = {"positions": [
    {"accountId": "acc-74", "positionId": "pid-1", "symbol": "NDX-USD-PERP", "side": "long",
     "quantity": "2.0264", "openPrice": "27371.25", "leverage": "50",
     "stopLosses": [{"triggerPrice": "27222", "status": "awaiting"}], "takeProfits": [{"triggerPrice": "27523"}]},
    {"accountId": "acc-71", "positionId": "pid-2", "symbol": "NDX-USD-PERP", "side": "short",
     "quantity": "2.0264", "openPrice": "27369.5", "stopLosses": [], "takeProfits": []},
    {"accountId": "acc-9", "positionId": "pid-3", "symbol": "NVDA-USD-PERP", "side": "long",
     "quantity": "10", "openPrice": "150"},
]}


def test_parse_positions_keeps_only_nq():
    p = parse_positions(POS)
    assert set(p) == {"acc-74", "acc-71"}
    assert p["acc-74"].side is Side.LONG and p["acc-74"].tp == 27523 and p["acc-74"].sl == 27222
    assert p["acc-74"].notional == pytest.approx(2.0264 * 27371.25)
    assert p["acc-71"].side is Side.SHORT and p["acc-71"].sl is None
    assert position_ids(POS) == {"acc-74": "pid-1", "acc-71": "pid-2"}


def test_parse_accounts_floor_and_kind():
    cap = [{"account_id": "acc-74", "initial_capital": "5000", "max_drawdown_pct": "0.06",
            "max_drawdown_limit": "4700", "stage": "funded"},
           {"account_id": "acc-e", "initial_capital": "5000", "max_drawdown_limit": "4700",
            "target_equity": "5500", "stage": "evaluation"}]
    accts = {a.id: a for a in parse_accounts(cap, parse_positions(POS), {"acc-74": 5038.75})}
    assert accts["acc-74"].kind is Kind.FUNDED and accts["acc-74"].floor == 4700
    assert accts["acc-74"].balance == 5038.75 and accts["acc-74"].position is not None
    assert accts["acc-e"].kind is Kind.EVAL and accts["acc-e"].target == 5500


def test_fail_price_text():
    assert parse_fail_prices("Fail Price Long N/A / Short N/A") == (None, None)
    assert parse_fail_prices("Order Value $37,500.00\nFail Price\nLong $27,223.95\nShort $27,560.10") == (27223.95, 27560.10)
    assert money("-$58.01") == -58.01


class _Loc:
    def __init__(self, page, sel):
        self.page, self.sel = page, sel

    def click(self, **kw):
        self.page.clicked.append(self.sel)

    def is_visible(self):
        return True

    def is_enabled(self):
        return True


class _Page:
    def __init__(self):
        self.clicked = []

    def on(self, *a):
        pass

    def locator(self, sel):
        return _Loc(self, sel)


def test_guard_blocks_trading_clicks_unless_live():
    page = _Page()
    v = EdgeVenue(page, live=True, cfg=Config())          # config says live_trading = false
    assert not v.live
    for sel in (SEL["submit_long"], SEL["submit_short"], SEL["row_close"].format(pid="x")):
        with pytest.raises(DryRunStop):
            v._guarded_click(sel, "test")
    assert page.clicked == []


def test_guard_never_clicks_logout_or_leverage():
    v = EdgeVenue(_Page(), live=True, cfg=Config(live_trading=True))
    assert v.live
    for sel in ('[data-testid="leverage-button"]', "text=Log Out", '[data-testid="personal-risk-controls-open-x"]'):
        with pytest.raises(PermissionError):
            v._guarded_click(sel, "test")


def test_size_typing_rejects_anything_but_digits():
    v = EdgeVenue(_Page(), cfg=Config())
    with pytest.raises(AssertionError):
        v._type_size("100\n")


def test_round_brackets_snaps_toward_entry():
    from vestbot.edge import round_brackets
    assert round_brackets(27602.28, 27163.89) == (27602.25, 27164.0)    # long
    assert round_brackets(27165.29, 27603.90) == (27165.5, 27603.75)    # short
    assert round_brackets(27602.25, 27164.0) == (27602.25, 27164.0)     # already on tick


def test_usd_brackets_from_engine_prices():
    from vestbot.edge import usd_brackets
    # Adam's example: $62,359.61 order, TP $310 / SL $300 at a reference of 27,406
    ref, n = 27406.0, 62359.61
    tp_usd, sl_usd = usd_brackets(n, ref, ref * (1 + 310 / n), ref * (1 - 300 / n))
    assert tp_usd == pytest.approx(310.00, abs=0.01) and sl_usd == pytest.approx(300.00, abs=0.01)
    # SL is rounded down to the cent, TP to the nearest cent; short side uses the same distances
    tp_usd, sl_usd = usd_brackets(37500, 27400, 27400 * (1 - 0.0123456), 27400 * (1 + 0.0071119))
    assert tp_usd == 462.96 and sl_usd == 266.69
    assert usd_brackets(10000, 100, 101, 99) == (100.0, 100.0)


def test_usd_fill_price_lines():
    from vestbot.edge import parse_usd_fill_prices
    form = """At Price In $ In % Take Profit 310 Profit $
    Long Fill Price: $27,540.00 (+24.60%) Short Fill Price: $27,270.25 (+24.60%)
    Stop Loss 300 Loss $ Long Fill Price: $27,274.75 (-23.78%) Short Fill Price: $27,535.50 (-23.78%)
    Execute as limit order Est. Slippage $1.44 / $1.44 Order Value $63,026.02
    Fail Price Long $27,274.55 Short $27,535.44"""
    f = parse_usd_fill_prices(form)
    assert f == {"tp": (27540.0, 27270.25), "sl": (27274.75, 27535.5)}
    assert parse_fail_prices(form) == (27274.55, 27535.44)
    # Adam's example: long SL fill is inside (>= Fail) but Vest's 0.25 tick puts the short's SL
    # fill 6 cents outside (27535.50 > 27535.44); _set_brackets tightens by one tick in that case
    assert f["sl"][0] >= 27274.55 and f["sl"][1] > 27535.44
    assert parse_usd_fill_prices("Take Profit $ Stop Loss $ Execute as limit order") == {
        "tp": (None, None), "sl": (None, None)}


def test_guard_claim_controls():
    from vestbot.edge import SEL as S
    page = _Page()
    v = EdgeVenue(page, cfg=Config())                       # dry run
    v._guarded_click(S["claim_open"], "open")               # opening the dialog is allowed
    with pytest.raises(DryRunStop):
        v._guarded_click(S["claim_submit"], "claim")        # the money-moving button is not
    assert page.clicked == [S["claim_open"]]
    for sel in ('[data-testid="withdraw-confirm"]', 'button:has-text("Withdraw")'):
        with pytest.raises(PermissionError):                # other withdraw controls stay blocked
            EdgeVenue(_Page(), live=True, cfg=Config(live_trading=True))._guarded_click(sel, "x")


# ---- passive capture of the order request (no behaviour change) -------------------------------
from vestbot.edge import _Seen, _keys, redact_path, ws_frame_summary


def test_redact_path_masks_ids_and_drops_query():
    url = ("https://api-gateway.hz.vestmarkets.com/v3/accounts/22222222-2222-5222-8222-222222222222"
           "/orders/1700000000000?token=secret")
    assert redact_path(url) == "api-gateway.hz.vestmarkets.com/v3/accounts/<id>/orders/<n>"


def test_keys_never_values():
    body = '{"symbol": "NDX-USD-PERP", "size": "1.3638", "signature": "0xdeadbeef", "params": {"accountId": "x"}}'
    k = _keys(body)
    assert k == ["params", "signature", "size", "symbol", "params.accountId"]
    assert "0xdeadbeef" not in str(k) and "1.3638" not in str(k)
    assert _keys("not json") == ["<non-json>"] and _keys(None) is None


def test_ws_frames_skip_subscriptions():
    assert ws_frame_summary("wss://ws.hz.vestmarkets.com/ws/private", '{"method": "SUBSCRIBE", "params": ["x"]}') is None
    rec = ws_frame_summary("wss://ws.hz.vestmarkets.com/ws/private?token=t",
                           '{"method": "ORDER", "params": {"side": "long", "qty": "1"}, "id": 1}')
    assert rec == {"ws": "ws.hz.vestmarkets.com/ws/private", "method": "ORDER",
                   "keys": ["id", "method", "params", "params.qty", "params.side"]}


class _Req:
    def __init__(self, method, body):
        self.method, self.post_data = method, body


class _Resp:
    def __init__(self, url, method, status=200, body=None, text='{"ok": true}'):
        self.url, self.status, self.request, self._text = url, status, _Req(method, body), text

    def text(self):
        return self._text

    def json(self):
        import json
        return json.loads(self._text)


def test_non_get_requests_are_recorded_but_not_gets():
    s = _Seen()
    s.on_response(_Resp("https://api-gateway.hz.vestmarkets.com/v3/positions/opened", "GET",
                        text='{"positions": []}'))
    s.on_response(_Resp("https://api-gateway.hz.vestmarkets.com/v3/trade?x=1", "POST",
                        body='{"symbol": "NDX-USD-PERP", "side": "long"}'))
    s.on_response(_Resp("https://example.com/collect", "POST", body="{}"))
    assert [(r["method"], r["path"], r["req_keys"], r["resp_keys"]) for r in s.traffic] == [
        ("POST", "api-gateway.hz.vestmarkets.com/v3/trade", ["side", "symbol"], ["ok"])]
    assert s.posts == []          # not the order endpoint


def test_unknown_account_rereads_the_switcher_then_reloads_once_then_raises():
    """A new account missing from the switcher: re-read it, then reload the page (the switcher keeps
    the list it loaded with) and read again; at most once a minute per account."""
    from vestbot.edge import UnknownAccount
    from vestbot.venue import AccountUnavailable

    class _P(_Page):
        reloads = 0

        def reload(self, **kw):
            _P.reloads += 1

        def locator(self, sel):
            loc = _Loc(self, sel)
            loc.wait_for = lambda **kw: None
            return loc

    v = EdgeVenue(_P(), cfg=Config())
    v.handle_dialogs = lambda: False
    v.labels = {"a": "Account 77"}
    reads = []

    def names():
        reads.append(1)
        return {"a": "Account 77"} if len(reads) <= 2 else {"a": "Account 77", "new": "Account 83"}

    v.account_names = names
    with pytest.raises(UnknownAccount) as e:
        v.select_account("ghost")
    assert isinstance(e.value, AccountUnavailable) and e.value.account_id == "ghost"
    assert len(reads) == 2 and _P.reloads == 1
    with pytest.raises(UnknownAccount):
        v.select_account("ghost")                # within a minute: no second re-read
    assert len(reads) == 2 and _P.reloads == 1
    v.active_label = lambda: "83 Account 83 Evaluation"
    v.select_account("new")                      # appears on re-read; already active -> no clicks
    assert v.labels["new"] == "Account 83" and len(reads) == 3 and _P.reloads == 1


# ---- order acknowledgement: POST /v3/positions/open (redacted from the 2026-12-03 live pair) ----
from vestbot.edge import ORDER_PATH, match_ack, order_post

ORDER_REQ = ('{"leverage": "50", "orderType": "MARKET", "quantity": "1.3631", "side": "long", '
             '"stopLosses": [], "symbol": "NDX-USD-PERP", "takeProfits": [], "timeInForce": "IOC"}')
ORDER_RESP = ('{"accountId": "acc-85", "commandId": "cmd-1", "orderId": "ord-1", "positionId": "pos-1", '
              '"stopLossIds": [], "takeProfitIds": []}')


def test_order_post_is_recorded_from_the_real_request_and_response():
    s = _Seen()
    s.on_response(_Resp("https://api-gateway.hz.vestmarkets.com" + ORDER_PATH, "POST",
                        body=ORDER_REQ, text=ORDER_RESP))
    [p] = s.posts
    assert (p["status"], p["account"], p["side"], p["symbol"], p["order_id"]) == \
        (200, "acc-85", "long", "NDX-USD-PERP", "ord-1")


def test_ack_must_match_account_and_side():
    ok = order_post(10.0, 200, ORDER_REQ, ORDER_RESP)
    assert match_ack([ok], 9.0, "acc-85", Side.LONG) is ok
    assert match_ack([ok], 9.0, "acc-86", Side.LONG) is None       # another account's order
    assert match_ack([ok], 9.0, "acc-85", Side.SHORT) is None      # wrong side
    assert match_ack([ok], 10.5, "acc-85", Side.LONG) is None      # before our click
    other = order_post(10.0, 200, ORDER_REQ.replace("NDX-USD-PERP", "BTC-PERP"), ORDER_RESP)
    assert match_ack([other], 9.0, "acc-85", Side.LONG) is None    # another market
    rejected = order_post(10.0, 400, ORDER_REQ, '{"code": 1001, "msg": "insufficient margin"}')
    assert match_ack([rejected], 9.0, "acc-85", Side.LONG) is rejected


def test_no_ack_keeps_the_fill_wait_fallback(monkeypatch):
    """No matching ack -> submit_pair still confirms leg 1's position before sending leg 2."""
    from vestbot.venue import Ticket
    v = EdgeVenue(_Page(), live=True, cfg=Config(live_trading=True))
    v.labels = {"a": "Account 85", "b": "Account 86"}
    calls = []
    v._send_leg = lambda t, tp, sl: calls.append(("send", t.account_id)) or 100.0
    v._order_ack = lambda since, aid, side, timeout_s=3.0, **kw: None
    v._collect_fills = lambda ts, timeout_s=10.0: calls.append(("wait_fill", [t.account_id for t in ts])) or [
        object() for _ in ts]
    legs = [(Ticket("a", Side.LONG, 37500, 27511, 27290), 0, 0), (Ticket("b", Side.SHORT, 37500, 27510, 27730), 0, 0)]
    v.submit_pair(legs)
    assert calls[:3] == [("send", "a"), ("wait_fill", ["a"]), ("send", "b")]


def test_matching_ack_sends_leg_two_without_waiting_for_the_fill():
    from vestbot.venue import Ticket
    v = EdgeVenue(_Page(), live=True, cfg=Config(live_trading=True))
    v.labels = {"a": "Account 85", "b": "Account 86"}
    calls = []
    v._send_leg = lambda t, tp, sl: calls.append(("send", t.account_id)) or 100.0
    v._order_ack = lambda since, aid, side, timeout_s=3.0, **kw: {"status": 200, "dt": 0.7, "order_id": "x"}
    v._collect_fills = lambda ts, timeout_s=10.0: calls.append(("wait_fill", [t.account_id for t in ts])) or [
        object() for _ in ts]
    legs = [(Ticket("a", Side.LONG, 37500, 27511, 27290), 0, 0), (Ticket("b", Side.SHORT, 37500, 27510, 27730), 0, 0)]
    v.submit_pair(legs)
    assert calls == [("send", "a"), ("send", "b"), ("wait_fill", ["a", "b"])]


def test_response_callback_ignores_cancelled_body_reads_on_shutdown():
    """2026-12-08: Ctrl+C printed CancelledError tracebacks from resp.json()/resp.text()."""
    import asyncio
    from vestbot.edge import _Seen

    class _Req:
        method, post_data = "GET", None

    class _Resp:
        url, status, request = "https://api-gateway.hz.vestmarkets.com/v3/positions/opened", 200, _Req()

        def json(self):
            raise asyncio.CancelledError()

        text = json

    seen = _Seen()
    seen.on_response(_Resp())                 # no exception escapes
    assert "/v3/positions/opened" not in seen.bodies


def test_response_callback_does_nothing_once_closing():
    from vestbot.edge import _Seen

    class _Resp:
        url = "https://api-gateway.hz.vestmarkets.com/v3/positions/opened"

        @property
        def request(self):
            raise AssertionError("touched the response while closing")

    seen = _Seen()
    seen.closing = True
    seen.on_response(_Resp())


def _retry_venue(traffic_after_click):
    from vestbot.venue import Ticket
    v = EdgeVenue(_Page(), live=True, cfg=Config(live_trading=True))
    v.labels = {"a": "Account 226", "b": "Account 237"}
    calls, n = [], [0]

    def send(t, tp, sl):
        n[0] += 1
        calls.append(("send", t.account_id))
        v.seen.traffic.append({"t": 100.0 * n[0], "kind": "http", "path": traffic_after_click(n[0])})
        return 100.0 * n[0]
    v._send_leg = send
    v._order_ack = lambda since, aid, side, timeout_s=3.0, **kw: None
    v._no_ack_evidence = lambda t: None
    v._evidence = lambda what: None
    v._stray = lambda *a, **k: None
    v.reload_page = lambda: calls.append(("reload",))
    v._collect_fills = lambda ts, timeout_s=10.0: calls.append(("wait_fill", [t.account_id for t in ts])) or (
        [object() for _ in ts] if n[0] >= 2 else [])
    legs = [(Ticket("a", Side.LONG, 37500, 27511, 27290), 0, 0), (Ticket("b", Side.SHORT, 37500, 27510, 27730), 0, 0)]
    return v, calls, legs


def test_a_click_that_sent_nothing_is_retried_once_after_a_reload():
    # 2026-12-10 23:19: only Vest's analytics went out after the Buy click on Account 226
    v, calls, legs = _retry_venue(lambda i: "next.vestmarkets.com/mtx/s/")
    v.submit_pair(legs)
    assert calls[:5] == [("send", "a"), ("wait_fill", ["a"]), ("reload",), ("send", "a"), ("wait_fill", ["a"])]


def test_no_retry_when_any_request_went_out():
    from vestbot.venue import LegFailure
    v, calls, legs = _retry_venue(lambda i: "api-gateway.hz.vestmarkets.com/v3/positions/open")
    with pytest.raises(LegFailure):
        v.submit_pair(legs)
    assert ("reload",) not in calls and calls.count(("send", "a")) == 1


def test_late_background_traffic_does_not_block_the_retry():
    # 2026-12-10 23:37: page polling after the click counted as "something was sent"
    v, calls, legs = _retry_venue(lambda i: "next.vestmarkets.com/mtx/s/")
    orig = v._collect_fills

    def fills(ts, timeout_s=10.0):
        v.seen.traffic.append({"t": 100.0 * len(calls) + 9, "kind": "http", "path": "api-gateway.hz.vestmarkets.com/v3/user-state/preferences"})
        return orig(ts, timeout_s)
    v._collect_fills = fills
    v.submit_pair(legs)
    assert ("reload",) in calls


def test_a_new_version_toast_reloads_the_page_before_the_pair():
    v = EdgeVenue(_Page(), live=True, cfg=Config(live_trading=True))
    v.page.evaluate = lambda js, *a: "new version" in js
    reloads = []
    v.reload_page = lambda: reloads.append(1)
    v.select_account = lambda aid: (_ for _ in ()).throw(RuntimeError("stop here"))
    with pytest.raises(RuntimeError, match="stop here"):
        v.prepare("a", Side.LONG, 37500)
    assert reloads == [1]


def test_a_collapsed_positions_panel_is_reported_not_retried_blindly():
    # 2026-12-11 08:17-10:18: the panel was 0 px high, Vest drew no rows, five safety stops failed
    from vestbot.edge import NotMapped, PANEL_COLLAPSED
    v = EdgeVenue(_Page(), live=True, cfg=Config(live_trading=True))
    v._evidence = lambda what: None
    v.page.evaluate = lambda js, *a: 0
    with pytest.raises(NotMapped, match="collapsed"):
        v._require_positions_panel()
    v._check_panel()
    assert len(v.notices) == 1 and PANEL_COLLAPSED in v.notices[0]
    v._panel_checked = 0
    v._check_panel()
    assert len(v.notices) == 1                      # told once
    v.page.evaluate = lambda js, *a: 180
    v._panel_checked = 0
    v._check_panel()
    v._require_positions_panel()                    # fine now
    assert "shows rows again" in v.notices[-1]
