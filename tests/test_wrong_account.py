"""Orders booked on another account than the bot selected (2026-12-03 14:55: meant for Account 81,
Vest opened it on Account 86), and the pre-click check on Vest's own selected-account record."""
import json
import os
import tempfile
from datetime import date

import pytest

from vestbot.config import Config
from vestbot.edge import (SIZE_TOL, EdgeVenue, NotMapped, _Seen, find_key, last_used_account, order_post,
                          stray_post)
from vestbot.engine import Engine
from vestbot.ledger import Ledger
from vestbot.models import Side
from vestbot.schedule import Calendar
from vestbot.sim import SimVenue
from vestbot.venue import Ticket, WrongAccount


class _Req:
    def __init__(self, method, body):
        self.method, self.post_data = method, body


class _Resp:
    def __init__(self, url, method, body=None, text="{}", status=200):
        self.url, self.status, self.request, self._text = url, status, _Req(method, body), text

    def text(self):
        return self._text

    def json(self):
        return json.loads(self._text)


class _Page:
    def on(self, *a):
        pass

    def wait_for_timeout(self, ms):
        pass

    def screenshot(self, **kw):
        pass


PREFS = "https://api-gateway.hz.vestmarkets.com/v3/user-state/preferences"
REQ = '{"leverage": "50", "orderType": "MARKET", "quantity": "1.36", "side": "long", "stopLosses": [], ' \
      '"symbol": "NDX-USD-PERP", "takeProfits": [], "timeInForce": "IOC"}'


def _resp(account, order="ord-1"):
    return json.dumps({"accountId": account, "commandId": "c", "orderId": order, "positionId": "p"})


# ---- Vest's record of the selected account ------------------------------------------------
def test_last_used_account_from_the_preferences_patch_and_the_user_state_get():
    assert last_used_account('{"lastUsedAccountId": "acc-81"}', None) == "acc-81"
    assert last_used_account(None, {"preferences": {"theme": "light", "lastUsedAccountId": "acc-86"}}) == "acc-86"
    assert last_used_account("not json", {"x": 1}) is None
    assert find_key([{"a": {"lastUsedAccountId": "z"}}], "lastUsedAccountId") == "z"


def test_seen_records_the_selected_account():
    s = _Seen()
    s.on_response(_Resp(PREFS, "PATCH", body='{"lastUsedAccountId": "acc-81"}',
                        text='{"lastUsedAccountId": "acc-81", "theme": "light"}'))
    s.on_response(_Resp("https://api-gateway.hz.vestmarkets.com/v3/user-state", "GET",
                        text='{"preferences": {"lastUsedAccountId": "acc-86"}}'))
    s.on_response(_Resp(PREFS, "PATCH", body='{"lastUsedAccountId": "acc-80"}', status=500, text="{}"))
    assert [(a, src) for _, a, src in s.selected] == [("acc-81", "prefs"), ("acc-86", "get")]


def _venue():
    v = EdgeVenue(_Page(), live=True, cfg=Config(live_trading=True, control_dir=tempfile.mkdtemp()))
    v.labels = {"acc-81": "Account 81", "acc-80": "Account 80", "acc-86": "Account 86"}
    v.select_timeout_s = 0.05
    v.emit = lambda kind, **d: v.events.append((kind, d))
    v.events = []
    return v


def test_click_needs_vest_to_confirm_the_account_after_the_switch():
    v = _venue()
    v._switched_at["acc-81"] = 100.0
    v.seen.selected.append((99.0, "acc-81", "get"))          # older than the switch: not proof
    with pytest.raises(NotMapped, match="Vest has not confirmed Account 81"):
        v._confirm_selected("acc-81")
    v.seen.selected.append((100.4, "acc-86", "prefs"))       # Vest still on 86
    with pytest.raises(NotMapped, match="last used account: Account 86"):
        v._confirm_selected("acc-81")
    v.seen.selected.append((100.9, "acc-81", "prefs"))
    assert v._confirm_selected("acc-81") == 100.9


# ---- after the click: which account did Vest book it on? ---------------------------------
def test_stray_post_finds_an_order_booked_on_another_account():
    ours = order_post(10.0, 200, REQ, _resp("acc-81"))
    theirs = order_post(10.0, 200, REQ, _resp("acc-86"))
    assert stray_post([ours], 9.0, "acc-81") is None
    assert stray_post([theirs], 9.0, "acc-81") is theirs
    assert stray_post([theirs], 10.5, "acc-81") is None      # before our click
    rejected = order_post(10.0, 400, REQ, "{}")
    assert stray_post([rejected], 9.0, "acc-81") is None


def _legs():
    return [(Ticket("acc-81", Side.LONG, 37500, 27495, 27276), 27718, 0),
            (Ticket("acc-80", Side.SHORT, 37500, 27494, 27716), 27271, 0)]


def test_wrong_account_ack_stops_before_leg_two():
    v = _venue()
    sent = []

    def send(t, tp, sl):
        sent.append(t.account_id)
        v.seen.posts.append(order_post(2e9, 200, REQ, _resp("acc-86")))   # Vest booked it on 86
        return 1e9
    v._send_leg = send
    v._collect_fills = lambda ts, timeout_s=10.0: []
    with pytest.raises(WrongAccount) as ei:
        v.submit_pair(_legs())
    e = ei.value
    assert sent == ["acc-81"] and e.intended == "acc-81" and e.actual == "acc-86" and e.clicked == 1
    assert "booked on Account 86" in str(e)
    assert [k for k, _ in v.events if k == "wrong_account"] == ["wrong_account"]


def test_late_wrong_account_post_is_not_called_no_position():
    """The 14:55 case: no ack within 3 s, no position on 81, but the POST names 86."""
    v = _venue()
    v._send_leg = lambda t, tp, sl: 1e9
    calls = {"n": 0}

    def ack(since, aid, side, timeout_s=3.0, ignore=None):
        return None
    v._order_ack = ack

    def fills(ts, timeout_s=10.0):
        v.seen.posts.append(order_post(2e9, 200, REQ, _resp("acc-86")))
        return []
    v._collect_fills = fills
    with pytest.raises(WrongAccount, match="booked on Account 86"):
        v.submit_pair(_legs())


def test_leg_two_on_leg_ones_account_is_caught():
    """If the switch to leg 2's account doesn't take, its order lands on leg 1's account."""
    v = _venue()
    n = []

    def send(t, tp, sl):
        n.append(t.account_id)
        v.seen.posts.append(order_post(1e9 + len(n), 200, REQ if t.side is Side.LONG else
                                       REQ.replace('"long"', '"short"'), _resp("acc-81", f"ord-{len(n)}")))
        return 1e9 + len(n) - 0.5
    v._send_leg = send
    v._collect_fills = lambda ts, timeout_s=10.0: []
    with pytest.raises(WrongAccount) as ei:
        v.submit_pair(_legs())
    assert n == ["acc-81", "acc-80"] and ei.value.intended == "acc-80" and ei.value.actual == "acc-81"


def test_matching_acks_still_open_the_pair():
    v = _venue()

    def send(t, tp, sl):
        side = '"long"' if t.side is Side.LONG else '"short"'
        v.seen.posts.append(order_post(2e9, 200, REQ.replace('"long"', side), _resp(t.account_id, t.account_id)))
        return 1e9
    v._send_leg = send
    v._collect_fills = lambda ts, timeout_s=10.0: [object() for _ in ts]
    assert len(v.submit_pair(_legs())) == 2


# ---- the engine: alert, STOP file, nothing closed ---------------------------------------
def test_engine_stops_new_pairs_and_closes_nothing_on_a_wrong_account():
    cfg = Config(control_dir=tempfile.mkdtemp())
    cal = Calendar(covers_until=date(2100, 1, 1))
    from datetime import datetime
    from vestbot.schedule import ET
    venue = SimVenue(datetime(2027, 1, 4, 10, 0, tzinfo=ET), cal, cfg, seed=7)
    venue.buy(5000, 4)
    msgs, closed = [], []
    venue.submit_pair = lambda legs: (_ for _ in ()).throw(
        WrongAccount("order for X (long $37,500) was booked on Y", intended=legs[0][0].account_id,
                     actual="Y", filled=[], clicked=1))
    venue.close = lambda *a, **k: closed.append(a)
    eng = Engine(cfg, venue, cal, Ledger(), notify=msgs.append)
    eng.tick()
    assert os.path.exists(os.path.join(cfg.control_dir, "STOP"))
    assert any(m.startswith("ACTION NEEDED: wrong account") and "NOT hedged" in m for m in msgs)
    assert closed == [] and not eng.pairs
    [ev] = eng.ledger.events("leg_failure")
    assert ev["wrong_account"] == "Y" and ev["clicked"] == 1
    n = len(msgs)
    eng.tick()                                        # STOP file: no new attempt
    assert not any("wrong account" in m for m in msgs[n:])


# ---- speed: first Order Value within tolerance is accepted ------------------------------
class _OVLoc:
    def __init__(self, page, sel):
        self.page = page

    def input_value(self):
        return "37105.43"

    def inner_text(self):
        self.page.reads += 1
        return f"Order Value ${self.page.ov[min(self.page.reads, len(self.page.ov)) - 1]:,.2f}"

    def locator(self, *a):
        return self


class _OVPage(_Page):
    def __init__(self, ov):
        self.ov, self.reads = ov, 0

    def locator(self, sel):
        return _OVLoc(self, sel)


def test_order_value_within_tolerance_is_taken_on_the_first_read():
    v = EdgeVenue(_OVPage([37499.97, 37500.10]), cfg=Config())
    assert v._wait_order_value(37105.43, notional=37500.0) == 37499.97
    assert v.page.reads == 1
    off = 37500.0 * (1 + 2 * SIZE_TOL)                 # out of tolerance: wait for two equal reads
    v = EdgeVenue(_OVPage([off, off]), cfg=Config())
    assert v._wait_order_value(37105.43, notional=37500.0) == pytest.approx(off, abs=0.01)
    assert v.page.reads == 2


# ---- prepare: Fail Price read only in the confirmed account, once it has settled -------------
class _FormLoc:
    def __init__(self, page):
        self.page = page

    def inner_text(self):
        self.page.reads += 1
        txt = self.page.forms[min(self.page.reads, len(self.page.forms)) - 1]
        return txt

    def locator(self, *a):
        return self


class _FormPage(_Page):
    def __init__(self, forms):
        self.forms, self.reads = forms, 0

    def locator(self, sel):
        return _FormLoc(self)


def _form(long, short):
    return f"Order Value $37,500.00\nFail Price\nLong ${long:,.2f}\nShort ${short:,.2f}"


def test_fail_price_is_read_once_it_stops_changing():
    v = EdgeVenue(_FormPage([_form(27100, 27900), _form(27276.77, 27716.22), _form(27276.77, 27716.22)]),
                  cfg=Config())
    assert v._stable_fail_prices() == (27276.77, 27716.22, 3)


def test_prepare_needs_vest_to_confirm_the_account():
    from vestbot.edge import SelectionUnconfirmed
    from vestbot.venue import AccountUnavailable
    v = _venue()
    v.select_account = lambda aid: v._switched_at.__setitem__(aid, 100.0)
    v._fill_form = lambda side, notional, amount=None: ""
    v.clear_form = lambda: None
    v.mid_price = lambda: 27500.0
    v._stable_fail_prices = lambda: (27280.0, 27720.0, 2)
    v.seen.selected.append((100.5, "acc-86", "prefs"))            # Vest still on 86
    with pytest.raises(SelectionUnconfirmed) as ei:
        v.prepare("acc-92", Side.SHORT, 37500.0)
    assert isinstance(ei.value, AccountUnavailable) and ei.value.account_id == "acc-92"
    v.seen.selected.append((100.9, "acc-92", "prefs"))
    t = v.prepare("acc-92", Side.SHORT, 37500.0)
    assert t.fail_price == 27720.0 and t.ref_price == 27500.0
    [(_, d)] = [e for e in v.events if e[0] == "prepared"]
    assert d["vest_selected"] == "acc-92" and d["fail_price"] == 27720.0
