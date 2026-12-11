"""Passed evaluations (Vest status 3), the "Evaluation Passed" modal, and other Vest dialogs."""
import tempfile
from datetime import date, datetime, timedelta

import pytest

from vestbot.config import Config
from vestbot.edge import DryRunStop, EdgeVenue, GRADUATE_BUTTON, NotMapped, PASSED_TITLE, parse_accounts
from vestbot.engine import Engine
from vestbot.ledger import Ledger
from vestbot.models import PASSED, Kind
from vestbot.schedule import ET, Calendar
from vestbot.sim import SimVenue

START = datetime(2027, 1, 4, 10, 0, tzinfo=ET)
STAGES = [{"ordinal": 1, "kind": "eval", "profit_target": "500"}, {"ordinal": 2, "kind": "funded", "profit_target": ""}]


def _row(aid, status, stage=1, root=None, origin="eval_purchase"):
    return {"id": aid, "status": status, "stage": stage, "initial_capital": "5000", "max_drawdown_limit": "4700",
            "target_equity": "5500" if stage == 1 else "5000", "root_account_id": root or aid,
            "origin": origin, "stages": STAGES}


def test_status_3_is_a_passed_closed_evaluation():
    # Account 86 on 2026-12-03: status 3, stage 1, finalized_at set, gone from /v3/accounts
    accts = {a.id: a for a in parse_accounts({"accounts": [_row("e86", 3), _row("e77", 2),
                                                            _row("f76", 2, 2, "old", "eval_promotion")]}, {}, {})}
    assert accts["e86"].passed and not accts["e86"].active and accts["e86"].kind is Kind.EVAL
    assert accts["e77"].active and not accts["e77"].passed
    assert accts["f76"].active and accts["f76"].kind is Kind.FUNDED


# ---- engine ----------------------------------------------------------------------------------------
def _setup():
    cal = Calendar(covers_until=date(2100, 1, 1))
    cfg = Config(control_dir=tempfile.mkdtemp())
    venue = SimVenue(START, cal, cfg, seed=7)
    venue.buy(5000, 2)
    msgs = []
    eng = Engine(cfg, venue, cal, Ledger(), notify=msgs.append)
    eng.tick()
    return cfg, venue, eng, msgs, eng.pairs[0]


def test_passed_eval_is_recorded_passed_and_graduated_once():
    cfg, venue, eng, msgs, p = _setup()
    venue.notices = []
    calls = []

    def graduate(aid):
        calls.append(aid)
        venue.notices.append(f"Eval passed on {aid}; clicked 'Go to Funded Account', the funded account is now live")
        return True

    venue.graduate = graduate
    a = venue.accounts[p.short_id]
    a.position, a.active, a.passed, a.balance = None, False, True, 5000.0   # status 3, not in /v3/accounts
    eng.tick()
    assert {e["account"]: e["passed"] for e in eng.ledger.events("eval_result")}[p.short_id] is True
    assert calls == [p.short_id]
    assert any("funded account is now live" in m for m in msgs)
    eng.tick()
    assert calls == [p.short_id]                         # not again within 10 minutes
    venue.t += timedelta(minutes=11)
    eng.tick()
    assert calls == [p.short_id, p.short_id]             # still listed as passed: retried


def test_graduation_failure_alerts_once_and_does_not_break_the_tick():
    cfg, venue, eng, msgs, p = _setup()

    def graduate(aid):
        raise NotMapped("no dialog")

    venue.graduate = graduate
    a = venue.accounts[p.short_id]
    a.position, a.active, a.passed = None, False, True
    eng.tick()
    venue.t += timedelta(minutes=11)
    eng.tick()
    assert sum("Go to Funded Account" in m for m in msgs) == 1


def test_flat_eval_a_few_dollars_under_target_passed():
    # Account 83: Vest passed it; the bot read $5,496.97 after the closing fee
    cfg, venue, eng, msgs, p = _setup()
    a = venue.accounts[p.short_id]
    a.position, a.balance = None, 5496.97
    eng.tick()
    [e] = [e for e in eng.ledger.events("leg_closed") if e["account"] == p.short_id]
    assert e["outcome"] == PASSED


# ---- edge: Vest's modals ---------------------------------------------------------------------------
class _Btn:
    def __init__(self, dlg, name):
        self.dlg, self.name = dlg, name

    def count(self):
        return 1 if self.name in self.dlg.buttons else 0

    def is_visible(self):
        return True

    def is_enabled(self):
        return True

    def click(self, **kw):
        self.dlg.page.clicked.append(self.name)
        if self.name in self.dlg.closes_on:
            self.dlg.open = False

    @property
    def first(self):
        return self


class _Dlg:
    def __init__(self, page, title, buttons, closes_on=(), escape_closes=False):
        self.page, self.title, self.buttons = page, title, buttons
        self.closes_on, self.escape_closes, self.open = set(closes_on), escape_closes, True

    def is_visible(self):
        return self.open

    def inner_text(self):
        return self.title + "\nbody text"

    def get_by_role(self, role, name, exact=True):
        return _Btn(self, name)

    def locator(self, sel):
        return _Btn(self, "X" if "dialog-close" in sel else sel)


class _Keys:
    def __init__(self, page):
        self.page = page

    def press(self, k):
        self.page.keys.append(k)
        for d in self.page.dialogs:
            if d.escape_closes and k == "Escape":
                d.open = False


class _All:
    def __init__(self, items):
        self.items = items

    def all(self):
        return self.items


class _Page:
    def __init__(self, dialogs):
        self.dialogs, self.clicked, self.keys = dialogs, [], []
        self.url = "https://next.vestmarkets.com/trade/NQ-PERP"
        self.keyboard = _Keys(self)
        for d in dialogs:
            d.page = self

    def on(self, *a):
        pass

    def locator(self, sel):
        assert sel == '[role="dialog"]'
        return _All([d for d in self.dialogs if d.open])

    def wait_for_timeout(self, ms):
        pass


def _venue(dialogs, live):
    page = _Page(dialogs)
    v = EdgeVenue(page, live=live, cfg=Config(live_trading=live))
    v.active_label = lambda: "83 Account 83 Passed"
    v.dialog_timeout_s = 0.05
    v.allow_graduate = True
    return v, page


def test_passed_modal_clicks_go_to_funded_account_when_live():
    dlg = _Dlg(None, PASSED_TITLE, [GRADUATE_BUTTON, "Go to Another Account"], closes_on=[GRADUATE_BUTTON])
    v, page = _venue([dlg], live=True)
    assert v.handle_dialogs() == [PASSED_TITLE]
    assert page.clicked == [GRADUATE_BUTTON]
    assert v.notices and "Account 83" in v.notices[0] and not v.labels


def test_passed_modal_in_a_dry_run_stops_before_the_click():
    dlg = _Dlg(None, PASSED_TITLE, [GRADUATE_BUTTON], closes_on=[GRADUATE_BUTTON])
    v, page = _venue([dlg], live=False)
    with pytest.raises(DryRunStop):
        v.handle_dialogs()
    assert page.clicked == []


def test_unknown_dialog_is_closed_without_touching_its_buttons():
    dlg = _Dlg(None, "Evaluation Failed", ["Go to Another Account", "Buy Again"], escape_closes=True)
    v, page = _venue([dlg], live=True)
    assert v.handle_dialogs() == ["Evaluation Failed"]
    assert page.clicked == [] and page.keys == ["Escape"]
    assert len(v.notices) == 1
    dlg.open = True
    v.handle_dialogs()
    assert len(v.notices) == 1                           # alerted once per title


def test_unknown_dialog_falls_back_to_its_close_x_then_gives_up_loudly():
    dlg = _Dlg(None, "Something New", ["Confirm", "X"], closes_on=["X"])
    v, page = _venue([dlg], live=True)
    v.handle_dialogs()
    assert page.clicked == ["X"]
    stuck = _Dlg(None, "Stuck", ["Confirm"])
    v2, page2 = _venue([stuck], live=True)
    with pytest.raises(NotMapped):
        v2.handle_dialogs()
    assert "Confirm" not in page2.clicked


def test_no_click_before_live_trading_is_confirmed():
    dlg = _Dlg(None, PASSED_TITLE, [GRADUATE_BUTTON], closes_on=[GRADUATE_BUTTON])
    v, page = _venue([dlg], live=True)
    v.allow_graduate = False                   # runner: startup summary, before YES
    assert v.handle_dialogs() == [] and page.clicked == []
    v.allow_graduate = True
    v.handle_dialogs()
    assert page.clicked == [GRADUATE_BUTTON]


def test_attach_time_venue_leaves_the_passed_dialog_alone():
    """2026-12-03 restart crashed: attach() -> goto_trade() -> handle_dialogs() on the not-yet-live
    venue raised DryRunStop. A fresh venue must not act on the dialog at all."""
    dlg = _Dlg(None, PASSED_TITLE, [GRADUATE_BUTTON], closes_on=[GRADUATE_BUTTON])
    page = _Page([dlg])
    v = EdgeVenue(page, live=False, cfg=Config())
    v.active_label = lambda: "83 Account 83 Passed"
    assert v.handle_dialogs() == [] and page.clicked == [] and dlg.open


def test_account_names_wait_while_a_dialog_covers_the_page():
    """2026-12-03 second restart crash: connect() -> account_names() timed out because the
    Evaluation Passed dialog stopped the switcher from opening."""
    dlg = _Dlg(None, PASSED_TITLE, [GRADUATE_BUTTON], closes_on=[GRADUATE_BUTTON])
    page = _Page([dlg])
    v = EdgeVenue(page, live=False, cfg=Config())
    assert v.account_names() == {} and page.clicked == []


# ---- entry failures before any click don't trip the breaker (2026-12-03 14:43) --------------------
from vestbot.venue import LegFailure


def _funded_setup():
    cal = Calendar(covers_until=date(2100, 1, 1))
    cfg = Config(control_dir=tempfile.mkdtemp())
    venue = SimVenue(START, cal, cfg, seed=7)
    for _ in range(2):
        venue._add(Kind.FUNDED, 5000)
    msgs = []
    return cfg, venue, Engine(cfg, venue, cal, Ledger(), notify=msgs.append), msgs


def test_form_failure_before_any_click_rests_the_accounts_instead_of_halting():
    cfg, venue, eng, msgs = _funded_setup()
    real = venue.submit_pair

    def broken(legs):
        raise LegFailure("Account 81: TP/SL box did not open", [], clicked=0)

    venue.submit_pair = broken
    for _ in range(3):
        eng.tick()
        venue.t += timedelta(seconds=15)
    assert eng.halted is None and not eng.pairs
    assert sum("no order was sent" in m for m in msgs) == 1
    venue.submit_pair = real
    venue.t += timedelta(minutes=11)
    eng.tick()
    assert len(eng.pairs) == 1 and eng.pairs[0].kind is Kind.FUNDED


def test_failure_after_a_click_still_counts():
    cfg, venue, eng, msgs = _funded_setup()

    def broken(legs):
        raise LegFailure("leg 2 rejected", [], clicked=1)

    venue.submit_pair = broken
    eng.tick()
    assert len(eng.breakers.leg_failures) == 1
    # 2026-12-10 23:19/23:20: both accounts rest 10 minutes instead of failing again a minute later
    eng.tick()
    assert len(eng.breakers.leg_failures) == 1 and any("rest 10 minutes" in m for m in msgs)
    venue.t += timedelta(minutes=11)
    eng.tick()
    assert len(eng.breakers.leg_failures) == 2


def test_replay_ignores_the_two_pre_click_failures_of_2026_12_03():
    led = Ledger()
    t = datetime(2026, 12, 3, 14, 43, tzinfo=ET)
    reason = 'Account 81: Locator.wait_for: Timeout 5000ms exceeded. waiting for tpsl-input-tp'
    led.log(t, "leg_failure", reason=reason, closed=[])
    led.log(t, "leg_failure", reason=reason, closed=[])
    led.log(t, "leg_failure", reason="leg 2 rejected", closed=[], clicked=1)
    eng = Engine(Config(control_dir=tempfile.mkdtemp()), None, Calendar(), led, notify=lambda m: None)
    assert len(eng.breakers.leg_failures) == 1


def test_passed_dialog_without_go_to_funded_is_closed_not_halted():
    """2026-12-07 01:06 UTC, Account 111: 'Evaluation Passed' with an 'I Understand' button and no
    'Go to Funded Account'. The loop halted after 10 ticks. Now: nothing inside is clicked, the text is
    logged, Adam is told once, and the dialog is closed with Escape (or its X)."""
    events = []
    dlg = _Dlg(None, PASSED_TITLE, ["I Understand"], escape_closes=True)
    v, page = _venue([dlg], live=True)
    v.emit = lambda kind, **d: events.append((kind, d))
    assert v.handle_dialogs() == [PASSED_TITLE]
    assert page.clicked == [] and page.keys == ["Escape"]
    assert len(v.notices) == 1 and "ACTION NEEDED" in v.notices[0] and "I Understand" not in page.clicked
    [(_, d)] = [e for e in events if e[0] == "dialog"]
    assert d["variant"] == "passed_without_graduate" and "body text" in d["text"]
    dlg.open = True                                     # shown again on the next retry: no second alert
    v.handle_dialogs()
    assert len(v.notices) == 1


def test_passed_dialog_without_go_to_funded_uses_the_x_then_halts_only_if_stuck():
    dlg = _Dlg(None, PASSED_TITLE, ["I Understand", "X"], closes_on=["X"])
    v, page = _venue([dlg], live=True)
    assert v.handle_dialogs() == [PASSED_TITLE] and page.clicked == ["X"]
    stuck = _Dlg(None, PASSED_TITLE, ["I Understand"])
    v2, page2 = _venue([stuck], live=True)
    with pytest.raises(NotMapped, match="did not close"):
        v2.handle_dialogs()
    assert page2.clicked == []


def test_passed_dialog_without_the_button_in_a_dry_run_is_closed_too():
    dlg = _Dlg(None, PASSED_TITLE, ["I Understand"], escape_closes=True)
    v, page = _venue([dlg], live=False)
    assert v.handle_dialogs() == [PASSED_TITLE] and page.clicked == []
