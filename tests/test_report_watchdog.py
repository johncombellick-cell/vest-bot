"""`vestbot report` (ledger bookkeeping) and `vestbot watchdog` (stale heartbeat alerts)."""
import json
import os
import time
from datetime import date, datetime, timezone

from vestbot.config import Config
from vestbot.ledger import Ledger
from vestbot.models import Kind, Pair
from vestbot.report import build
from vestbot.schedule import Calendar
from vestbot.watchdog import check

T = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)


def _pair(led, pid, kind, outs, start=None):
    p = Pair(id=pid, kind=kind, long_id=f"L{pid}", short_id=f"S{pid}", entry=26000.0, d_sl=0.0078,
             opened_at=T, start_balance=start or {f"L{pid}": 5000.0, f"S{pid}": 5000.0})
    p.outcomes = outs
    p.closed_at = T if len(outs) == 2 else None
    led.save_pair(p)
    return p


def test_report_counts_fees_payouts_and_corrects_claimed_wins(tmp_path):
    db = str(tmp_path / "l.sqlite")
    led = Ledger(db)
    led.log(T, "edge_account_rules", account="Account 1", account_id="L1", plan_name="x | 10% Goal | y")
    led.log(T, "edge_account_rules", account="Account 2", account_id="S1", plan_name="x | 20% Goal | y")
    _pair(led, 1, Kind.EVAL, {"L1": "passed", "S1": "failed"})
    # funded pair 2: long won with a claim alert; pair 3: long booked flat at $5,000.00, partner failed
    _pair(led, 2, Kind.FUNDED, {"L2": "won", "S2": "failed"})
    led.log(T, "leg_closed", pair=2, account="L2", outcome="won", balance=5319.0)
    led.log(T, "claim_needed", account="L2", payout=319.0)
    _pair(led, 3, Kind.FUNDED, {"L3": "flat", "S3": "failed"})
    led.log(T, "pair_open", pair=3, tp_long=26230.0, tp_short=25770.0)
    led.log(T, "fill", account="L3", side="long", price=26000.0, notional=37500.0)
    led.log(T, "leg_closed", pair=3, account="L3", outcome="flat", balance=5000.0)
    # pair 4: interrupted, then a payout turned up (Account 201, 2026-12-10)
    _pair(led, 4, Kind.FUNDED, {"L4": "interrupted", "S4": "failed"})
    led.log(T, "leg_closed", pair=4, account="L4", outcome="interrupted")
    led.log(T, "claim_needed", account="L4", payout=314.71)
    r = build(db, Config())
    assert (r.evals_passed, r.evals_failed, r.eval_fees) == (1, 1, 81.0 + 72.0)
    assert r.funded_won == 3 and r.funded_failed == 3 and len(r.corrected) == 2
    est = 37500 * (26230 / 26000 - 1) - 2 * 0.000025 * 37500
    assert abs(r.payouts - (319.0 + 314.71 + est)) < 0.02 and r.payout_estimated == 1
    assert abs(r.net - (0.8 * r.payouts - 153.0)) < 1e-9
    assert any("Net profit" in line for line in r.lines())


def _wd(tmp_path, hb_age_s, market=True):
    cfg = Config(log_dir=str(tmp_path))
    now = time.time()
    if hb_age_s is not None:
        (tmp_path / "heartbeat.json").write_text(json.dumps({"ts": now - hb_age_s}))
    cal = Calendar(covers_until=date(2100, 1, 1))
    cal.market_open = lambda t: market
    sent = []
    return cfg, cal, sent, now


def test_watchdog_alerts_once_then_reports_back_online(tmp_path):
    cfg, cal, sent, now = _wd(tmp_path, 600)
    send = lambda m, u: sent.append((m, u)) or True
    assert check(cfg, cal, send, now) == "alerted"
    assert check(cfg, cal, send, now + 300) == "down (already alerted)"
    assert len(sent) == 1 and "not running" in sent[0][0] and sent[0][1]
    (tmp_path / "heartbeat.json").write_text(json.dumps({"ts": now + 590}))
    assert check(cfg, cal, send, now + 600) == "back online"
    assert "running again" in sent[-1][0] and len(sent) == 2
    assert check(cfg, cal, send, now + 700) == "ok"


def test_watchdog_quiet_when_fresh_or_market_closed(tmp_path):
    cfg, cal, sent, now = _wd(tmp_path, 30)
    send = lambda m, u: sent.append(m) or True
    assert check(cfg, cal, send, now) == "ok"
    cfg, cal, sent, now = _wd(tmp_path, 3600, market=False)
    assert check(cfg, cal, send, now).startswith("down (market closed") and sent == []


def test_watchdog_retries_when_telegram_fails(tmp_path):
    cfg, cal, sent, now = _wd(tmp_path, None)
    assert check(cfg, cal, lambda m, u: False, now) == "alert failed"
    assert check(cfg, cal, lambda m, u: sent.append(m) or True, now) == "alerted"
