"""Adam, 2026-12-08: when one leg of a funded pair fails (or closes early), the surviving funded
partner gets a stop at breakeven + $10 net of fees, keeping its take-profit."""
import tempfile
from datetime import date, datetime

from vestbot.config import Config
from vestbot.engine import Engine
from vestbot.ledger import Ledger
from vestbot.models import FAILED, Account, Kind, Side
from vestbot.pricing import be_plus_stop
from vestbot.schedule import ET, Calendar
from vestbot.sim import SimVenue

START = datetime(2027, 1, 4, 10, 0, tzinfo=ET)


def test_be_plus_stop_price():
    # 158 on 2026-12-08: long 1.4072 @ 26,648.50 ($37,500): +$10 net of 2 x $0.94 fees = +8.44 pts
    long_stop = be_plus_stop(Side.LONG, 26648.5, 37500, 10.0, 0.000025)
    assert long_stop == 26657.0
    short_stop = be_plus_stop(Side.SHORT, 26604.0, 37500, 10.0, 0.000025)
    assert short_stop == 26595.5
    for side, stop, entry in ((Side.LONG, long_stop, 26648.5), (Side.SHORT, short_stop, 26604.0)):
        qty = 37500 / entry
        assert side.sign * (stop - entry) * qty - 2 * 0.000025 * 37500 >= 10.0


def _setup(**cfg):
    cal = Calendar(covers_until=date(2100, 1, 1))
    c = Config(control_dir=tempfile.mkdtemp(), **cfg)
    venue = SimVenue(START, cal, c, seed=7)
    for i in range(2):
        venue.accounts[f"F{i}"] = Account(id=f"F{i}", kind=Kind.FUNDED, size=5000, balance=5000.0, floor=4700)
    msgs, led = [], Ledger()
    eng = Engine(c, venue, cal, led, notify=msgs.append)
    eng.tick()
    assert len(eng.pairs) == 1
    return venue, led, eng, msgs


def _fail(venue, aid):
    a = venue.accounts[aid]
    a.position, a.balance, a.active = None, 4700.0, False


def test_partner_of_a_failed_funded_leg_gets_the_stop():
    venue, led, eng, msgs = _setup()
    p = eng.pairs[0]
    loser, survivor = p.short_id, p.long_id
    venue.price = p.entry * 1.002                  # survivor (long) in profit, not yet at its TP
    _fail(venue, loser)
    eng.tick()
    assert p.outcomes[loser] == FAILED
    pos = venue.accounts[survivor].position
    want = be_plus_stop(Side.LONG, pos.entry, pos.notional, 10.0, 0.000025)
    assert pos.sl == want and pos.tp is not None
    [ev] = led.events("be_stop")
    assert ev["account"] == survivor and ev["stop"] == want
    assert any("breakeven + $10" in m for m in msgs)
    eng.tick()
    assert len(led.events("be_stop")) == 1         # once


def test_price_already_past_the_stop_alerts_instead():
    venue, led, eng, msgs = _setup()
    p = eng.pairs[0]
    venue.price = p.entry * 0.999                  # long survivor below its entry
    _fail(venue, p.short_id)
    eng.tick()
    assert not led.events("be_stop") and len(led.events("be_stop_skipped")) == 1
    assert any("ACTION NEEDED" in m and "already past" in m for m in msgs)


def test_venue_failure_alerts_with_the_price_to_set_by_hand():
    venue, led, eng, msgs = _setup()
    p = eng.pairs[0]
    venue.price = p.entry * 1.002

    def boom(aid, price):
        raise RuntimeError("editor not mapped")
    venue.set_position_sl = boom
    _fail(venue, p.short_id)
    eng.tick()
    assert len(led.events("be_stop_failed")) == 1
    assert any("ACTION NEEDED" in m and "by hand" in m for m in msgs)


def test_off_when_configured_zero():
    venue, led, eng, msgs = _setup(funded_be_stop_usd=0.0)
    p = eng.pairs[0]
    venue.price = p.entry * 1.002
    _fail(venue, p.short_id)
    eng.tick()
    assert not led.events("be_stop") and not led.events("be_stop_skipped")


def test_a_failed_stop_is_retried_on_later_ticks_then_lands():
    venue, led, eng, msgs = _setup()
    p = eng.pairs[0]
    venue.price = p.entry * 1.002
    real, calls = venue.set_position_sl, []

    def flaky(aid, price):
        calls.append(aid)
        if len(calls) < 2:
            raise TimeoutError("toast intercepts pointer events")
        return real(aid, price)
    venue.set_position_sl = flaky
    _fail(venue, p.short_id)
    eng.tick()
    assert len(led.events("be_stop_failed")) == 1
    assert any("ACTION NEEDED" in m and "retry" in m for m in msgs)
    eng.tick()
    assert len(led.events("be_stop")) == 1 and venue.accounts[p.long_id].position.sl is not None
    eng.tick()
    assert len(calls) == 2                         # done: no more tries


def test_gives_up_after_the_configured_tries_with_two_alerts():
    venue, led, eng, msgs = _setup()
    p = eng.pairs[0]
    venue.price = p.entry * 1.002

    def boom(aid, price):
        raise TimeoutError("toast")
    venue.set_position_sl = boom
    _fail(venue, p.short_id)
    for _ in range(6):
        eng.tick()
    assert len(led.events("be_stop_failed")) == 3
    alerts = [m for m in msgs if "could not set its stop" in m]
    assert len(alerts) == 2 and "Giving up" in alerts[-1]


def test_a_stop_set_by_hand_stops_the_retries():
    venue, led, eng, msgs = _setup()
    p = eng.pairs[0]
    venue.price = p.entry * 1.002
    calls = []

    def boom(aid, price):
        calls.append(aid)
        raise TimeoutError("toast")
    venue.set_position_sl = boom
    _fail(venue, p.short_id)
    eng.tick()
    venue.accounts[p.long_id].position.sl = p.entry + 10     # Adam sets it on Vest
    eng.tick()
    eng.tick()
    assert len(calls) == 1 and len(led.events("be_stop_present")) == 1


# ---- pairs Adam opens by hand (2026-12-08: 167 long / 170 short, 167 failed, 170 had no stop) ----
from vestbot.models import Position


def _manual(balances=(5000.0, 5000.0, 5000.0)):
    cal = Calendar(covers_until=date(2100, 1, 1))
    c = Config(control_dir=tempfile.mkdtemp())
    venue = SimVenue(START, cal, c, seed=7)
    for i, b in enumerate(balances):
        venue.accounts[f"M{i}"] = Account(id=f"M{i}", kind=Kind.FUNDED, size=5000, balance=b, floor=4700)
    p0 = venue.price
    venue.accounts["M0"].position = Position(Side.LONG, 63045.0, p0 + 1, tp=p0 + 133, sl=None)
    venue.accounts["M1"].position = Position(Side.SHORT, 63040.0, p0 - 1, tp=p0 - 132, sl=None)
    msgs, led = [], Ledger()
    eng = Engine(c, venue, cal, led, notify=msgs.append)
    eng.tick()
    return venue, led, eng, msgs


def test_a_hand_opened_pair_is_recognised_and_left_alone():
    venue, led, eng, msgs = _manual()
    assert eng.manual_pairs["M0"][0] == "M1" and eng.manual_pairs["M1"][0] == "M0"
    assert any("hedging each other" in m for m in msgs)
    assert all(not ({"M0", "M1"} & set(p.ids)) for p in eng.pairs)
    assert venue.accounts["M0"].position.sl is None and venue.accounts["M1"].position.sl is None


def test_when_one_hand_opened_leg_fails_the_other_gets_the_stop():
    venue, led, eng, msgs = _manual()
    pos = venue.accounts["M1"].position
    venue.price = pos.entry - 50                      # short survivor in profit
    a = venue.accounts["M0"]
    a.position, a.balance, a.active = None, 4700.0, False
    eng.tick()
    want = be_plus_stop(Side.SHORT, pos.entry, pos.notional, 10.0, 0.000025)
    assert venue.accounts["M1"].position.sl == want
    assert len(led.events("be_stop")) == 1 and len(led.events("manual_leg_closed")) == 1
    eng.tick()
    assert len(led.events("be_stop")) == 1 and not eng.manual_pairs


def test_a_hand_opened_leg_at_its_take_profit_leaves_the_other_alone():
    venue, led, eng, msgs = _manual()
    a = venue.accounts["M0"]
    a.position, a.balance = None, 5310.0
    eng.tick()
    assert not led.events("be_stop") and not led.events("be_stop_skipped") and not eng.manual_pairs


def test_no_identifiable_partner_means_no_stop_and_an_alert():
    venue2, led2, eng2, msgs2 = _manual()
    venue2.accounts["M1"].position = None
    eng3 = Engine(eng2.cfg, venue2, eng2.cal, Ledger(), notify=(out := []).append)
    eng3.tick()
    assert not eng3.manual_pairs and any("NOT get a breakeven stop" in m for m in out)
