"""2026-12-08: funded legs closed at market for a few dollars (158 +$6.37 at 14:59, 166's funded
+$12.58 at 15:04) were counted as wins; their partners (154, 163) were left as one-way shorts with
nothing covering their loss. A funded leg is a win only near its take-profit; otherwise Adam is told
at once which account is unhedged, and that account stays out of new pairs until it closes."""
import tempfile
from datetime import date, datetime

from vestbot.config import Config
from vestbot.engine import Engine
from vestbot.ledger import Ledger
from vestbot.models import FLAT, WON, Account, Kind
from vestbot.schedule import ET, Calendar
from vestbot.sim import SimVenue

START = datetime(2027, 1, 4, 10, 0, tzinfo=ET)


def _setup(n=2):
    cal = Calendar(covers_until=date(2100, 1, 1))
    cfg = Config(control_dir=tempfile.mkdtemp())
    venue = SimVenue(START, cal, cfg, seed=7)
    for i in range(n):
        venue.accounts[f"F{i}"] = Account(id=f"F{i}", kind=Kind.FUNDED, size=5000, balance=5000.0, floor=4700)
    msgs, led = [], Ledger()
    eng = Engine(cfg, venue, cal, led, notify=msgs.append)
    eng.tick()
    assert len(eng.pairs) == 1
    return cfg, venue, led, eng, msgs


def _close_by_hand(venue, aid, gain):
    a = venue.accounts[aid]
    a.position = None
    a.balance = 5000.0 + gain


def test_small_gain_is_not_a_win_and_the_partner_is_flagged():
    cfg, venue, led, eng, msgs = _setup()
    p = eng.pairs[0]
    closed, partner = p.long_id, p.short_id
    _close_by_hand(venue, closed, 6.37)
    eng.tick()
    assert p.outcomes[closed] == FLAT
    alerts = [m for m in msgs if "not at its take-profit" in m]
    assert len(alerts) == 1 and partner in alerts[0] and "short" in alerts[0] and "TP" in alerts[0]
    [ev] = led.events("leg_closed_early")
    assert ev["partner"] == partner and abs(ev["gain"] - 6.37) < 2 and ev["partner_fail"] is not None
    eng.tick()
    assert len([m for m in msgs if "not at its take-profit" in m]) == 1          # once
    assert p.leg_open(partner)                                     # still managed, not re-paired
    assert all(partner not in q.ids for q in eng.pairs if q is not p)


def test_a_take_profit_size_gain_is_still_a_win():
    cfg, venue, led, eng, msgs = _setup()
    p = eng.pairs[0]
    _close_by_hand(venue, p.long_id, 320.23)
    eng.tick()
    assert p.outcomes[p.long_id] == WON
    assert not [m for m in msgs if "unhedged" in m] and not led.events("leg_closed_early")


def test_threshold_is_80_percent_of_the_claim_minimum():
    assert Config().funded_win_min_frac == 0.8
    cfg, venue, led, eng, msgs = _setup()
    p = eng.pairs[0]
    _close_by_hand(venue, p.long_id, 239.0)                        # < 240
    eng.tick()
    assert p.outcomes[p.long_id] == FLAT


# ---- 2026-12-04..12-10: take-profits claimed before the bot read them were booked as "flat" ----
def test_a_take_profit_claimed_before_the_bot_reads_it_is_a_win():
    cfg, venue, led, eng, msgs = _setup()
    eng.tick()                                                       # the bot has seen the positions
    p = eng.pairs[0]
    winner, loser = p.long_id, p.short_id
    venue.price = venue.accounts[winner].position.tp + 1
    lo = venue.accounts[loser]
    lo.position, lo.balance, lo.active = None, 4700.0, False          # partner failed
    _close_by_hand(venue, winner, 0.0)                               # TP hit, Adam claimed: $5,000.00
    eng.tick()
    assert p.outcomes[winner] == WON
    [ev] = led.events("win_from_claim")
    assert ev["account"] == winner and ev["est_payout"] > 250
    assert not any("closed at" in m for m in msgs)                   # no "closed early" alarm


def test_a_market_close_back_at_the_account_size_with_the_partner_open_stays_flat():
    cfg, venue, led, eng, msgs = _setup()
    p = eng.pairs[0]
    venue.price = p.entry                                            # nowhere near either TP
    _close_by_hand(venue, p.long_id, 0.0)
    eng.tick()
    assert p.outcomes[p.long_id] == FLAT and not led.events("win_from_claim")


def test_new_pairs_are_tagged_with_time_and_spacing():
    cal = Calendar(covers_until=date(2100, 1, 1))
    cfg = Config(control_dir=tempfile.mkdtemp())
    venue = SimVenue(START, cal, cfg, seed=7)
    for i in range(4):
        venue.accounts[f"F{i}"] = Account(id=f"F{i}", kind=Kind.FUNDED, size=5000, balance=5000.0, floor=4700)
    led = Ledger()
    eng = Engine(cfg, venue, cal, led, notify=lambda m: None)
    eng.tick()
    opens = led.events("pair_open")
    assert len(opens) == 2
    assert opens[0]["opened_et"].endswith("10:00:00") and opens[0]["spacing_pts"] is None
    assert opens[1]["open_pairs_before"] == 1 and opens[1]["spacing_pts"] is not None
    assert opens[1]["prev_spacing_pts"] is not None and "opened_utc" in opens[1]


def test_the_close_record_keeps_the_last_seen_take_profit():
    # 2026-12-10: Adam had moved several funded TPs by hand; the ledger could not show which
    cfg, venue, led, eng, msgs = _setup()
    eng.tick()
    p = eng.pairs[0]
    pos = venue.accounts[p.long_id].position
    pos.tp = pos.entry + 100                                         # edited by hand on Vest
    eng.tick()
    _close_by_hand(venue, p.long_id, 330.0)
    eng.tick()
    [ev] = [e for e in led.events("leg_closed") if e["account"] == p.long_id]
    assert ev["last_tp"] == pos.entry + 100 and ev["last_entry"] == pos.entry
