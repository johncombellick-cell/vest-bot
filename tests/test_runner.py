"""vestbot run: the loop around the engine, with a fake Edge venue (no browser)."""
import json
import os
import time
from datetime import date, datetime

import pytest

from vestbot.edge import DryRunStop, NotMapped, corrected_amount, parse_order_value, slippage
from vestbot.models import Account, Kind, Pair, Position, Side
from vestbot import runner
from vestbot.runner import Runner, parse_args
from vestbot.schedule import ET, Calendar
from vestbot.venue import Fill, Snapshot, Ticket
from vestbot.telegram import Telegram

NOW = datetime(2027, 1, 4, 10, 0, tzinfo=ET)        # Monday morning


class FakeVenue:
    eval_without_brackets = True
    funded_tp_only = True

    def __init__(self, live=False, cfg=None, accounts=None):
        self.live, self.cfg = live, cfg
        self.page, self.seen = object(), object()
        self.labels = {}
        self.accounts = accounts if accounts is not None else {}
        self.clicks, self.closes, self.claims, self.prepared = [], [], [], []
        self.close_error = None
        self.snapshot_error = None
        self.emit = lambda kind, **d: None

    def account_names(self):
        return {aid: f"Account {aid[1:]}" for aid in self.accounts}

    def snapshot(self):
        if self.snapshot_error:
            raise self.snapshot_error
        return Snapshot(NOW, 27500.0, True, list(self.accounts.values()))

    def prepare(self, aid, side, notional):
        self.prepared.append(aid)
        d = (self.accounts[aid].balance - self.accounts[aid].floor) / notional - 1e-4
        return Ticket(aid, side, notional, 27500.0, 27500 * (1 - side.sign * d), amount=notional)

    def submit_pair(self, legs):
        if not self.live:
            raise DryRunStop("dry run: would click long on " + legs[0][0].account_id)
        self.clicks.append([t.account_id for t, _, _ in legs])
        fills = []
        for t, tp, _ in legs:
            self.accounts[t.account_id].position = Position(t.side, t.notional, 27500.0, tp, None)
            fills.append(Fill(t.account_id, t.side, 27500.0, t.notional, 0.9, 27500.0))
        return fills

    def close_position(self, aid):
        self.closes.append(aid)
        if self.close_error:
            raise self.close_error
        self.accounts[aid].position = None

    def claim(self, aid):
        self.claims.append(aid)
        return 0.0


def funded(aid, bal=5000.0, pos=None):
    return Account(aid, Kind.FUNDED, 5000, bal, 4700, position=pos)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.toml").write_text(
        'control_dir = "."\ndb_path = "bot.sqlite"\nlog_dir = "logs"\nevents_path = "events.toml"\n'
        "auto_claim = true\nmax_consecutive_errors = 3\nmarket_calendar_path = \"\"\n")
    return tmp_path


def make(env, accounts, argv=(), answer="YES", **kw):
    made = {"live": []}
    fake = FakeVenue(accounts=accounts)

    def attach(pw, cdp, live=False, cfg=None):
        assert live is False
        fake.cfg = cfg
        return fake

    def make_live(page, cfg):
        made["live"].append(cfg)
        lv = FakeVenue(live=True, cfg=cfg, accounts=accounts)
        made["lv"] = lv
        return lv

    out, alerts, asked = [], [], []
    r = Runner(parse_args(["--interval", "0", *argv]), attach=attach, make_live=make_live,
               ask=lambda p: asked.append(p) or answer, sleep=lambda s: None,
               alert=alerts.append, out=out.append, telegram=kw.get("telegram") or Telegram(None))
    r.cal = Calendar(closures=r.cal.closures, covers_until=date(2100, 1, 1))
    return r, fake, made, out, alerts, asked


def test_dry_run_never_clicks_and_never_builds_live(env):
    r, fake, made, out, _, asked = make(env, {"a74": funded("a74"), "a76": funded("a76")})
    assert r.run(max_ticks=3) == 0
    assert not made["live"] and not asked and fake.clicks == []
    assert r.cfg.live_trading is False and r.cfg.auto_claim is False     # file said auto_claim = true
    assert any("dry run, would have" in o for o in out)
    assert os.path.exists(r.log.path()) and "dry_run_stop" in open(r.log.path()).read()
    assert not os.path.exists("bot.sqlite")                               # dry runs keep their own ledger


def test_live_needs_yes(env):
    r, fake, made, out, _, asked = make(env, {"a74": funded("a74"), "a76": funded("a76")}, ["--live"], answer="yes")
    assert r.run(max_ticks=3) == 1
    assert asked and made["lv"].clicks == []


def test_live_with_yes_opens_a_funded_pair(env):
    r, fake, made, *_ = make(env, {"a74": funded("a74"), "a76": funded("a76")}, ["--live"])
    assert r.run(max_ticks=2) == 0
    assert made["live"][0].live_trading is True
    assert len(made["lv"].clicks) == 1
    assert "live_trading = true" not in open("config.toml").read()


def test_stop_file_blocks_entries(env):
    open("STOP", "w").close()
    r, fake, made, *_ = make(env, {"a74": funded("a74"), "a76": funded("a76")}, ["--live"])
    r.run(max_ticks=3)
    assert made["lv"].clicks == [] and made["lv"].prepared == []


def test_unmanaged_positions_left_alone(env):
    accts = {"a74": funded("a74", pos=Position(Side.LONG, 37500, 27508.5, 27728.5, None)),
             "a76": funded("a76", pos=Position(Side.SHORT, 37500, 27510.5, 27289.5, None))}
    open("FLATTEN", "w").close()                       # even FLATTEN only touches the bot's own pairs
    r, fake, made, out, alerts, _ = make(env, accts, ["--live"])
    r.run(max_ticks=3)
    lv = made["lv"]
    assert lv.clicks == [] and lv.closes == [] and lv.prepared == []
    assert r.engine.unmanaged == {"a74", "a76"}
    assert any("Account 74" in o and "positions the bot did not open" in o and "hedging each other" in o for o in out)
    assert r.engine.manual_pairs["a74"][0] == "a76"


def test_close_not_mapped_halts_and_alerts(env):
    accts = {"a1": funded("a1"), "a2": funded("a2"), "a3": funded("a3"), "a4": funded("a4")}
    r, fake, made, out, alerts, _ = make(env, accts, ["--live"])
    assert r.run(max_ticks=1) == 0                      # opens two pairs
    lv = made["lv"]
    assert len(lv.clicks) == 2
    lv.close_error = NotMapped("close confirmation dialog not mapped yet")
    open("FLATTEN", "w").close()
    r.engine.tick()
    assert r.engine.halted and "by hand" in r.engine.halted
    assert len(alerts) == 4 and all("ACTION NEEDED: close the position on Account" in a for a in alerts)
    os.remove("FLATTEN")
    r.engine.tick()
    r.engine.tick()
    assert len(lv.clicks) == 2                          # no new pairs while halted
    assert len(alerts) == 4                             # told once per account
    # 2026-12-10 13:05 (pair 122): the pairs stay the bot's own, open, and are never "hand-opened"
    assert not r.engine.unmanaged and len(r.engine.pairs) == 2
    assert not any(o.startswith("[") and "Closed" in o for o in out)
    # Adam closes them by hand: the bot records the legs and lifts the halt
    lv.close_error = None
    for a in accts.values():
        a.position = None
    r.engine.tick()
    assert r.engine.halted is None and not {1, 2} & {p.id for p in r.engine.pairs}
    assert any("halt is lifted" in o for o in out)


def test_claim_needed_is_notified_once(env):
    accts = {"a74": funded("a74", bal=5306.62), "a76": funded("a76")}
    r, fake, made, out, alerts, _ = make(env, accts, ["--live"])
    r.run(max_ticks=3)
    lv = made["lv"]
    assert lv.claims == [] and lv.clicks == []          # no auto claim; a74 is not paired until claimed
    assert len(alerts) == 1 and "Account 74 has $306.62 to claim" in alerts[0]


def test_logged_out_alerts_and_stops_after_repeated_errors(env):
    r, fake, made, out, alerts, _ = make(env, {"a74": funded("a74"), "a76": funded("a76")})
    r.connect()
    fake.snapshot_error = RuntimeError("Vest page did not fetch ['/v3/positions/opened']; logged out?")
    r.summary = lambda: ""
    assert r.run(max_ticks=10) == 3
    assert any("logged out" in a for a in alerts) and any("HALTED" in a for a in alerts)


def test_disconnect_reattaches(env):
    r, fake, made, out, *_ = make(env, {"a74": funded("a74"), "a76": funded("a76")})
    calls = {"n": 0}
    orig = fake.snapshot

    def flaky():
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("Target page, context or browser has been closed")
        return orig()
    fake.snapshot = flaky
    assert r.run(max_ticks=3) == 0
    assert "Reattached to Edge." in out


def test_order_value_scaling():
    assert parse_order_value("Fee $0.95 Order Value $37,899.32 Fail Price") == 37899.32
    assert parse_order_value("Order Value\n$0.00") == 0.0
    assert parse_order_value("nothing") is None
    # 2026-12-02: $37,500 typed gave $37,899.32; typing 37,105.70 gives ~$37,500
    a = corrected_amount(37500, 37500, 37899.32)
    assert a == pytest.approx(37105.0, abs=1.0)
    assert 37899.32 * a / 37500 == pytest.approx(37500, rel=1e-4)
    assert corrected_amount(37500, 37500, 37500) == 37500
    with pytest.raises(ValueError):
        corrected_amount(1, 1, 0)


def test_slippage_sign():
    assert slippage(Side.LONG, 27510, 27500) > 0 and slippage(Side.SHORT, 27510, 27500) < 0


class FakeTG:
    def __init__(self, ok=True):
        self.ok, self.sent = ok, []
    configured = True

    def send(self, text, *, urgent, sound=None):
        self.sent.append((text, urgent))
        self.sounds = getattr(self, "sounds", []) + [urgent if sound is None else sound]
        return self.ok, "sent" if self.ok else "Telegram send failed (HTTP 401)"


def test_alerts_go_to_telegram_with_sound_only_when_action_needed(env):
    tg = FakeTG()
    accts = {"a74": funded("a74", bal=5306.62), "a76": funded("a76"), "a1": funded("a1"), "a2": funded("a2")}
    r, fake, made, out, alerts, _ = make(env, accts, ["--live"], telegram=tg)
    r.run(max_ticks=1)
    urgent = [t for t, u in tg.sent if u]
    quiet = [t for t, u in tg.sent if not u]
    assert any("Account 74 has $306.62 to claim" in t for t in urgent)
    assert any(t.startswith("Opened funded pair") for t in quiet)
    assert alerts == []                                  # Telegram worked: no toast needed


def test_toast_fallback_when_telegram_fails(env):
    tg = FakeTG(ok=False)
    r, fake, made, out, alerts, _ = make(env, {"a74": funded("a74", bal=5306.62), "a76": funded("a76")},
                                         ["--live"], telegram=tg)
    r.run(max_ticks=1)
    assert len(alerts) == 1 and "to claim" in alerts[0]
    assert any("Telegram send failed" in o for o in out)


def test_market_calendar_holidays_and_early_closes(tmp_path):
    import json
    from datetime import time as t
    from vestbot.schedule import market_calendar_windows
    p = tmp_path / "market_calendar.json"
    p.write_text(json.dumps({"holidays": {"2026-12-25": "Christmas Day"},
                             "early_closes": {"2026-12-24": "Christmas Eve"}}))
    cal = Calendar(closures=market_calendar_windows(str(p), t(13, 0)), covers_until=date(2100, 1, 1))
    eve_noon = datetime(2026, 12, 24, 12, 0, tzinfo=ET)
    assert cal.entry_block(eve_noon) is None
    assert cal.next_deadline(eve_noon) == datetime(2026, 12, 24, 13, 0, tzinfo=ET)
    assert "early close" in cal.entry_block(datetime(2026, 12, 24, 13, 30, tzinfo=ET))
    assert "Christmas Day" in cal.entry_block(datetime(2026, 12, 25, 10, 0, tzinfo=ET))
    assert cal.entry_block(datetime(2026, 12, 28, 10, 0, tzinfo=ET)) is None   # Monday after


def test_runner_loads_market_calendar_or_falls_back(env):
    import json
    (env / "mc.json").write_text(json.dumps({"holidays": {"2027-01-18": "MLK Day"}, "early_closes": {}}))
    txt = open("config.toml").read().replace('market_calendar_path = ""', 'market_calendar_path = "mc.json"')
    open("config.toml", "w").write(txt)
    r, *_ = make(env, {})
    assert "1 holiday/early-close windows" in r.cal_note
    assert any("MLK" in w.reason for w in r.cal.closures)
    open("config.toml", "w").write(txt.replace('"mc.json"', '"missing.json"'))
    r, *_ = make(env, {})
    assert "events.toml only" in r.cal_note and r.cal.closures == []


def test_logged_out_alerts_once_per_episode_after_three_ticks(env):
    r, fake, made, out, alerts, _ = make(env, {"a74": funded("a74"), "a76": funded("a76")})
    r.connect()
    r.summary = lambda: ""
    err = RuntimeError("Vest page did not fetch ['/v3/capital/accounts/active']; logged out?")
    n = {"i": 0}
    orig = fake.snapshot
    plan = [err, None, err, err, None, err, err, err, err, None]   # blip; 2 in a row; 4 in a row

    def snap(*a, **k):
        e = plan[n["i"]] if n["i"] < len(plan) else None
        n["i"] += 1
        if e:
            raise e
        return orig(*a, **k)
    fake.snapshot = snap
    r.run(max_ticks=10)
    logged = [a for a in alerts if a.startswith("ACTION NEEDED: Vest looks logged out")]
    assert len(logged) == 1                        # only the 4-tick episode, and only once


def test_refresh_retries_the_reload_before_calling_it_logged_out():
    from vestbot.config import Config
    from vestbot.edge import EdgeVenue

    class _P:
        def __init__(self):
            self.reloads = 0

        def on(self, *a):
            pass

        def reload(self, **k):
            self.reloads += 1
            if self.reloads == 2:                  # the second reload fetches the data
                v.seen.at["/v3/positions/opened"] = v.seen.at["/v3/capital/accounts/active"] = 9e12

        def wait_for_timeout(self, ms):
            import time as t
            t.sleep(0)

    import vestbot.edge as edge
    page = _P()
    v = EdgeVenue(page, cfg=Config())
    clock = {"t": 1000.0}
    real = edge.time.time
    edge.time.time = lambda: clock.__setitem__("t", clock["t"] + 1) or clock["t"]
    try:
        v.refresh_data()
    finally:
        edge.time.time = real
    assert page.reloads == 2


NET = "Error: Page.goto: net::ERR_FAILED at https://next.vestmarkets.com/trade/NAS100-PERP"


def test_no_internet_keeps_retrying_and_reports_when_it_is_back(env):
    # 2026-12-09 01:34 UTC: DNS failed for minutes; the bot stopped after 10 ticks and two
    # evaluation passes went unseen
    tg = FakeTG(ok=False)
    r, fake, made, out, alerts, _ = make(env, {"a74": funded("a74"), "a76": funded("a76")}, telegram=tg)
    r.connect()
    r.summary = lambda: ""
    calls = {"n": 0}
    orig = fake.snapshot

    def offline():
        calls["n"] += 1
        if calls["n"] <= 8:
            raise RuntimeError(NET)
        return orig()
    fake.snapshot = offline
    assert r.run(max_ticks=10) == 0                     # max_consecutive_errors is 3 here: not stopped
    assert not any("HALTED" in a for a in alerts)
    assert sum("no internet" in a for a in alerts) == 1  # once per outage
    assert len(r.tg_backlog) >= 1                        # Telegram was down too: kept
    tg.ok = True
    r.notify("Evaluation a74 passed")
    assert any(t.startswith("(delayed, from") and "no internet" in t for t, _ in tg.sent)
    assert r.tg_backlog == []


def test_internet_back_message_after_an_outage(env):
    tg = FakeTG()
    r, fake, made, out, alerts, _ = make(env, {"a74": funded("a74"), "a76": funded("a76")}, telegram=tg)
    r.connect()
    r.summary = lambda: ""
    calls = {"n": 0}
    orig = fake.snapshot

    def offline():
        calls["n"] += 1
        if calls["n"] <= 4:
            raise RuntimeError(NET)
        return orig()
    fake.snapshot = offline
    assert r.run(max_ticks=6) == 0
    assert any("Internet is back" in t for t, _ in tg.sent)


def test_other_repeated_errors_still_stop_the_bot(env):
    r, fake, made, out, alerts, _ = make(env, {"a74": funded("a74"), "a76": funded("a76")})
    r.connect()
    r.summary = lambda: ""
    fake.snapshot_error = RuntimeError("something else broke")
    assert r.run(max_ticks=10) == 3
    assert any("HALTED" in a for a in alerts)


def test_evaluation_passes_are_sent_with_sound(env):
    tg = FakeTG()
    r, fake, made, out, alerts, _ = make(env, {"a74": funded("a74"), "a76": funded("a76")}, telegram=tg)
    r.notify("Evaluation a74 passed")
    r.notify("Opened funded pair 1: long a74, short a76")
    assert tg.sounds == [True, False]
    assert tg.sent[0][1] is False                        # with sound, but not an alarm


def test_heartbeat_written_every_tick(env):
    r, fake, made, out, alerts, _ = make(env, {"a74": funded("a74"), "a76": funded("a76")})
    r.summary = lambda: ""
    r.run(max_ticks=2)
    hb = json.loads((env / "logs" / "heartbeat.json").read_text())
    assert time.time() - hb["ts"] < 60 and hb["ok"] is True


def test_yes_flag_skips_the_typed_confirmation(env):
    r, fake, made, out, alerts, asked = make(env, {"a74": funded("a74"), "a76": funded("a76")},
                                             ["--live", "--yes"], answer="no")
    r.summary = lambda: ""
    assert r.run(max_ticks=1) == 0 and asked == [] and made["live"]
    r2, *_, asked2 = make(env, {"a74": funded("a74")}, ["--live"], answer="no")
    r2.summary = lambda: ""
    assert r2.run(max_ticks=1) == 1 and asked2                     # without --yes it still asks


def test_edge_gone_is_relaunched_and_the_bot_keeps_going(env):
    r, fake, made, out, alerts, _ = make(env, {"a74": funded("a74"), "a76": funded("a76")})
    r.summary = lambda: ""
    r.connect()
    launched = []
    r.launch_edge = lambda script: launched.append(script)
    calls = {"n": 0}
    orig, orig_attach = fake.snapshot, r.attach_fn

    def snap():
        calls["n"] += 1
        if calls["n"] <= 5:
            raise RuntimeError("Browser has been closed")
        return orig()
    fake.snapshot = snap

    def attach(*a, **k):
        if 1 <= calls["n"] <= 5:
            raise RuntimeError("connect ECONNREFUSED 127.0.0.1:9222")
        return orig_attach(*a, **k)
    r.attach_fn = attach
    assert r.run(max_ticks=8) == 0                                  # max_consecutive_errors = 3: not stopped
    assert launched and launched[0] == runner.browser_script(os.path.dirname(os.path.dirname(runner.__file__)))
    assert sum("Edge is closed" in a for a in alerts) == 1


def test_flat_window_uses_close_all_only_when_enabled(env):
    accts = {"a1": funded("a1"), "a2": funded("a2"), "a3": funded("a3"), "a4": funded("a4")}
    r, fake, made, out, alerts, _ = make(env, accts, ["--live"])
    r.run(max_ticks=1)
    lv = made["lv"]
    calls = []

    def close_all(reason):
        calls.append(reason)
        for a in accts.values():
            a.position = None
        return set()
    lv.close_all = close_all
    lv.close_error = NotMapped("automatic closing is off (auto_close_enabled = false)")
    open("FLATTEN", "w").close()
    r.engine.tick()                                   # off by default: never called, by-hand alerts
    assert calls == [] and r.engine.halted and len(alerts) == 4
    r.engine.cfg.auto_close_enabled = True
    r.engine.close_tried.clear()
    r.engine.tick()
    assert calls == ["FLATTEN file"] and not r.engine.pairs
    assert any("Closed 2 pair(s)" in o for o in out)


def test_browser_script_per_platform():
    assert runner.browser_script("/bot", "win32").endswith("open_edge.ps1")
    assert runner.browser_script("/bot", "darwin").endswith("open_browser.sh")
    assert runner.browser_script("/bot", "linux").endswith("open_browser.sh")


def test_mac_alert_passes_the_message_as_an_argument(monkeypatch):
    calls = []
    monkeypatch.setattr(runner.sys, "platform", "darwin")
    monkeypatch.setattr(runner.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd))
    runner.desktop_alert('ACTION NEEDED: "Account 1" claim')
    assert calls and calls[0][0] == "osascript"
    assert calls[0][-1] == 'ACTION NEEDED: "Account 1" claim'          # never spliced into the script
    assert not any("ACTION" in part for part in calls[0][:-1])
