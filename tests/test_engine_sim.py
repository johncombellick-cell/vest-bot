"""End-to-end: the engine trading the simulated Vest, with rule checks at every step."""
import os
import tempfile
from datetime import date, datetime, timedelta

import pytest

from vestbot.config import Config
from vestbot.engine import Engine
from vestbot.ledger import Ledger
from vestbot.models import Kind, Position, Side
from vestbot.schedule import ET, Calendar
from vestbot.sim import SimVenue, run_sim

START = datetime(2027, 1, 4, 10, 0, tzinfo=ET)       # Monday


def _cfg(**kw):
    return Config(control_dir=tempfile.mkdtemp(), **kw)


def test_rules_hold_at_every_step():
    cal = Calendar([("CPI", datetime(2027, 1, 6, 8, 30)), ("FOMC", datetime(2027, 1, 13, 14, 0))],
                   covers_until=date(2100, 1, 1))
    cfg = _cfg(gate_multiplier=0.0, min_lead_hours=0.0)   # trade right up to each deadline, so flattening is exercised
    seen = {"flat_checks": 0}

    def check(venue, eng):
        open_ids = {a.id for a in venue.accounts.values() if a.position is not None}
        if cal.flat_window_at(venue.t):
            assert not open_ids, f"position open during a flat window at {venue.t}"
            seen["flat_checks"] += 1
        assert open_ids <= eng.busy_ids(), "a position exists outside a pair (e.g. a funded account trading alone)"
        first_leg = sum(p.first_leg() for p in eng.pairs if p.kind is Kind.EVAL)
        assert first_leg <= cfg.max_open_first_leg_pairs

    res = run_sim(days=14, evals=300, seed=3, cfg=cfg, calendar=cal, check=check)
    assert seen["flat_checks"] > 0                                   # the windows were actually exercised
    assert res["interrupted legs"] > 0                                # and something had to be closed for them
    assert res["closest eval entry (x drawdown)"] >= 0.25            # the $75 rule, at every entry
    assert res["funded rounds won"] >= res["funded rounds"] - 2
    assert res["halted"] is None


def test_default_gate_rarely_needs_to_flatten():
    cal = Calendar([("CPI", datetime(2027, 1, 6, 8, 30))], covers_until=date(2100, 1, 1))
    res = run_sim(days=7, evals=300, seed=3, cfg=_cfg(), calendar=cal)
    assert res["interrupted legs"] <= 4
    assert res["evaluations resolved"] >= 250


def test_pass_rate_matches_model():
    res = run_sim(days=30, evals=800, seed=11)
    assert res["evaluations resolved"] > 600
    assert res["pass rate"] == pytest.approx(res["expected pass rate"], abs=0.045)


def _engine(cfg, venue, cal, ledger=None):
    msgs = []
    return Engine(cfg, venue, cal, ledger or Ledger(), notify=msgs.append), msgs


def test_failed_entry_closes_the_filled_leg_and_halts_after_two():
    cal, cfg = Calendar(covers_until=date(2100, 1, 1)), _cfg()
    venue = SimVenue(START, cal, cfg, seed=1)
    venue.buy(5000, 10)
    eng, msgs = _engine(cfg, venue, cal)
    venue.reject_second_leg_once = True
    eng.tick()
    assert all(a.position is None for a in venue.accounts.values())   # the filled leg was closed
    assert any("Pair entry failed" in m for m in msgs)
    for _ in range(200):                                              # move away from the first entry price
        venue.step()
    venue.reject_second_leg_once = True
    eng.tick()
    eng.tick()
    assert eng.halted and "failed pair entries" in eng.halted
    n_open = sum(a.position is not None for a in venue.accounts.values())
    for _ in range(500):
        venue.step()
        eng.tick()
    assert sum(a.position is not None for a in venue.accounts.values()) <= n_open   # no new pairs while halted


def test_leaves_manual_positions_alone():
    cal, cfg = Calendar(covers_until=date(2100, 1, 1)), _cfg()
    venue = SimVenue(START, cal, cfg, seed=2)
    ids = venue.buy(5000, 3)
    venue.accounts[ids[0]].position = Position(Side.LONG, 37500, venue.price, venue.price * 1.02, venue.price * 0.99)
    eng, msgs = _engine(cfg, venue, cal)
    eng.tick()
    assert ids[0] in eng.unmanaged
    assert all(ids[0] not in p.ids for p in eng.pairs)
    assert any("did not open" in m for m in msgs)


def test_stop_and_flatten_files():
    cal, cfg = Calendar(covers_until=date(2100, 1, 1)), _cfg()
    venue = SimVenue(START, cal, cfg, seed=4)
    venue.buy(5000, 10)
    eng, _ = _engine(cfg, venue, cal)
    open(os.path.join(cfg.control_dir, "STOP"), "w").close()
    eng.tick()
    assert not eng.pairs
    os.remove(os.path.join(cfg.control_dir, "STOP"))
    eng.tick()
    assert eng.pairs
    open(os.path.join(cfg.control_dir, "FLATTEN"), "w").close()
    eng.tick()
    assert all(a.position is None for a in venue.accounts.values())


def test_restart_keeps_track_of_open_pairs():
    cal, cfg = Calendar(covers_until=date(2100, 1, 1)), _cfg()
    venue = SimVenue(START, cal, cfg, seed=5)
    venue.buy(5000, 10)
    path = os.path.join(cfg.control_dir, "ledger.sqlite")
    eng, _ = _engine(cfg, venue, cal, Ledger(path))
    eng.tick()
    assert len(eng.pairs) == 1
    eng2, msgs = _engine(cfg, venue, cal, Ledger(path))   # bot restarted
    eng2.tick()
    assert [p.id for p in eng2.pairs] == [eng.pairs[0].id]
    assert not eng2.unmanaged and not msgs


def test_funded_legs_need_a_take_profit_only():
    """Funded legs carry a take-profit and no stop (Vest closes the account at its drawdown):
    on a venue that says so, a missing stop is fine and a missing take-profit still closes the pair."""
    from vestbot.models import Pair
    cal, cfg = Calendar(covers_until=date(2100, 1, 1)), _cfg()
    venue = SimVenue(START, cal, cfg, seed=5)
    ids = venue.buy(5000, 2)
    venue.funded_tp_only = True
    eng, _ = _engine(cfg, venue, cal)
    px = venue.price
    venue.accounts[ids[0]].position = Position(Side.LONG, 37500, px, px * 1.01, None)
    venue.accounts[ids[1]].position = Position(Side.SHORT, 37500, px, px * 0.99, None)
    p = Pair(id=99, kind=Kind.FUNDED, long_id=ids[0], short_id=ids[1], entry=px, d_sl=0.01, opened_at=START)
    eng.pairs.append(p)
    eng._check_brackets(dict(venue.accounts), START)
    assert p.is_open
    venue.accounts[ids[1]].position.tp = None
    eng._check_brackets(dict(venue.accounts), START)
    assert p.is_open                     # one read without the TP: it may be firing (Account 201)
    eng._check_brackets(dict(venue.accounts), START)
    assert not p.is_open                 # still missing on the next tick: closed
