from datetime import date, datetime, timedelta

import pytest

from vestbot.config import Config
from vestbot.models import Account, Kind, Pair, Side
from vestbot.pricing import bracket, expected_pair_hours, pass_probability
from vestbot.rules import nearest_spacing, pick_pair, spacing_ok
from vestbot.safety import binom_cdf
from vestbot.schedule import ET, Calendar


# ---- pricing: matches the playbook's numbers ($5K, 7.5x, 1 bp round trip) ----
def test_eval_and_funded_brackets_match_playbook():
    n = 7.5 * 5000
    ev = bracket(Side.LONG, 26700, n, 5000, 4700, 5505, 1e-4)
    assert ev.d_sl == pytest.approx(0.0079)          # stop 0.79% (~211 points)
    assert ev.d_tp == pytest.approx(0.013567, abs=1e-6)   # TP ~1.36% so the account clears +$500 after costs
    fu = bracket(Side.SHORT, 26700, n, 5000, 4700, 5300, 1e-4)
    assert fu.d_tp == pytest.approx(0.0081)          # funded TP 0.81%
    assert fu.sl > 26700 > fu.tp                     # short: stop above, target below
    assert pass_probability(ev.d_sl, ev.d_tp) == pytest.approx(0.368, abs=0.002)


def test_expected_pair_hours():
    var = 0.0067 ** 2
    assert expected_pair_hours(0.0079, 0.0081, var) == pytest.approx(1.46, abs=0.01)  # funded round ~1.5 h
    long_eval = expected_pair_hours(0.0079, 0.01357, var)
    assert 3.0 < long_eval < 4.0                     # ~3.5 h in the day session


# ---- the $75 rule ----
def _pair(entry, d_sl=0.0079):
    return Pair(1, Kind.EVAL, "a", "b", entry, d_sl, datetime(2027, 1, 4, tzinfo=ET))


def test_spacing_rule_is_a_quarter_of_the_stop():
    pairs = [_pair(26700.0)]
    quarter = 26700 * 0.0079 * 0.25                  # ~53 points = $75 on a $5K account
    assert not spacing_ok(26700 + quarter * 0.99, pairs, 0.25)
    assert spacing_ok(26700 + quarter * 1.01, pairs, 0.25)
    assert spacing_ok(26700 - quarter * 1.01, pairs, 0.25)
    pairs.append(_pair(26700 + 2 * quarter))         # must clear every first-leg pair, not just the last
    assert not spacing_ok(26700 + quarter * 1.5, pairs, 0.25)
    assert nearest_spacing(26700, []) == float("inf")


def test_pick_pair_same_size_closest_balance():
    accts = [Account("a", Kind.EVAL, 5000, 5000, 4700, 5500), Account("b", Kind.EVAL, 5000, 5290, 4700, 5500),
             Account("c", Kind.EVAL, 5000, 5000, 4700, 5500), Account("d", Kind.EVAL, 10000, 10000, 9400, 11000)]
    assert {x.id for x in pick_pair(accts, 0.15)} == {"a", "c"}
    assert pick_pair([accts[0], accts[3]], 0.15) is None          # different sizes never pair
    far = Account("e", Kind.EVAL, 5000, 5900, 4700, 6000)
    assert pick_pair([accts[0], far], 0.15) is None               # balances too far apart


def test_binomial_tail():
    assert binom_cdf(0, 10, 0.5) == pytest.approx(1 / 1024)
    assert binom_cdf(10, 10, 0.5) == 1.0


# ---- calendar ----
def test_weekend_and_daily_pause():
    cal = Calendar(covers_until=date(2100, 1, 1))
    fri = datetime(2027, 1, 8, 16, 0, tzinfo=ET)
    assert cal.next_deadline(fri) == datetime(2027, 1, 8, 16, 10, tzinfo=ET)
    assert cal.flat_window_at(datetime(2027, 1, 9, 12, 0, tzinfo=ET)).reason == "weekend"
    assert cal.flat_window_at(datetime(2027, 1, 10, 18, 30, tzinfo=ET)) is None      # Sunday evening: open
    mon_pause = datetime(2027, 1, 11, 17, 30, tzinfo=ET)
    assert cal.entry_block(mon_pause) == "daily 17:00-18:00 ET pause"
    assert not cal.market_open(mon_pause)


def test_release_window_and_coverage():
    cpi = datetime(2027, 1, 13, 8, 30)
    cal = Calendar([("CPI", cpi)], covers_until=date(2027, 2, 28))
    assert cal.flat_window_at(datetime(2027, 1, 13, 8, 20, tzinfo=ET)).reason == "CPI"
    assert cal.flat_window_at(datetime(2027, 1, 13, 8, 50, tzinfo=ET)) is None
    assert cal.next_deadline(datetime(2027, 1, 13, 7, 0, tzinfo=ET)) == datetime(2027, 1, 13, 8, 15, tzinfo=ET)
    stale = Calendar(covers_until=date(2027, 1, 10))
    assert "events.toml" in stale.entry_block(datetime(2027, 1, 6, 10, 0, tzinfo=ET))
