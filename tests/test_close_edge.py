"""Closing a position on Vest (2026-12-10 13:05, pair 122: the Close button wasn't found, the bot said
"Closed 1 pair(s)" anyway and then called both positions hand-opened)."""
import pytest

from vestbot.config import Config
from vestbot.edge import SEL, DryRunStop, EdgeVenue, NotMapped

PID = "11111111-1111-4111-8111-111111111111"


class _Loc:
    def __init__(self, page, sel):
        self.page, self.sel = page, sel

    def wait_for(self, state="visible", timeout=0):
        if self.sel == SEL["row_close"].format(pid=PID) and not self.page.has_button:
            raise TimeoutError("not attached")

    def evaluate(self, js):
        self.page.clicked.append(self.sel)
        if self.page.dialog_on_click:
            self.page.dialog = True
        elif self.page.closes:
            self.page.positions = []

    def count(self):
        if self.sel == EdgeVenue.CLOSE_ALL:
            return self.page.close_all_buttons
        return 1 if (self.sel == SEL["dialog"] and self.page.dialog) else 0

    @property
    def last(self):
        return self


class _Keys:
    def __init__(self, page):
        self.page = page

    def press(self, k):
        self.page.keys.append(k)
        if k == "Escape":
            self.page.dialog = False


class _Page:
    url = "https://next.vestmarkets.com/trade/NAS100-PERP"

    def __init__(self, has_button=True, dialog_on_click=False, closes=True):
        self.has_button, self.dialog_on_click, self.closes = has_button, dialog_on_click, closes
        self.clicked, self.keys, self.dialog = [], [], False
        self.close_all_buttons = 1
        self.positions = [{"accountId": "a209", "positionId": PID, "symbol": "NDX-USD-PERP", "side": "LONG"}]
        self.keyboard = _Keys(self)

    def on(self, *a):
        pass

    def locator(self, sel):
        return _Loc(self, sel)

    def wait_for_timeout(self, ms):
        pass

    row = {"found": 1, "account_text": "209 Account 209", "side_text": "Long", "dialog_trigger": True,
           "testids": ["position-close-{pid}"], "buttons": [["Close", "position-close-{pid}"]]}

    def evaluate(self, js, arg=None):
        return dict(self.row)

    def screenshot(self, **k):
        pass


def _venue(live=True, **kw):
    page = _Page(**kw)
    v = EdgeVenue(page, live=live, cfg=Config(live_trading=live, auto_close_enabled=True))
    v.labels["a209"] = "Account 209"
    v.goto_trade = v.select_account = v._show_positions_tab = lambda *a: None
    v.seen.bodies["/v3/positions/opened"] = {"positions": page.positions}
    v._dialog_text = lambda d: "Close Position NAS100-PERP Are you sure?"
    v._dialog_buttons = lambda d: ["Cancel", "Close Position"]
    events = []
    v.emit = lambda kind, **d: events.append((kind, d))

    def refresh():
        v.seen.bodies["/v3/positions/opened"] = {"positions": page.positions}
    v.refresh_data = refresh
    return v, page, events


def test_no_close_button_records_the_row_and_fails():
    v, page, events = _venue(has_button=False)
    with pytest.raises(NotMapped, match="no Close button"):
        v.close_position("a209")
    assert any(k == "close_row_dom" for k, _ in events) and page.clicked == []


def test_an_unmapped_confirmation_is_recorded_and_left_unanswered():
    v, page, events = _venue(dialog_on_click=True)
    with pytest.raises(NotMapped, match="not mapped"):
        v.close_position("a209")
    [(k, d)] = [e for e in events if e[0] == "close_dialog"]
    assert "Close Position" in d["buttons"] and page.keys == ["Escape"] and not page.dialog
    assert page.clicked == [SEL["row_close"].format(pid=PID)]        # only the row's Close, no confirm


def test_closed_only_when_vest_no_longer_lists_the_position():
    v, page, events = _venue()
    assert v.close_position("a209") is None and any(k == "closed" for k, _ in events)
    v, page, events = _venue(closes=False)
    v._position_gone = lambda aid, pid, timeout_s=15.0: False
    with pytest.raises(NotMapped, match="still shows"):
        v.close_position("a209")


def test_dry_run_never_clicks_close():
    v, page, events = _venue(live=False)
    with pytest.raises(DryRunStop):
        v.close_position("a209")
    assert page.clicked == []


def test_a_row_for_another_account_or_side_is_refused():
    v, page, events = _venue()
    page.row = dict(_Page.row, account_text="2090 Account 2090")
    with pytest.raises(NotMapped, match="not Account 209"):
        v.close_position("a209")
    v, page, events = _venue()
    page.row = dict(_Page.row, side_text="Short")
    with pytest.raises(NotMapped, match="side"):
        v.close_position("a209")
    assert page.clicked == []


def test_closetest_can_open_and_back_out_of_the_confirmation():
    v, page, events = _venue(live=False, dialog_on_click=True)
    with pytest.raises(DryRunStop, match="opened and closed"):
        v.close_position("a209", show_dialog=True)
    assert page.keys == ["Escape"] and any(k == "close_dialog" for k, _ in events)


def test_close_all_is_never_clickable():
    from vestbot.edge import NEVER_CLICK
    assert NEVER_CLICK.search("button:has-text('Close All')") and NEVER_CLICK.search("close-all")


def test_live_close_is_off_unless_enabled():
    v, page, events = _venue()
    v.cfg = Config(live_trading=True)                 # auto_close_enabled defaults to False
    with pytest.raises(NotMapped, match="automatic closing is off"):
        v.close_position("a209")
    assert page.clicked == [] and Config().auto_close_enabled is False



def _two(v, page):
    page.positions.append({"accountId": "a210", "positionId": "p2", "symbol": "NDX-USD-PERP", "side": "SHORT"})
    v.seen.bodies["/v3/positions/opened"] = {"positions": page.positions}


def test_close_all_dry_run_lists_everything_and_stops_before_the_click():
    v, page, events = _venue(live=False)
    _two(v, page)
    with pytest.raises(DryRunStop, match="2 position"):
        v.close_all("flat window ahead")
    [(k, d)] = [e for e in events if e[0] == "close_all_plan"]
    assert [x["account"] for x in d["positions"]] == ["Account 209", "a210"] and page.clicked == []


def test_close_all_is_off_unless_enabled_and_needs_exactly_one_button():
    v, page, events = _venue()
    v.cfg = Config(live_trading=True)
    with pytest.raises(NotMapped, match="automatic closing is off"):
        v.close_all("flat window ahead")
    v, page, events = _venue()
    page.close_all_buttons = 2
    with pytest.raises(NotMapped, match="expected 1"):
        v.close_all("flat window ahead")
    assert page.clicked == []


def test_close_all_confirmation_is_recorded_not_confirmed():
    v, page, events = _venue(dialog_on_click=True)
    with pytest.raises(NotMapped, match="not mapped"):
        v.close_all("flat window ahead")
    assert page.keys == ["Escape"] and any(k == "close_all_dialog" for k, _ in events)


def test_close_all_reports_what_is_left():
    v, page, events = _venue()
    _two(v, page)
    assert v.close_all("flat window ahead") == set()
    assert any(k == "close_all_done" and d["still_open"] == [] for k, d in events)
