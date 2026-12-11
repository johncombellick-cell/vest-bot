"""Entry costs are measured per pair (spread across both legs), and each fill is logged once."""
from datetime import datetime, timezone

import pytest

from vestbot.config import Config
from vestbot.edge import EdgeVenue
from vestbot.engine import Engine
from vestbot.ledger import Ledger
from vestbot.models import Side
from vestbot.safety import Breakers, pair_leg_cost
from vestbot.schedule import Calendar
from vestbot.venue import Fill, Ticket

FEE = 0.25e-4      # NQ 0.0025%
N = 37500.0


def _pair(long_px, short_px, ref_long, ref_short):
    return [Fill("L", Side.LONG, long_px, N, FEE * N, ref_long),
            Fill("S", Side.SHORT, short_px, N, FEE * N, ref_short)]


def _breakers(pairs):
    b = Breakers(Config(), 0.4)
    for p in pairs:
        b.record_pair(p)
    return b


NOW = datetime(2027, 1, 4, 15, tzinfo=timezone.utc)


def test_market_drift_between_ref_and_click_is_not_a_cost():
    # both legs filled 3 bp away from a reference read ~5 s earlier, but at the same price:
    # the pair paid no spread. The old per-leg |fill/ref - 1| would read ~6.5 bp round trip.
    b = _breakers([_pair(10003.0, 10003.0, 10000.0, 10000.0)] * 10)
    assert b.round_trip_cost() == pytest.approx(2 * FEE)
    assert b.trips(NOW) == []


def test_a_genuinely_wide_spread_trips_the_breaker():
    # long bought 2 bp above the short's price every time: 1 bp per leg + fee -> 2.5 bp round trip
    b = _breakers([_pair(10001.0, 9999.0, 10000.0, 10000.0)] * 10)
    assert b.round_trip_cost() == pytest.approx(2 * (1e-4 + FEE), rel=1e-3)
    assert any("round-trip cost" in t for t in b.trips(NOW))


def test_needs_the_minimum_sample_before_judging():
    b = _breakers([_pair(10001.0, 9999.0, 10000.0, 10000.0)] * 9)     # 18 fills < 20
    assert b.round_trip_cost() is None and b.trips(NOW) == []


# The three live pairs of 2026-12-02 (fill price, ref price)
LIVE = [_pair(27497.75, 27497.25, 27498.0, 27496.25),
        _pair(27433.75, 27434.00, 27437.25, 27435.0),
        _pair(27373.75, 27378.50, 27377.0, 27375.25)]


def test_live_pairs_read_about_the_fee():
    per_leg = [pair_leg_cost(p) for p in LIVE]
    assert per_leg[0] == pytest.approx(0.25e-4 + 0.5 * 0.5 / 27497.5, rel=1e-3)
    assert max(per_leg) < 0.75e-4 / 2              # every pair well inside the 1.5 bp round-trip limit


def test_replay_recomputes_pair_costs_from_an_old_ledger():
    led = Ledger()
    for i, p in enumerate(LIVE):
        for f in p:
            # old ledgers stored leg_cost = |fill/ref - 1| + fee; replay must ignore it
            led.log(NOW, "fill", account=f"{f.account_id}{i}", side=f.side.value, price=f.price,
                    ref_price=f.ref_price, fee=f.fee, notional=f.notional, leg_cost=9.9)
        led.log(NOW, "pair_open", pair=i + 1)
    eng = Engine(Config(), venue=None, calendar=Calendar(), ledger=led, notify=lambda m: None)
    assert list(eng.breakers.leg_costs) == pytest.approx([pair_leg_cost(p) for p in LIVE for _ in p])


class _Page:
    def on(self, *a):
        pass


def test_each_fill_is_logged_once_when_leg_one_is_read_again():
    v = EdgeVenue(_Page(), cfg=Config())
    logged = []
    v.emit = lambda kind, **d: logged.append((kind, d.get("account")))
    v.refresh_data = lambda: None
    v.seen.bodies["/v3/positions/opened"] = {"positions": [
        {"accountId": "a", "symbol": "NDX-USD-PERP", "side": "long", "quantity": "1.3638",
         "openPrice": "27497.75", "fee": "0.94"},
        {"accountId": "b", "symbol": "NDX-USD-PERP", "side": "short", "quantity": "1.3637",
         "openPrice": "27497.25", "fee": "0.94"}]}
    t1 = Ticket("a", Side.LONG, N, 27498.0, 27278.64)
    t2 = Ticket("b", Side.SHORT, N, 27496.25, 27716.47)
    v.fills_logged = set()                       # what submit_pair does at its start
    assert len(v._collect_fills([t1])) == 1       # fallback: confirm leg 1 before leg 2
    assert len(v._collect_fills([t1, t2])) == 2   # both legs afterwards
    assert [k for k in logged if k[0] == "fill"] == [("fill", "a"), ("fill", "b")]
