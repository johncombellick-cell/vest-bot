"""The positions row's "Edit NAS100-PERP TP/SL" dialog (mapped 2026-12-08 on Account 155)."""
import pytest

from vestbot.config import Config
from vestbot.edge import SEL, DryRunStop, EdgeVenue, NotMapped

PID = "33333333-3333-4333-8333-333333333333"


class _El:
    def __init__(self, page, key, value="", text="", n=1):
        self.page, self.key, self.value, self.text, self.n = page, key, value, text, n

    def count(self):
        return self.n

    def input_value(self):
        return self.value

    def inner_text(self):
        return self.text

    def click(self, **k):
        if self.key == SEL["tab_positions"] and self.page.toast:
            raise TimeoutError("toaster subtree intercepts pointer events")
        self.page.clicks.append(self.key)

    def focus(self):
        self.page.clicks.append(("focus", self.key))

    def get_attribute(self, name):
        if self.key == SEL["tab_positions"] and name == "aria-selected":
            return "true" if self.page.tab_selected else "false"
        return None

    def press(self, k):
        if k == "Backspace":
            self.value = ""

    def press_sequentially(self, t, delay=0):
        self.value += t

    def evaluate(self, js):
        self.page.clicks.append(("js", self.key))
        if self.key == "opener":
            self.page.dialog_open = True
        if self.key == SEL["tab_positions"] and "mousedown" in js:
            self.page.tab_selected = True

    def wait_for(self, **k):
        if self.key == "dialog" and not self.page.dialog_open:
            raise TimeoutError("no dialog")

    def is_visible(self):
        return True

    def is_enabled(self):
        return True

    def all(self):
        return []


class _Dlg(_El):
    def __init__(self, page):
        super().__init__(page, "dialog", text="Edit NAS100-PERP TP/SL Summary Position Short 1.4072")
        p = page
        self.parts = {SEL["edit_sl"]: _El(p, "sl"), SEL["edit_tp"]: _El(p, "tp", "26418.5"),
                      SEL["edit_sl_unit"]: _El(p, "unit", text="Price"),
                      SEL["edit_sl_qty"]: _El(p, "qty", "100"), SEL["edit_submit"]: _El(p, "submit"),
                      f'[data-testid="position-entry-{PID}"]': _El(p, "entry"), "button": _El(p, "b", n=0)}

    @property
    def last(self):
        return self

    def count(self):
        return 1 if self.page.dialog_open else 0

    def locator(self, sel):
        return self.parts.get(sel, _El(self.page, sel, n=0))


class _Keys:
    def __init__(self, page):
        self.page = page

    def press(self, k):
        if k == "Escape":
            self.page.dialog_open = False


class _Page:
    url = "https://next.vestmarkets.com/trade/NAS100-PERP"

    def __init__(self):
        self.clicks, self.dialog_open = [], False
        self.toast, self.tab_selected = True, True      # 2026-12-08 17:56: a toast over the tab
        self.dlg = _Dlg(self)
        self.keyboard = _Keys(self)

    def on(self, *a):
        pass

    def locator(self, sel):
        if sel == SEL["dialog"]:
            return self.dlg
        if sel == SEL["row_tpsl_edit"].format(pid=PID):
            return _El(self, "opener")
        return _El(self, sel)

    def wait_for_timeout(self, ms):
        pass

    def screenshot(self, **k):
        pass


def _venue(live=False):
    page = _Page()
    v = EdgeVenue(page, live=live, cfg=Config(live_trading=live))
    v.seen.bodies["/v3/positions/opened"] = {"positions": [
        {"accountId": "a155", "positionId": PID, "symbol": "NDX-USD-PERP"}]}
    v.labels["a155"] = "Account 155"
    v.goto_trade = lambda: None
    v.select_account = lambda aid: None
    return v, page


def test_dry_run_fills_the_stop_and_stops_before_apply_changes():
    v, page = _venue()
    with pytest.raises(DryRunStop, match="Apply Changes"):
        v.set_position_sl("a155", 26639.75)
    assert ("js", "opener") in page.clicks                 # DOM click: the sticky header covers the icon
    assert page.dlg.parts[SEL["edit_sl"]].value == "26639.75"
    assert page.dlg.parts[SEL["edit_tp"]].value == "26418.5"   # take-profit kept
    assert "submit" not in page.clicks and ("js", "submit") not in page.clicks
    assert not page.dialog_open                            # Escaped


def test_refuses_when_the_stop_is_not_in_price_mode():
    v, page = _venue()
    page.dlg.parts[SEL["edit_sl_unit"]].text = "%"
    with pytest.raises(NotMapped, match="Price mode"):
        v.set_position_sl("a155", 26639.75)


def test_refuses_an_editor_for_another_position():
    v, page = _venue()
    del page.dlg.parts[f'[data-testid="position-entry-{PID}"]']
    with pytest.raises(NotMapped, match="not for Account 155"):
        v.set_position_sl("a155", 26639.75)


def test_no_position_no_editor():
    v, page = _venue()
    v.seen.bodies["/v3/positions/opened"] = {"positions": []}
    with pytest.raises(NotMapped, match="no open position"):
        v.set_position_sl("a155", 26639.75)


def test_a_toast_over_the_selected_positions_tab_does_not_block():
    v, page = _venue()
    with pytest.raises(DryRunStop):
        v.set_position_sl("a155", 26639.75)
    assert SEL["tab_positions"] not in page.clicks and ("js", SEL["tab_positions"]) not in page.clicks
    assert ("focus", "sl") in page.clicks                  # no pointer click on the Stop Loss box


def test_an_unselected_positions_tab_is_selected_without_a_pointer_click():
    v, page = _venue()
    page.tab_selected = False
    with pytest.raises(DryRunStop):
        v.set_position_sl("a155", 26639.75)
    assert ("js", SEL["tab_positions"]) in page.clicks and page.tab_selected


def test_a_positions_tab_that_will_not_open_is_reported_quickly():
    v, page = _venue()
    page.tab_selected = False
    orig = _El.evaluate
    _El.evaluate = lambda self, js: None if self.key == SEL["tab_positions"] else orig(self, js)
    try:
        with pytest.raises(NotMapped, match="Positions tab"):
            v._show_positions_tab(timeout_s=0.3)
    finally:
        _El.evaluate = orig
