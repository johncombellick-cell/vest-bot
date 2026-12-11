"""vestbot pair: without --live it must never build a live venue or a live config."""
from datetime import datetime, timezone

import pytest

import vestbot.pair as pair
from vestbot.edge import DryRunStop, EdgeVenue
from vestbot.models import Account, Kind, Side
from vestbot.venue import Snapshot, Ticket


class FakeVenue:
    def __init__(self, live, cfg):
        self.live, self.cfg = live, cfg
        self.labels, self.kinds, self.page, self.submitted = {}, {}, object(), []

    def account_names(self):
        return {"a74": "Account 74", "a76": "Account 76"}

    def snapshot(self):
        accts = [Account("a74", Kind.FUNDED, 5000, 5000, 4700), Account("a76", Kind.FUNDED, 5000, 5000, 4700)]
        self.kinds = {a.id: a.kind for a in accts}
        return Snapshot(datetime.now(timezone.utc), 27500.0, True, accts)

    def prepare(self, aid, side, notional):
        d = 300 / notional - 1e-4
        fail = 27500 * (1 - side.sign * d)
        return Ticket(aid, side, notional, 27500.0, fail)

    def submit_pair(self, legs):
        self.submitted.append(legs)
        if self.live:
            raise AssertionError("live submit in a dry run")
        raise DryRunStop("dry run: would click")


def _run(monkeypatch, argv, answer="YES"):
    import tempfile; monkeypatch.chdir(tempfile.mkdtemp())
    made = []

    def attach(pw, cdp, live=False, cfg=None):
        v = FakeVenue(live, cfg)
        made.append(v)
        return v

    def no_live_venue(*a, **kw):
        raise AssertionError("a live EdgeVenue was constructed")

    monkeypatch.setattr(EdgeVenue, "__init__", no_live_venue)
    asked = []
    rc = pair.run(pair.parse_args(argv), attach=attach, ask=lambda p: asked.append(p) or answer, pw=object())
    return rc, made, asked


def test_without_live_never_builds_live_venue(monkeypatch):
    rc, made, asked = _run(monkeypatch, ["--long", "Account 74", "--short", "Account 76"])
    assert rc == 0 and not asked
    assert len(made) == 1 and made[0].live is False and made[0].cfg.live_trading is False
    (legs,) = made[0].submitted
    assert [t.side for t, _, _ in legs] == [Side.LONG, Side.SHORT]
    assert legs[0][0].notional == 37500


def test_live_without_yes_places_nothing(monkeypatch):
    rc, made, asked = _run(monkeypatch, ["--long", "Account 74", "--short", "Account 76", "--live"], answer="yes")
    assert rc == 1 and asked and not made[0].submitted


def test_notional_override(monkeypatch):
    rc, made, _ = _run(monkeypatch, ["--long", "Account 74", "--short", "Account 76", "--notional", "20000"])
    assert rc == 0 and made[0].submitted[0][0][0].notional == 20000
