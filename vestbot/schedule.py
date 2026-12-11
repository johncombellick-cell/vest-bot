"""When positions must be flat, and when new pairs may start.

Flat windows (no open positions):
  * every Friday 16:10 ET until Sunday 18:00 ET
  * around each listed release (CPI, jobs report, PPI, Fed decisions)
  * listed closures (holidays, early closes)
No new entries (holding is fine): the daily 17:00-18:00 ET pause.

Release dates come from events.toml, which you keep current. The bot refuses to open
new pairs when that file does not cover at least the next 7 days.
"""
from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime
    reason: str

    def contains(self, t: datetime) -> bool:
        return self.start <= t < self.end


def _et(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=ET)


def _as_et(v: datetime) -> datetime:
    return v.replace(tzinfo=ET) if v.tzinfo is None else v.astimezone(ET)


class Calendar:
    def __init__(self, releases: list[tuple[str, datetime]] = (), closures: list[Window] = (),
                 covers_until: date | None = None, *,
                 friday_flat: time = time(16, 10), sunday_open: time = time(18, 0),
                 halt: tuple[time, time] = (time(17, 0), time(18, 0)),
                 release_pre: timedelta = timedelta(minutes=15),
                 release_post: timedelta = timedelta(minutes=15)):
        self.releases = [(n, _as_et(t)) for n, t in releases]
        self.closures = list(closures)
        self.covers_until = covers_until
        self.friday_flat, self.sunday_open, self.halt = friday_flat, sunday_open, halt
        self.release_pre, self.release_post = release_pre, release_post

    @classmethod
    def from_toml(cls, path: str) -> "Calendar":
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
        releases = [(r["name"], r["time"]) for r in raw.get("release", [])]
        closures = [Window(_as_et(c["start"]), _as_et(c["end"]), c["name"]) for c in raw.get("closure", [])]
        return cls(releases, closures, raw.get("covers_until"))

    # ---- windows -------------------------------------------------------------
    def windows(self, start: datetime, end: datetime) -> list[Window]:
        out: list[Window] = []
        d = (start - timedelta(days=3)).astimezone(ET).date()
        while d <= end.astimezone(ET).date():
            if d.weekday() == 4:
                out.append(Window(_et(d, self.friday_flat), _et(d + timedelta(days=2), self.sunday_open), "weekend"))
            d += timedelta(days=1)
        out += [Window(t - self.release_pre, t + self.release_post, name) for name, t in self.releases]
        out += self.closures
        return sorted((w for w in out if w.end > start and w.start < end), key=lambda w: w.start)

    def flat_window_at(self, now: datetime) -> Window | None:
        return next((w for w in self.windows(now, now + timedelta(seconds=1)) if w.contains(now)), None)

    def next_deadline(self, now: datetime) -> datetime:
        """Start of the current or next flat window (now, if inside one)."""
        for w in self.windows(now, now + timedelta(days=14)):
            if w.contains(now):
                return now
            if w.start > now:
                return w.start
        return now + timedelta(days=14)

    # ---- entry checks --------------------------------------------------------
    def in_daily_halt(self, now: datetime) -> bool:
        t = now.astimezone(ET)
        return t.weekday() <= 3 and self.halt[0] <= t.time() < self.halt[1]

    def market_open(self, now: datetime) -> bool:
        t = now.astimezone(ET)
        wd, tt = t.weekday(), t.time()
        weekend = (wd == 4 and tt >= self.halt[0]) or wd == 5 or (wd == 6 and tt < self.sunday_open)
        return not weekend and not self.in_daily_halt(now)

    def coverage_ok(self, now: datetime, min_days: int = 7) -> bool:
        return self.covers_until is not None and self.covers_until >= (now.astimezone(ET).date() + timedelta(days=min_days))

    def entry_block(self, now: datetime) -> str | None:
        if not self.coverage_ok(now):
            return "events.toml does not cover the next 7 days"
        w = self.flat_window_at(now)
        if w:
            return f"flat window: {w.reason}"
        if self.in_daily_halt(now):
            return "daily 17:00-18:00 ET pause"
        return None


def market_calendar_windows(path: str, early_close: time = time(13, 0)) -> list[Window]:
    """Flat windows from a market_calendar.json ({"holidays": {date: name}, "early_closes": {date: name}}).

    Holiday: flat from 16:10 ET the day before until 18:00 ET on the holiday (Globex reopens).
    Early close: flat from `early_close` ET until 18:00 ET that day.
    The engine flattens flatten_lead_minutes before each window starts."""
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    out = []
    for d, name in (raw.get("holidays") or {}).items():
        day = date.fromisoformat(d)
        out.append(Window(_et(day - timedelta(days=1), time(16, 10)), _et(day, time(18, 0)), f"holiday: {name}"))
    for d, name in (raw.get("early_closes") or {}).items():
        day = date.fromisoformat(d)
        out.append(Window(_et(day, early_close), _et(day, time(18, 0)), f"early close: {name}"))
    return out
