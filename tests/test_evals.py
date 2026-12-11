"""Evaluation accounts as Vest really shows them (2026-12-02), and how the engine reads pass/fail."""
import tempfile
from datetime import date, datetime, timedelta

import pytest

from vestbot.config import Config
from vestbot.edge import SEL, parse_accounts
from vestbot.engine import Engine
from vestbot.ledger import Ledger
from vestbot.models import FAILED, PASSED, Account, Kind
from vestbot.schedule import ET, Calendar
from vestbot.sim import SimVenue

START = datetime(2027, 1, 4, 10, 0, tzinfo=ET)       # Monday

STAGES = [{"ordinal": 1, "kind": "eval", "initial_capital": "5000.00000000", "profit_target": "500.00000000"},
          {"ordinal": 2, "kind": "funded", "initial_capital": "5000.00000000", "profit_target": ""}]


def _row(aid, stage, root, target, origin):
    # trimmed copy of a /v3/capital/accounts/active row (ids shortened)
    return {"id": aid, "account_type": 2 if stage == 1 else 3, "stage": stage, "step": stage, "status": 2,
            "initial_capital": "5000.00000000", "max_drawdown_pct": "0.060000", "max_leverage": "5.0000",
            "target_equity": target, "max_drawdown_limit": "4700.00000000", "origin": origin,
            "plan_product_type": "eval", "root_account_id": root, "stages": STAGES}


CAP = {"accounts": [
    _row("eval-77", 1, "eval-77", "5500.00000000", "eval_purchase"),
    _row("eval-78", 1, "eval-78", "", "eval_purchase"),              # no target_equity: use the stage's profit_target
    _row("fund-74", 2, "old-eval-73", "5000.00000000", "eval_promotion"),
]}


def test_live_shaped_eval_rows():
    accts = {a.id: a for a in parse_accounts(CAP, {}, {"fund-74": 4998.93})}
    e = accts["eval-77"]
    assert e.kind is Kind.EVAL and e.size == 5000 and e.floor == 4700 and e.target == 5500
    assert e.balance == 5000 and e.root_id is None
    assert accts["eval-78"].kind is Kind.EVAL and accts["eval-78"].target == 5500
    f = accts["fund-74"]
    assert f.kind is Kind.FUNDED and f.target is None and f.root_id == "old-eval-73"


def test_switcher_selector_takes_evals_but_never_the_primary_account():
    assert SEL["acct_item"].startswith('[data-testid^="account-item-"]')
    assert 'not([data-testid="account-item-default"])' in SEL["acct_item"]


def _setup(n=6):
    cal = Calendar(covers_until=date(2100, 1, 1))
    cfg = Config(control_dir=tempfile.mkdtemp())
    venue = SimVenue(START, cal, cfg, seed=7)
    ids = venue.buy(5000, n)
    msgs = []
    return cfg, venue, ids, Engine(cfg, venue, cal, Ledger(), notify=msgs.append), msgs


def test_six_evals_open_one_pair_then_wait_for_the_spacing():
    cfg, venue, ids, eng, _ = _setup(6)
    eng.tick()
    assert len(eng.pairs) == 1
    p = eng.pairs[0]
    eng.tick()                                   # same price: the $75 rule blocks a second pair
    assert len(eng.pairs) == 1
    venue.price = p.entry * (1 + 0.20 * p.d_sl)  # a fifth of the drawdown: still blocked
    eng.tick()
    assert len(eng.pairs) == 1
    venue.price = p.entry * (1 + 0.26 * p.d_sl)  # past a quarter: second pair
    eng.tick()
    assert len(eng.pairs) == 2
    venue.price = p.entry * (1 + 0.52 * p.d_sl)
    eng.tick()
    assert len(eng.pairs) == 3
    venue.price = p.entry * (1 + 0.78 * p.d_sl)  # every eval is busy: nothing more to open
    eng.tick()
    assert len(eng.pairs) == 3


def _open_one_pair():
    cfg, venue, ids, eng, msgs = _setup(2)
    eng.tick()
    p = eng.pairs[0]
    return cfg, venue, eng, msgs, p


def _results(eng):
    return {e["account"]: e["passed"] for e in eng.ledger.events("eval_result")}


def test_promoted_eval_counts_as_passed():
    """Vest closes a passing eval, drops it from /accounts/active and adds a funded account whose
    root_account_id is the eval's id."""
    cfg, venue, eng, msgs, p = _open_one_pair()
    gone = venue.accounts.pop(p.long_id)
    venue.accounts[p.short_id].position = None
    venue.accounts[p.short_id].active = False                   # the partner failed
    venue.accounts["F-new"] = Account(id="F-new", kind=Kind.FUNDED, size=5000, balance=5000, floor=4700,
                                      root_id=gone.id)
    eng.tick()
    assert _results(eng) == {p.long_id: True, p.short_id: False}
    assert any("passed" in m for m in msgs)


def test_vanished_eval_waits_for_a_promotion_before_counting_as_failed():
    cfg, venue, eng, msgs, p = _open_one_pair()
    gone = venue.accounts.pop(p.long_id)
    eng.tick()
    assert p.long_id not in _results(eng)                        # not decided yet
    venue.t += timedelta(seconds=30)
    venue.accounts["F-new"] = Account(id="F-new", kind=Kind.FUNDED, size=5000, balance=5000, floor=4700,
                                      root_id=gone.id)
    eng.tick()
    assert _results(eng)[p.long_id] is True


def test_vanished_eval_with_no_promotion_fails_after_the_grace_period():
    cfg, venue, eng, msgs, p = _open_one_pair()
    venue.accounts.pop(p.long_id)
    eng.tick()
    assert p.long_id not in _results(eng)
    venue.t += timedelta(seconds=cfg.gone_grace_seconds + 1)
    eng.tick()
    assert _results(eng)[p.long_id] is False


@pytest.mark.parametrize("change, passed", [
    (lambda a: setattr(a, "balance", 5500.0), True),           # flat at the target
    (lambda a: setattr(a, "kind", Kind.FUNDED), True),          # stage advanced in place
    (lambda a: setattr(a, "balance", 4700.0), False),           # flat at the floor
])
def test_flat_eval_outcome_from_balance_or_stage(change, passed):
    cfg, venue, eng, msgs, p = _open_one_pair()
    a = venue.accounts[p.long_id]
    a.position = None
    change(a)
    eng.tick()
    assert _results(eng)[p.long_id] is passed


# ---- an account Vest lists but the switcher doesn't show (2026-12-03, 142afcee...) ----------
from vestbot.venue import AccountUnavailable


def test_unselectable_account_is_skipped_not_fatal():
    cfg, venue, ids, eng, msgs = _setup(4)
    bad = ids[0]
    real_prepare = venue.prepare

    def prepare(aid, side, notional):
        if aid == bad:
            raise AccountUnavailable(aid, f"account {aid} is not in the switcher")
        return real_prepare(aid, side, notional)

    venue.prepare = prepare
    eng.tick()                                   # tries a pair with the bad account: no exception
    assert bad in eng.unselectable and not eng.pairs
    eng.tick()                                   # next tick pairs the other accounts
    assert len(eng.pairs) == 1 and bad not in eng.pairs[0].ids
    assert sum("can't be selected" in m for m in msgs) == 0    # a new purchase may just be slow to show
    venue.t += timedelta(minutes=11)             # retried (every 2 minutes); still failing after 10: told once
    venue.price = eng.pairs[0].entry * (1 + 0.3 * eng.pairs[0].d_sl)
    eng.tick()
    eng.tick()
    assert sum("still can't be selected" in m for m in msgs) == 1
    venue.t += timedelta(minutes=3)
    venue.price = eng.pairs[0].entry * (1 + 0.6 * eng.pairs[0].d_sl)
    eng.tick()
    assert sum("can't be selected" in m for m in msgs) == 1


def test_new_account_retried_after_two_minutes_and_paired_once_it_shows():
    cfg, venue, ids, eng, msgs = _setup(2)
    real_prepare, late = venue.prepare, ids[0]
    shown = {"ok": False}

    def prepare(aid, side, notional):
        if aid == late and not shown["ok"]:
            raise AccountUnavailable(aid, f"account {aid} is not in the switcher")
        return real_prepare(aid, side, notional)

    venue.prepare = prepare
    eng.tick()
    assert not eng.pairs and late in eng.unselectable
    shown["ok"] = True                           # Vest's switcher lists it now
    venue.t += timedelta(minutes=1)
    eng.tick()
    assert not eng.pairs                         # still resting
    venue.t += timedelta(minutes=1, seconds=1)
    eng.tick()
    assert len(eng.pairs) == 1 and not any("can't be selected" in m for m in msgs)


# ---- balances read right after Vest closes a position (Account 79, 2026-12-02) ---------------
def _closed_leg_reading(balance):
    cfg, venue, eng, msgs, p = _open_one_pair()
    a = venue.accounts[p.long_id]
    a.position = None
    a.balance = balance
    return cfg, venue, eng, p, a


def _closed(eng, aid):
    return [e for e in eng.ledger.events("leg_closed") if e["account"] == aid]


def test_unsettled_balance_after_liquidation_waits_then_uses_the_settled_value():
    # 22 s after the liquidation the bot read $4,256.87; Vest's Account Value was $4,699.64
    cfg, venue, eng, p, a = _closed_leg_reading(4256.87)
    eng.tick()
    venue.t += timedelta(seconds=30)
    eng.tick()
    assert _closed(eng, p.long_id) == []                 # not decided on the stale figure
    a.balance = 4698.18                                   # settled: Account Value on Vest
    venue.t += timedelta(seconds=15)
    eng.tick()
    [e] = _closed(eng, p.long_id)
    assert e["outcome"] == FAILED and e["balance"] == 4698.18 and e["decided_by"] == "balance"


def test_unsettled_balance_on_a_pass_is_not_called_a_fail():
    # the same stale free-cash figure on a leg that actually went to its target
    cfg, venue, eng, p, a = _closed_leg_reading(4258.0)
    venue.price = p.entry * (1 + 0.014)                   # long leg well past +$500 on $37.5K
    eng.tick()
    assert _closed(eng, p.long_id) == []
    venue.t += timedelta(seconds=cfg.settle_wait_seconds + 1)
    eng.tick()
    [e] = _closed(eng, p.long_id)
    assert e["outcome"] == PASSED and e["decided_by"] == "price" and e["read_balance"] == 4258.0
    assert _results(eng)[p.long_id] is True


def test_settled_floor_close_still_fails_immediately():
    cfg, venue, eng, p, a = _closed_leg_reading(4697.50)  # a few dollars of slippage past the floor
    eng.tick()
    [e] = _closed(eng, p.long_id)
    assert e["outcome"] == FAILED and e["decided_by"] == "balance"


# ---- a Fail Price that disagrees on one account (Account 92, 2026-12-03 15:21) -----------------
def test_fail_price_mismatch_skips_that_account_without_halting():
    import dataclasses
    cfg, venue, ids, eng, msgs = _setup(4)
    odd = ids[0]
    real_prepare = venue.prepare

    def prepare(aid, side, notional):
        t = real_prepare(aid, side, notional)
        if aid == odd:                           # Vest allows ~$360 of loss instead of $300
            move = (t.fail_price - t.ref_price) * 1.2
            t = dataclasses.replace(t, fail_price=t.ref_price + move)
        return t

    venue.prepare = prepare
    eng.tick()
    assert eng.halted is None and odd in eng.fail_mismatch
    eng.tick()
    assert len(eng.pairs) == 1 and odd not in eng.pairs[0].ids     # the others still trade
    alerts = [m for m in msgs if "Fail Price" in m]
    assert len(alerts) == 1 and "Skipping this account" in alerts[0] and "HALTED" not in alerts[0]
    [ev] = eng.ledger.events("fail_price_mismatch")
    assert ev["account"] == odd and ev["vest_loss_usd"] > ev["bot_loss_usd"]
    venue.t += timedelta(minutes=11)             # rechecked after 10 minutes, alerted only once
    venue.price = eng.pairs[0].entry * (1 + 0.3 * eng.pairs[0].d_sl)
    eng.tick()
    eng.tick()
    assert len([m for m in msgs if "Fail Price" in m]) == 1


def test_account_rules_logged_once_per_new_account():
    from vestbot.edge import EdgeVenue

    class _P:
        def on(self, *a):
            pass

    v = EdgeVenue(_P(), cfg=Config())
    logged = []
    v.emit = lambda kind, **d: logged.append((kind, d))
    cap = {"accounts": [dict(_row("eval-92", 1, "eval-92", "5500.00000000", "eval_purchase"),
                             plan_name="5K Eval", daily_loss_floor="4750.00000000")]}
    accts = parse_accounts(cap, {}, {})
    v._log_new_accounts(cap, accts)
    v._log_new_accounts(cap, accts)
    [(kind, d)] = logged
    assert kind == "account_rules" and d["plan_name"] == "5K Eval" and d["daily_loss_floor"] == "4750.00000000"
    assert d["parsed"]["floor"] == 4700 and d["max_drawdown_limit"] == "4700.00000000"


def test_fail_price_that_settles_on_the_recheck_trades_normally():
    import dataclasses
    cfg, venue, ids, eng, msgs = _setup(2)
    real_prepare, calls = venue.prepare, []

    def prepare(aid, side, notional):
        t = real_prepare(aid, side, notional)
        calls.append(aid)
        if aid == ids[0] and calls.count(aid) == 1:          # first read lagging
            t = dataclasses.replace(t, fail_price=t.ref_price + (t.fail_price - t.ref_price) * 1.2)
        return t

    venue.prepare = prepare
    eng.tick()
    assert len(eng.pairs) == 1 and not eng.fail_mismatch
    assert not any("Fail Price" in m for m in msgs)
    assert [e["account"] for e in eng.ledger.events("fail_price_recheck")] == [ids[0]]
