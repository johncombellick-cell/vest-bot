"""`python -m vestbot watchdog`: run every 5 minutes by a Windows Scheduled Task or the macOS launchd job (see README).

Reads logs/heartbeat.json, which the bot rewrites every tick. While the NQ market is open, a
heartbeat older than `stale_minutes` means the bot is not running (or stuck): one Telegram alert,
then one "back online" message when the heartbeat is fresh again. State is kept in
logs/watchdog-state.json so each outage is reported once. Uses the same TELEGRAM_BOT_TOKEN /
TELEGRAM_CHAT_ID environment variables as the bot. Never touches Edge or Vest.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from typing import Callable

from .config import Config
from .schedule import Calendar
from .telegram import Telegram, load_credentials


def check(cfg: Config, cal: Calendar, send: Callable[[str, bool], bool], now: float | None = None,
          stale_minutes: float = 3.0) -> str:
    now = time.time() if now is None else now
    hb_path = os.path.join(cfg.log_dir, "heartbeat.json")
    st_path = os.path.join(cfg.log_dir, "watchdog-state.json")
    try:
        with open(hb_path, encoding="utf-8") as f:
            hb = json.load(f)
        age = now - float(hb["ts"])
    except Exception:
        hb, age = {}, float("inf")
    try:
        with open(st_path, encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        state = {}
    down = age > stale_minutes * 60
    market = cal.market_open(datetime.fromtimestamp(now, timezone.utc))
    status = "ok"
    if down and market and not state.get("alerted"):
        last = (datetime.fromtimestamp(hb["ts"]).strftime("%a %H:%M") if hb.get("ts") else "never")
        if send(f"ACTION NEEDED: the Vest bot is not running (last sign of life: {last}, "
                f"{'never' if age == float('inf') else f'{age / 60:.0f} min ago'}). Open positions are "
                f"not being watched. Check the bot's window on the PC.", True):
            state = {"alerted": True, "since": hb.get("ts")}
            status = "alerted"
        else:
            status = "alert failed"
    elif not down and state.get("alerted"):
        mins = (float(hb["ts"]) - float(state.get("since") or hb["ts"])) / 60
        if send(f"The Vest bot is running again (it was silent for about {mins:.0f} min).", False):
            state = {}
            status = "back online"
    elif down:
        status = "down (market closed: no alert)" if not market else "down (already alerted)"
    with open(st_path, "w", encoding="utf-8") as f:
        json.dump(state, f)
    return status


def run(cfg: Config) -> int:
    cal = Calendar.from_toml(cfg.events_path) if os.path.exists(cfg.events_path) else Calendar([], covers_until=None)
    tg = Telegram(load_credentials())

    def send(msg: str, urgent: bool) -> bool:
        ok, status = tg.send(msg, urgent=urgent, sound=True)
        if not ok:
            print(status)
        return ok
    print(check(cfg, cal, send))
    return 0
