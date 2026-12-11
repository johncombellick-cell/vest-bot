"""No new pairs around the US cash open (2026-12-04: entries at 9:21-9:32 ET filled 2-3 bp a leg and
tripped the cost breaker). Weekdays 09:25-09:45 ET by default; holding and closing are unaffected."""
import tempfile
from datetime import date, datetime

from vestbot.config import Config
from vestbot.engine import Engine
from vestbot.ledger import Ledger
from vestbot.models import Account, Kind
from vestbot.schedule import ET, Calendar
from vestbot.sim import SimVenue


def _engine(at, **cfg_kw):
    cal = Calendar(covers_until=date(2100, 1, 1))
    cfg = Config(control_dir=tempfile.mkdtemp(), **cfg_kw)
    venue = SimVenue(at, cal, cfg, seed=7)
    for aid in ("F0", "F1"):
        venue.accounts[aid] = Account(id=aid, kind=Kind.FUNDED, size=5000, balance=5000.0, floor=4700)
    led = Ledger()
    return Engine(cfg, venue, cal, led, notify=lambda m: None), led


def test_default_window():
    c = Config()
    assert (c.open_no_entry_start, c.open_no_entry_end) == ("09:25", "09:45")


def test_no_entries_inside_the_window_and_logged_once():
    eng, led = _engine(datetime(2027, 1, 4, 9, 30, tzinfo=ET))        # Monday 9:30
    assert eng._entry_block(datetime(2027, 1, 4, 9, 30, tzinfo=ET), True).startswith("US cash open")
    eng.tick()
    eng.tick()
    assert eng.pairs == []
    skips = [e for e in led.events("entry_skipped") if "US cash open" in e["reason"]]
    assert len(skips) == 1


def test_edges_and_weekend():
    eng, _ = _engine(datetime(2027, 1, 4, 10, 0, tzinfo=ET))
    blk = lambda *hm, day=4: eng._entry_block(datetime(2027, 1, day, *hm, tzinfo=ET), True)
    assert blk(9, 24) is None
    assert blk(9, 25) is not None
    assert blk(9, 44) is not None
    assert blk(9, 45) is None
    assert blk(9, 30, day=10) is not None                             # next Monday
    assert eng._open_window_block(datetime(2027, 1, 9, 9, 30, tzinfo=ET)) is None   # Saturday


def test_pairs_open_after_the_window():
    eng, _ = _engine(datetime(2027, 1, 4, 9, 45, tzinfo=ET))
    eng.tick()
    assert len(eng.pairs) == 1


def test_can_be_turned_off():
    eng, _ = _engine(datetime(2027, 1, 4, 9, 30, tzinfo=ET), open_no_entry_start="", open_no_entry_end="")
    eng.tick()
    assert len(eng.pairs) == 1
