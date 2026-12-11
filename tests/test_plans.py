"""Eval plans with different goals (2026-12-03: "10% Goal" $5,500 target and "20% Goal" $6,000 target,
both a $300 stop) and the log of why free accounts were not paired."""
import tempfile
from datetime import date, datetime, timedelta

import pytest

from vestbot.config import Config
from vestbot.engine import Engine
from vestbot.ledger import Ledger
from vestbot.schedule import ET, Calendar
from vestbot.safety import Breakers, binom_cdf, poisson_binom_cdf
from vestbot.sim import SimVenue

START = datetime(2027, 1, 4, 10, 0, tzinfo=ET)       # Monday


def test_poisson_binomial_matches_the_binomial_for_one_plan():
    for k in (0, 5, 9, 14):
        assert poisson_binom_cdf(k, [0.37] * 40) == pytest.approx(binom_cdf(k, 40, 0.37))


def test_pass_rate_is_judged_per_plan():
    cfg = Config()
    old = Breakers(cfg, 0.37)
    new = Breakers(cfg, 0.37)
    for i in range(40):                         # 20% Goal plan: 9 passes in 40 is normal (~23%)
        old.record_eval(i < 9)
        new.record_eval(i < 9, 0.227)
    now = datetime(2027, 1, 4, 15)
    assert any("pass rate" in t for t in old.trips(now))        # judged as 10% Goal evals: halt
    assert not any("pass rate" in t for t in new.trips(now))
    for i in range(40):                         # far below even the 20% plan: still halts
        new.record_eval(False, 0.227)
    assert any("pass rate" in t and "expected" in t for t in new.trips(now))


def _setup(target, n=2, cal=None):
    cal = cal or Calendar(covers_until=date(2100, 1, 1))
    cfg = Config(control_dir=tempfile.mkdtemp())
    venue = SimVenue(START, cal, cfg, seed=7)
    ids = venue.buy(5000, n)
    for i in ids:
        venue.accounts[i].target = target
    led = Ledger()
    return cfg, venue, ids, led, Engine(cfg, venue, cal, led, notify=lambda m: None)


def test_each_eval_carries_its_own_expected_pass_chance():
    cfg, venue, ids, led, eng = _setup(6000.0)
    eng.tick()
    [ev] = led.events("pair_open")
    assert set(ev["p_pass"]) == set(ids)
    assert all(0.2 < p < 0.26 for p in ev["p_pass"].values())      # ~23% for the 20% Goal plan
    cfg2, venue2, ids2, led2, eng2 = _setup(5500.0)
    eng2.tick()
    assert all(0.33 < p < 0.4 for p in led2.events("pair_open")[0]["p_pass"].values())   # ~37%
    # replay after a restart restores them
    eng3 = Engine(cfg, venue, eng.cal, led, notify=lambda m: None)
    assert eng3.eval_expect == eng.eval_expect


def test_time_gate_skip_is_logged_once_per_account_with_the_figures():
    # a release 6 hours away: enough for a 10% Goal pair (~5 h needed), not a 20% Goal one (~12 h)
    cal = Calendar([("CPI", START + timedelta(hours=6))], covers_until=date(2100, 1, 1))
    cfg, venue, ids, led, eng = _setup(6000.0, cal=cal)
    eng.tick()
    eng.tick()
    eng.tick()
    assert not eng.pairs
    [ev] = led.events("entry_skipped")
    assert ev["reason"] == "not enough time before the next flat deadline" and set(ev["accounts"]) == set(ids)
    assert ev["needed_hours"] > ev["hours_available"] and ev["expected_hours"] > 0
    cfg, venue, ids, led, eng = _setup(5500.0, cal=cal)
    eng.tick()
    assert len(eng.pairs) == 1 and led.events("entry_skipped") == []


def test_odd_account_out_is_logged_once():
    cfg, venue, ids, led, eng = _setup(5500.0, n=3)
    eng.tick()
    venue.price = eng.pairs[0].entry * (1 + 0.3 * eng.pairs[0].d_sl)    # past the spacing rule
    eng.tick()
    eng.tick()
    skipped = led.events("entry_skipped")
    assert len(eng.pairs) == 1 and len(skipped) == 1 and skipped[0]["reason"] == "no eval partner free"


# ---- 20% Goal evals at their own size (opt-in: big_goal_leverage_k) ----------------------------
from vestbot.config import load
from vestbot.models import Account, Kind
from vestbot.pricing import leverage_for
from vestbot.rules import pick_pair


def _acct(aid, target, kind=Kind.EVAL, bal=5000.0):
    return Account(id=aid, kind=kind, size=5000, balance=bal, floor=4700, target=target)


def test_leverage_is_per_plan_and_off_by_default():
    off, on = Config(), Config(big_goal_leverage_k=15.0)
    big, small, fund = _acct("b", 6000.0), _acct("s", 5500.0), _acct("f", None, Kind.FUNDED)
    assert [leverage_for(a, off) for a in (big, small, fund)] == [7.5, 7.5, 7.5]
    assert [leverage_for(a, on) for a in (big, small, fund)] == [15.0, 7.5, 7.5]
    assert load("config-20goal.example.toml").big_goal_leverage_k == 15.0


def test_evals_pair_only_within_their_plan():
    a, b = _acct("a10", 5500.0), _acct("b20", 6000.0, bal=5000.5)
    assert pick_pair([a, b], 0.15) is None
    c = _acct("c20", 6000.0, bal=5001.0)
    assert set(x.id for x in pick_pair([a, b, c], 0.15)) == {"b20", "c20"}


def test_twenty_percent_pair_trades_75k_and_checks_the_fail_price_at_that_size():
    cal = Calendar(covers_until=date(2100, 1, 1))
    cfg = Config(control_dir=tempfile.mkdtemp(), big_goal_leverage_k=15.0)
    venue = SimVenue(START, cal, cfg, seed=7)
    ids = venue.buy(5000, 4)
    for i in ids[:2]:
        venue.accounts[i].target = 6000.0
    seen = []
    real = venue.prepare
    venue.prepare = lambda aid, side, notional: seen.append((aid, notional)) or real(aid, side, notional)
    led = Ledger()
    eng = Engine(cfg, venue, cal, led, notify=lambda m: None)
    eng.tick()
    p = eng.pairs[0]
    venue.price = p.entry * (1 + 0.3 * p.d_sl)
    eng.tick()
    assert len(eng.pairs) == 2 and not led.events("fail_price_mismatch")
    sizes = {frozenset(pp.ids): None for pp in eng.pairs}
    by_acct = dict(seen)
    assert {by_acct[i] for i in ids[:2]} == {75000.0} and {by_acct[i] for i in ids[2:]} == {37500.0}
    big = next(pp for pp in eng.pairs if set(pp.ids) == set(ids[:2]))
    assert abs(big.d_sl - (300 / 75000 - 1e-4)) < 1e-6          # stop half as far in price at 15x


def test_config_file_puts_every_eval_at_15x_and_leaves_funded_alone():
    cfg = load("config-20goal.example.toml")
    assert leverage_for(_acct("a10", 5500.0), cfg) == 15.0
    assert leverage_for(_acct("b20", 6000.0), cfg) == 15.0
    assert leverage_for(_acct("f", None, Kind.FUNDED), cfg) == 7.5
