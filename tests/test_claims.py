"""Claimable profit on funded accounts (2026-12-03, Account 86 at +$44.51): Vest's minimum claim is
$300. Below it the account pairs normally and no alert is sent; at or above it Adam is told once and
the account is held out of pairing until he claims."""
import tempfile
from datetime import date, datetime, timedelta

from vestbot.config import Config
from vestbot.engine import Engine
from vestbot.ledger import Ledger
from vestbot.models import Account, Kind
from vestbot.schedule import ET, Calendar
from vestbot.sim import SimVenue

START = datetime(2027, 1, 4, 10, 0, tzinfo=ET)       # Monday


def _setup(balances):
    cal = Calendar(covers_until=date(2100, 1, 1))
    cfg = Config(control_dir=tempfile.mkdtemp())
    venue = SimVenue(START, cal, cfg, seed=7)
    for i, b in enumerate(balances):
        aid = f"F{i}"
        venue.accounts[aid] = Account(id=aid, kind=Kind.FUNDED, size=5000, balance=b, floor=4700)
    msgs = []
    led = Ledger()
    return cfg, cal, venue, led, Engine(cfg, venue, cal, led, notify=msgs.append), msgs


def _claim_alerts(msgs):
    return [m for m in msgs if "to claim" in m]


def test_default_minimum_is_vests_300():
    assert Config().claim_min_usd == 300.0


def test_small_profit_pairs_normally_without_an_alert():
    cfg, cal, venue, led, eng, msgs = _setup([5044.51, 5000.0])
    eng.tick()
    assert len(eng.pairs) == 1 and "F0" in eng.pairs[0].ids
    assert _claim_alerts(msgs) == []


def test_claimable_profit_alerts_once_and_holds_the_account_out():
    cfg, cal, venue, led, eng, msgs = _setup([5306.62, 5000.0, 5000.0])
    eng.tick()
    eng.tick()
    assert len(_claim_alerts(msgs)) == 1 and "$306.62 to claim" in _claim_alerts(msgs)[0]
    assert all("F0" not in p.ids for p in eng.pairs)
    # a restart reads the ledger: no second alert for the same unclaimed payout
    msgs2 = []
    eng2 = Engine(cfg, venue, cal, led, notify=msgs2.append)
    eng2.tick()
    assert _claim_alerts(msgs2) == []


def test_after_the_claim_it_pairs_again_and_a_later_payout_alerts_again():
    cfg, cal, venue, led, eng, msgs = _setup([5306.62, 5000.0])
    eng.tick()
    assert not eng.pairs and len(_claim_alerts(msgs)) == 1      # the only partner is F0: nothing to pair
    venue.accounts["F0"].balance = 5000.0                       # Adam claimed
    eng.tick()                                                  # no wait now: the page is reloaded first
    assert len(led.events("claim_seen")) == 1
    assert len(eng.pairs) == 1 and "F0" in eng.pairs[0].ids
    assert len(_claim_alerts(msgs)) == 1
    # later the account is back above the minimum and flat: told again
    for p in eng.pairs:
        p.closed_at = START
    eng.pairs = []
    for a in venue.accounts.values():
        a.position = None
    venue.accounts["F0"].balance = 5320.0
    eng.tick()
    assert len(_claim_alerts(msgs)) == 2 and "$320.00 to claim" in _claim_alerts(msgs)[1]


# ---- buffer: a funded win must be claimable, net of costs (Account 83: $303.75 TP -> $298.11) --
from vestbot.pricing import funded_goal


def test_funded_goal_clears_the_claim_minimum_with_a_buffer():
    cfg = Config()
    need = cfg.claim_min_usd + cfg.claim_buffer_usd + cfg.funded_exit_allowance_usd
    fresh = Account(id="a", kind=Kind.FUNDED, size=5000, balance=5000.0, floor=4700)
    assert funded_goal(fresh, need) == 5000 + need == 5319.0          # was 5300: the partner's $300 stop
    richer = Account(id="b", kind=Kind.FUNDED, size=5000, balance=5069.69, floor=4700)
    assert funded_goal(richer, need) == 5069.69 + 369.69              # its own room is already larger


def test_funded_take_profit_is_sized_to_the_buffered_goal():
    cfg, cal, venue, led, eng, msgs = _setup([5000.0, 5000.0])
    eng.tick()
    [ev] = led.events("pair_open")
    p = eng.pairs[0]
    notional = cfg.leverage_k * 5000
    gross_tp_usd = (ev["tp_long"] / p.entry - 1) * notional
    assert gross_tp_usd >= cfg.claim_min_usd + cfg.claim_buffer_usd + cfg.funded_exit_allowance_usd


def _near(msgs):
    return [m for m in msgs if "close to payout" in m]


def test_close_to_payout_is_held_out_with_one_alert():
    cfg, cal, venue, led, eng, msgs = _setup([5298.11, 5000.0, 5000.0])
    eng.tick()
    eng.tick()
    assert all("F0" not in p.ids for p in eng.pairs) and len(eng.pairs) == 1
    [m] = _near(msgs)
    assert "$298.11 profit" in m and "$1.89 short" in m and _claim_alerts(msgs) == []
    msgs2 = []
    Engine(cfg, venue, cal, led, notify=msgs2.append).tick()          # restart: not repeated
    assert _near(msgs2) == []


def test_near_payout_band_edges():
    cfg, cal, venue, led, eng, msgs = _setup([5199.99, 5000.0])
    eng.tick()
    assert len(eng.pairs) == 1 and "F0" in eng.pairs[0].ids and _near(msgs) == []   # under $200: trades
    cfg, cal, venue, led, eng, msgs = _setup([5200.0, 5000.0])
    eng.tick()
    assert not eng.pairs and len(_near(msgs)) == 1                                  # $200: held
    venue.accounts["F0"].balance = 5301.0                                           # topped up by hand
    eng.tick()
    assert len(_claim_alerts(msgs)) == 1 and not eng.pairs
    venue.accounts["F0"].balance = 5000.0                                           # claimed
    eng.tick()
    venue.t += timedelta(minutes=cfg.claim_settle_minutes)
    eng.tick()
    assert len(eng.pairs) == 1


def test_a_claimed_account_gets_a_fresh_page_before_its_next_order():
    # Adam, 2026-12-10: refresh the page after a claim instead of waiting
    cfg, cal, venue, led, eng, msgs = _setup([5322.0, 5000.0, 5000.0, 5000.0])
    reloads = []
    venue.reload_page = lambda: reloads.append(venue.t)
    eng.tick()
    assert len(eng.pairs) == 1 and reloads == []
    venue.accounts["F0"].balance = 5000.0                                # Adam claims
    eng.tick()
    assert len(eng.pairs) == 2 and set(eng.pairs[1].ids) == {"F0", "F3"} and len(reloads) == 1
    assert led.events("page_reloaded")[0]["accounts"] == ["F0"]


def test_a_just_claimed_account_waits_then_pairs():
    # 2026-12-08 18:27 and 19:17: the first Buy right after a claim sent no order (optional wait)
    cfg, cal, venue, led, eng, msgs = _setup([5322.0, 5000.0, 5000.0, 5000.0])
    cfg.claim_settle_minutes = 5.0
    eng.tick()
    assert len(eng.pairs) == 1 and "F0" not in eng.pairs[0].ids          # F3 is left without a partner
    venue.accounts["F0"].balance = 5000.0                                # Adam claims
    eng.tick()
    assert len(eng.pairs) == 1                                           # F0 waits
    venue.t += timedelta(minutes=cfg.claim_settle_minutes - 1)
    eng.tick()
    assert len(eng.pairs) == 1
    venue.t += timedelta(minutes=1)
    eng.tick()
    assert len(eng.pairs) == 2 and set(eng.pairs[1].ids) == {"F0", "F3"}


def test_a_claimed_and_repaired_account_alerts_again_after_a_restart():
    cfg, cal, venue, led, eng, msgs = _setup([5306.62, 5000.0])
    eng.tick()
    venue.accounts["F0"].balance = 5000.0                       # claimed
    eng.tick()
    venue.t += timedelta(minutes=cfg.claim_settle_minutes)
    eng.tick()
    assert len(eng.pairs) == 1
    for a in venue.accounts.values():                           # that pair ends; F0 has a new payout
        a.position = None
    venue.accounts["F0"].balance = 5310.0
    msgs2 = []
    eng2 = Engine(cfg, venue, cal, led, notify=msgs2.append)   # restart in between
    eng2.pairs = []
    eng2.tick()
    assert len(_claim_alerts(msgs2)) == 1 and "$310.00 to claim" in _claim_alerts(msgs2)[0]
