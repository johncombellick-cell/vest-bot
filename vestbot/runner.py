"""python -m vestbot run [--config config.toml] [--live] [--interval 15]

Runs the engine against Vest in the bot's Edge window, one tick every `interval` seconds.

* Funded pairs only, unless --evals is given or the config sets live_evals = true.
* Without --live: a dry run. Every order stops right before the click (logged); nothing is placed.
* With --live: prints what it may trade and asks for YES once at startup. The live setting is
  kept in memory only; config.toml is never written.
* STOP file in control_dir: no new pairs. FLATTEN file: close everything the bot opened.
* Positions the bot did not open are left alone.
* Closing a position and claiming profit are not automated on Vest yet: when either is needed
  the bot halts new pairs (for a close) and tells you loudly which account to handle by hand.
* Edge restarts: it reattaches. Logged out / repeated failures: it notifies, and stops after
  max_consecutive_errors failed ticks in a row.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import subprocess
import sys
import time
from typing import Callable

from .config import Config, load
from .edge import DryRunStop, EdgeVenue
from .engine import Engine
from .ledger import Ledger
from .models import Kind
from datetime import time as dtime

from .schedule import Calendar, market_calendar_windows
from .telegram import Telegram, load_credentials
from .tradelog import TradeLog

# the machine's internet is down (2026-12-09 01:34 UTC: Vest's page and Telegram both failed DNS for
# minutes; the bot stopped after 10 such ticks and the two evaluation passes that followed went unseen)
NETWORK = re.compile(r"net::ERR_(FAILED|NAME_NOT_RESOLVED|INTERNET_DISCONNECTED|NETWORK_CHANGED|"
                     r"CONNECTION_\w+|TIMED_OUT|ADDRESS_UNREACHABLE|NETWORK_ACCESS_DENIED)|getaddrinfo", re.I)
SOUND = ("Evaluation", "Claimed")     # not alarms, but Adam wants to hear them: sent with sound
DISCONNECT = re.compile(r"target (page, context or browser )?(has been )?closed|browser has been closed|"
                        r"connection closed|not connected|ECONNREFUSED|disconnected|No Vest tab", re.I)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="vestbot run")
    add_args(ap)
    return ap.parse_args(argv)


def add_args(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--live", action="store_true", help="really trade (asks YES once at startup)")
    ap.add_argument("--interval", type=float, default=15.0, help="seconds between ticks")
    ap.add_argument("--minutes", type=float, help="stop after this many minutes (default: run until Ctrl+C)")
    ap.add_argument("--yes", action="store_true",
                    help="with --live: skip the typed YES (for run_forever.ps1; only if you put it there)")
    ap.add_argument("--evals", action="store_true",
                    help="also open evaluation pairs (same as live_evals = true, for this run only)")


def desktop_alert(msg: str) -> None:
    """Console bell + a desktop notification (best effort, never raises): a toast and beep on
    Windows, Notification Center with a sound on macOS."""
    print("\a", end="", flush=True)
    if sys.platform == "darwin":
        _mac_notify(msg)
    elif os.name == "nt":
        _windows_toast(msg)


def _mac_notify(msg: str) -> None:
    # The message goes in as an argument, never into the AppleScript source, so quotes in it are safe.
    script = ['-e', 'on run argv',
              '-e', 'display notification (item 1 of argv) with title "vestbot" sound name "Glass"',
              '-e', 'end run']
    try:
        subprocess.Popen(["osascript", *script, msg[:250]],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _windows_toast(msg: str) -> None:
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    except Exception:
        pass
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] > $null;"
        "$x=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$t=$x.GetElementsByTagName('text');"
        "$t.Item(0).AppendChild($x.CreateTextNode('vestbot')) > $null;"
        "$t.Item(1).AppendChild($x.CreateTextNode($env:VESTBOT_MSG)) > $null;"
        "$id='{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show("
        "[Windows.UI.Notifications.ToastNotification]::new($x))")
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                         env={**os.environ, "VESTBOT_MSG": msg[:250]},
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


def browser_script(root: str, platform: str | None = None) -> str:
    """The script that opens the bot's browser window: open_edge.ps1 on Windows, open_browser.sh
    elsewhere (macOS: Chrome or Edge with their own profile)."""
    platform = sys.platform if platform is None else platform
    return os.path.join(root, "open_edge.ps1" if platform.startswith("win") else "open_browser.sh")


def _loud(msg: str) -> str:
    bar = "!" * 78
    return f"\n{bar}\n{msg}\n{bar}\n"


LOGGED_OUT_TICKS = 3     # consecutive 'logged out?' ticks before Adam is alerted

class Runner:
    def __init__(self, args: argparse.Namespace, *, attach: Callable[..., EdgeVenue] | None = None,
                 make_live: Callable[..., EdgeVenue] | None = None, ask: Callable[[str], str] = input,
                 sleep: Callable[[float], None] = time.sleep, alert: Callable[[str], None] = desktop_alert,
                 out: Callable[[str], None] = lambda s: print(s, flush=True),
                 telegram: Telegram | None = None):
        self.args = args
        self.attach_fn = attach or EdgeVenue.attach
        self.make_live = make_live or (lambda page, cfg: EdgeVenue(page, live=True, cfg=cfg))
        self.ask, self.sleep, self.alert, self.out = ask, sleep, alert, out
        base = load(args.config) if os.path.exists(args.config) else None
        if base is None and args.config != "config.toml":
            raise SystemExit(f"config file {args.config} not found")
        base = base or Config()
        self.cfg_note = f"config: {args.config}" if os.path.exists(args.config) else "config: defaults (no config.toml)"
        # never from the file: claims stay manual, evals only if asked, live only via --live + YES
        evals = bool(base.live_evals or getattr(args, "evals", False))
        self.cfg = dataclasses.replace(base, auto_claim=False, trade_evals=evals, live_evals=evals,
                                       live_trading=False)
        self.live = bool(args.live)
        db = self.cfg.db_path if self.live else re.sub(r"(\.sqlite)?$", "-dryrun.sqlite", self.cfg.db_path, count=1)
        self.ledger = Ledger(db)
        self.log = TradeLog(self.cfg.log_dir, self.ledger, mode="live" if self.live else "dry")
        if os.path.exists(self.cfg.events_path):
            self.cal = Calendar.from_toml(self.cfg.events_path)
        else:
            self.cal = Calendar([], covers_until=None)
            self.out(f"WARNING: {self.cfg.events_path} not found: no new pairs will open until it exists "
                     f"and covers the next 7 days.")
        self.cal_note = self._merge_market_calendar()
        creds = load_credentials() if self.cfg.telegram_enabled else None
        self.tg = telegram if telegram is not None else Telegram(creds)
        self.tg_backlog: list[tuple[str, str, bool, bool]] = []
        self.venue: EdgeVenue | None = None
        self.engine: Engine | None = None
        self.pw = None
        self.seen_dry: set[str] = set()

    def _merge_market_calendar(self) -> str:
        path = self.cfg.market_calendar_path
        if not path or not os.path.exists(path):
            return f"holidays: none loaded ({path or 'no market_calendar_path'}); events.toml only"
        try:
            h, m = (int(x) for x in self.cfg.early_close_time.split(":"))
            wins = market_calendar_windows(path, dtime(h, m))
        except Exception as e:
            self.out(f"WARNING: could not read {path}: {e}; using events.toml only")
            return f"holidays: failed to load {path}"
        self.cal.closures += wins
        return f"holidays: {len(wins)} holiday/early-close windows from {path}"

    # ---- messages ----------------------------------------------------------
    def label(self, text: str) -> str:
        for aid, name in (self.venue.labels.items() if self.venue else []):
            text = text.replace(aid, name)
        return text

    def notify(self, msg: str) -> None:
        msg = self.label(msg)
        urgent = msg.startswith(("ACTION NEEDED", "HALTED", "Pair entry failed"))
        sound = urgent or msg.startswith(SOUND)
        self.log("notify", message=msg, urgent=urgent)
        self.out(_loud(msg) if urgent else f"[{time.strftime('%H:%M:%S')}] {msg}")
        sent = False
        if self.tg.configured:
            self.flush_telegram()
            sent, status = self.tg.send(msg, urgent=urgent, sound=sound)
            self.log("telegram", ok=sent, status=status, urgent=urgent)
            if not sent:
                self.out(f"[{time.strftime('%H:%M:%S')}] {status}")
                # kept and sent once Telegram is reachable again, marked with the original time
                self.tg_backlog.append((time.strftime("%H:%M"), msg, urgent, sound))
                del self.tg_backlog[:-50]
        if urgent and not sent:
            self.alert(msg)             # desktop notification when Telegram isn't set up or failed

    def _back_online(self, offline_since: float | None) -> None:
        """A tick got through: end an internet outage (tell Adam how long it lasted) and send any
        Telegram messages that could not go out during it."""
        if offline_since is not None:
            mins = (time.time() - offline_since) / 60
            self.notify(f"Internet is back after {mins:.0f} min; the bot is watching Vest again.")
        if self.tg_backlog:
            self.flush_telegram()
        return None

    def heartbeat(self, **info) -> None:
        """logs/heartbeat.json, rewritten every tick: the watchdog task alerts when it goes stale."""
        try:
            path = os.path.join(self.cfg.log_dir, "heartbeat.json")
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"ts": time.time(), "live": self.live, "pid": os.getpid(),
                           "halted": getattr(self.engine, "halted", None), **info}, f)
            os.replace(tmp, path)
        except Exception as e:
            self.log("heartbeat_failed", error=str(e))

    RELAUNCH_EVERY_S = 120.0

    def relaunch_edge(self) -> None:
        """The browser is gone (closed, crashed, OS update): start it again with open_edge.ps1
        (Windows) or open_browser.sh (macOS), at most every two minutes; the next tick reattaches.
        Vest stays logged in through its profile."""
        now = time.time()
        if now - getattr(self, "_relaunched_at", 0.0) < self.RELAUNCH_EVERY_S:
            return
        self._relaunched_at = now
        script = browser_script(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        try:
            self.launch_edge(script)
            self.log("edge_relaunched", script=script)
            self.out(f"[{time.strftime('%H:%M:%S')}] Edge was not answering: started it again.")
        except Exception as e:
            self.log("edge_relaunch_failed", error=f"{type(e).__name__}: {e}")

    @staticmethod
    def launch_edge(script: str) -> None:
        import subprocess
        if script.endswith(".ps1"):
            subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script])
        else:
            subprocess.Popen(["/bin/bash", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)

    def flush_telegram(self) -> None:
        """Send messages that failed earlier (no internet), oldest first; stop at the first failure."""
        while self.tg_backlog and self.tg.configured:
            at, msg, urgent, sound = self.tg_backlog[0]
            sent, status = self.tg.send(f"(delayed, from {at}) {msg}", urgent=urgent, sound=sound)
            self.log("telegram", ok=sent, status=status, urgent=urgent, delayed_from=at)
            if not sent:
                return
            self.tg_backlog.pop(0)

    # ---- connection ----------------------------------------------------------
    def connect(self) -> None:
        v = self.attach_fn(self.pw, self.cfg.cdp_url, live=False, cfg=self.cfg)
        assert not v.live
        try:
            v.labels.update(v.account_names())
        except Exception as e:     # e.g. a Vest dialog in the way: names are read again when needed
            self.log("names_deferred", error=f"{type(e).__name__}: {e}")
            self.out("Account names not read yet (a Vest popup may be covering the page); "
                     "they will be read once it is handled.")
        if self.live:
            live_cfg = dataclasses.replace(self.cfg, live_trading=True)      # in memory only
            lv = self.make_live(v.page, live_cfg)
            lv.labels, lv.seen = dict(v.labels), v.seen
            assert lv.live
            v = lv
        v.emit = self.log
        v.allow_graduate = self.engine is not None     # no clicks for the startup summary / YES prompt
        self.venue = v
        if self.engine is not None:
            self.engine.venue = v

    def summary(self) -> str:
        snap = self.venue.snapshot()
        lines = [self.cfg_note, self.cal_note,
                 f"alerts: {'Telegram' if self.tg.configured else 'desktop notifications (Telegram not set up)'}",
                 f"NQ mid {snap.price:,.2f}, market open {snap.market_open}"]
        free = 0
        # before the engine exists, the ledger says which accounts are in the bot's own open pairs
        ours = (self.engine.busy_ids() if self.engine else
                {aid for p in self.ledger.open_pairs() for aid in p.ids if p.leg_open(aid)})
        for a in sorted(snap.accounts, key=lambda a: self.venue.labels.get(a.id, a.id)):
            name = self.venue.labels.get(a.id, a.id[-6:])
            if a.kind is Kind.EVAL and not self.cfg.trade_evals:
                status = "evaluation: skipped (no --evals / live_evals = false)"
            elif a.id in self.cfg.exclude_accounts:
                status = "excluded"
            elif not a.active:
                status = "inactive"
            elif a.position is not None:
                status = (f"has a {a.position.side.value} position the bot did not open: left alone"
                          if a.id not in ours else "in a bot pair")
            elif a.balance - a.size >= self.cfg.claim_min_usd:
                status = f"${a.balance - a.size:,.2f} to claim by hand first"
            elif a.kind is Kind.FUNDED and a.balance - a.size >= self.cfg.near_payout_floor_usd:
                status = f"${a.balance - a.size:,.2f} profit, close to payout: held for a top-up by hand"
            else:
                status = "free: may be paired"
                free += 1
            lines.append(f"  {name:12s} {a.kind.value:6s} bal {a.balance:,.2f}  {status}")
        lines += [f"Notional per leg: {self.cfg.leverage_k:g} x account size "
                  f"(${self.cfg.leverage_k * 5000:,.0f} on a $5K account); funded: TP only, no SL; "
                  f"evaluations: {'no TP/SL (Vest closes at pass/fail)' if self.cfg.trade_evals else 'off'}"
                  + (f"; evaluations with a {self.cfg.big_goal_frac:.0%}+ goal: {self.cfg.big_goal_leverage_k:g} x "
                     f"(${self.cfg.big_goal_leverage_k * 5000:,.0f} on $5K), paired only with each other"
                     if self.cfg.big_goal_leverage_k else ""),
                  f"Pairs it could open right now: {free // 2}",
                  f"Entry check now: {self.cal.entry_block(snap.ts) or 'OK'}",
                  f"STOP file:    {os.path.abspath(os.path.join(self.cfg.control_dir, 'STOP'))}",
                  f"FLATTEN file: {os.path.abspath(os.path.join(self.cfg.control_dir, 'FLATTEN'))}",
                  f"Trade log:    {os.path.abspath(self.log.path())}"]
        return "\n".join(lines)

    # ---- loop ----------------------------------------------------------------
    def run(self, pw=None, max_ticks: int | None = None) -> int:
        self.pw = pw
        self.connect()
        try:
            summary = self.summary()
        except Exception as e:           # nothing may be clicked before YES, and nothing here is fatal
            self.log("summary_failed", error=f"{type(e).__name__}: {e}")
            summary = f"(summary incomplete: {type(e).__name__}: {self.label(str(e)).splitlines()[0]})"
        self.out(("LIVE" if self.live else "DRY RUN (nothing will be placed)") + "\n" + summary)
        if self.live:
            what = "funded and evaluation" if self.cfg.trade_evals else "funded"
            self.out(f"\nThe bot will place real orders on the free {what} accounts above, unattended.")
            if getattr(self.args, "yes", False):
                self.out("Confirmed by --yes on the command line.")
                self.log("confirmed", by="--yes")
            elif self.ask("Type YES to start live trading: ").strip() != "YES":
                self.out("Not confirmed. Nothing placed.")
                return 1
        self.engine = Engine(self.cfg if not self.live else self.venue.cfg, self.venue, self.cal,
                             self.ledger, notify=self.notify)
        self.venue.allow_graduate = True
        self.log("start", live=self.live, interval=self.args.interval)
        errors, ticks, logged_out = 0, 0, 0
        offline_since: float | None = None      # internet down: keep retrying instead of stopping
        deadline = time.time() + self.args.minutes * 60 if self.args.minutes else None
        try:
            while (max_ticks is None or ticks < max_ticks) and (deadline is None or time.time() < deadline):
                ticks += 1
                try:
                    self.engine.tick()
                    errors = 0
                    logged_out = 0              # episode over: a later one alerts again
                    offline_since = self._back_online(offline_since)
                    self.log("tick", block=self.engine._last_block, halted=self.engine.halted,
                             unmanaged=sorted(self.label(a) for a in self.engine.unmanaged),
                             open_pairs=len(self.engine.pairs))
                except DryRunStop as e:
                    errors = 0
                    offline_since = self._back_online(offline_since)
                    msg = self.label(str(e))
                    self.log("dry_run_stop", message=msg)
                    if msg not in self.seen_dry:
                        self.seen_dry.add(msg)
                        self.out(f"[{time.strftime('%H:%M:%S')}] dry run, would have: {msg}")
                except Exception as e:
                    errors += 1
                    self.log("tick_error", error=f"{type(e).__name__}: {e}", consecutive=errors)
                    text = f"{type(e).__name__}: {e}"
                    if "logged out" in text:
                        # one alert per episode, and only once it has lasted LOGGED_OUT_TICKS ticks in a
                        # row: a single slow reload is not a logout (2026-12-08: two false alarms)
                        logged_out += 1
                        if logged_out == LOGGED_OUT_TICKS:
                            self.notify(f"ACTION NEEDED: Vest looks logged out in the bot's Edge window ({e}). "
                                        f"Log in again; no new pairs until then.")
                        else:
                            self.out(f"[{time.strftime('%H:%M:%S')}] Vest data not loaded ({logged_out} in a row): {text}")
                    else:
                        self.out(f"[{time.strftime('%H:%M:%S')}] tick failed ({errors} in a row): {text}")
                    edge_gone = False
                    if DISCONNECT.search(text):
                        try:
                            self.connect()
                            self.out("Reattached to Edge.")
                        except Exception as e2:
                            self.log("reattach_failed", error=str(e2))
                            edge_gone = True
                            self.relaunch_edge()
                    if edge_gone or NETWORK.search(text):
                        # no internet: nothing can trade or be watched, and stopping would leave nobody
                        # to notice when it returns. Keep retrying; tell Adam once (Telegram queues it).
                        if offline_since is None and errors >= self.cfg.max_consecutive_errors:
                            offline_since = time.time() - errors * self.args.interval
                            what = ("Edge is closed or not answering and could not be reopened" if edge_gone
                                    else "no internet")
                            self.notify(f"ACTION NEEDED: {what} for {errors} ticks in a row "
                                        f"({text.splitlines()[0][:120]}). Open positions are not being watched. "
                                        f"The bot keeps retrying and tells you when it's back.")
                    elif errors >= self.cfg.max_consecutive_errors:
                        self.notify(f"HALTED: {errors} failed ticks in a row; the bot stopped. Last error: {text}")
                        return 3
                self.heartbeat(ok=errors == 0, errors=errors)
                self.sleep(self.args.interval)
        except KeyboardInterrupt:
            seen = getattr(getattr(self, "venue", None), "seen", None)
            if seen is not None:
                seen.closing = True          # no body reads while Playwright shuts down
            self.out("Stopped (Ctrl+C).")
        self.log("stop", ticks=ticks)
        return 0


def run(args: argparse.Namespace, **kw) -> int:
    r = Runner(args, **kw)
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        return r.run(p)
