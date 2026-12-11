"""A simulated Vest for testing the engine end to end: random-walk NQ, spread, fees,
accounts that fail at their floor and pass at their target, funded accounts and claims."""
from __future__ import annotations

import math
import random
import tempfile
from datetime import date, datetime, timedelta

from .config import Config
from .engine import Engine
from .ledger import Ledger
from .models import Account, Kind, Position, Side
from .schedule import ET, Calendar
from .venue import Fill, LegFailure, Snapshot, Ticket


class SimVenue:
    def __init__(self, start: datetime, calendar: Calendar, cfg: Config, *, price: float = 26700.0,
                 sigma_per_hour: float = 0.0067, half_spread: float = 0.25e-4, fee: float = 0.25e-4,
                 dt_seconds: int = 10, seed: int = 1):
        self.t, self.cal, self.cfg = start, calendar, cfg
        self.price, self.sigma_h, self.hs, self.fee = price, sigma_per_hour, half_spread, fee
        self.dt_s = dt_seconds
        self.rng = random.Random(seed)
        self.accounts: dict[str, Account] = {}
        self.closed_at: dict[str, datetime] = {}
        self.payouts = 0.0
        self.reject_second_leg_once = False
        self._n = 0

    # ---- setup -------------------------------------------------------------
    def _add(self, kind: Kind, size: float) -> Account:
        self._n += 1
        c = self.cfg
        a = Account(id=f"{'E' if kind is Kind.EVAL else 'F'}{self._n:04d}", kind=kind, size=size,
                    balance=size, floor=size * (1 - c.drawdown_frac),
                    target=size * (1 + c.target_frac) if kind is Kind.EVAL else None)
        self.accounts[a.id] = a
        return a

    def buy(self, size: float, n: int) -> list[str]:
        return [self._add(Kind.EVAL, size).id for _ in range(n)]

    # ---- market ------------------------------------------------------------
    def market_open(self) -> bool:
        return self.cal.market_open(self.t)

    def step(self) -> None:
        self.t += timedelta(seconds=self.dt_s)
        if self.market_open():
            self.price *= math.exp(self.sigma_h * math.sqrt(self.dt_s / 3600) * self.rng.gauss(0, 1))
            for a in list(self.accounts.values()):
                pos = a.position
                if not a.active or pos is None:
                    continue
                s = pos.side.sign
                if s * (self.price - pos.sl) <= 0 or self._equity(a) <= a.floor or s * (self.price - pos.tp) >= 0:
                    self._close(a)

    def _equity(self, a: Account) -> float:
        pos = a.position
        s = pos.side.sign
        exit_px = self.price * (1 - s * self.hs)
        return a.balance + s * pos.notional * (exit_px / pos.entry - 1) - self.fee * pos.notional

    def _close(self, a: Account) -> Fill:
        pos = a.position
        s = pos.side.sign
        exit_px = self.price * (1 - s * self.hs)
        a.balance += s * pos.notional * (exit_px / pos.entry - 1) - self.fee * pos.notional
        a.position = None
        if a.balance <= a.floor + 1e-4 * a.size:      # at the floor (to rounding): failed
            a.active = False
            self.closed_at[a.id] = self.t
        elif a.kind is Kind.EVAL and a.balance >= a.target:
            a.active, a.passed = False, True
            self.closed_at[a.id] = self.t
            self._add(Kind.FUNDED, a.size)
        return Fill(a.id, Side.SHORT if s > 0 else Side.LONG, exit_px, pos.notional,
                    self.fee * pos.notional, self.price)

    # ---- Venue interface ---------------------------------------------------
    def snapshot(self) -> Snapshot:
        recent = self.t - timedelta(hours=2)
        accts = [a for a in self.accounts.values() if a.active or self.closed_at.get(a.id, self.t) >= recent]
        return Snapshot(self.t, self.price, self.market_open(), accts)

    def prepare(self, account_id: str, side: Side, notional: float) -> Ticket:
        a = self.accounts[account_id]
        d = a.room / notional - (2 * self.hs + 2 * self.fee)
        return Ticket(account_id, side, notional, self.price, self.price * (1 - side.sign * d))

    def submit_pair(self, legs: list[tuple[Ticket, float, float]]) -> list[Fill]:
        if not self.market_open():
            raise LegFailure("market closed", [])
        fills: list[Fill] = []
        for i, (t, tp, sl) in enumerate(legs):
            a = self.accounts[t.account_id]
            if a.position is not None or not a.active or (i == 1 and self.reject_second_leg_once):
                self.reject_second_leg_once = False
                raise LegFailure(f"order rejected on {a.id}", fills)
            s = t.side.sign
            px = self.price * (1 + s * self.hs)
            a.balance -= self.fee * t.notional
            a.position = Position(t.side, t.notional, px, tp, sl)
            fills.append(Fill(a.id, t.side, px, t.notional, self.fee * t.notional, t.ref_price))
        return fills

    def close_position(self, account_id: str) -> Fill | None:
        a = self.accounts[account_id]
        return self._close(a) if a.position is not None else None

    def set_position_sl(self, account_id: str, price: float) -> dict:
        a = self.accounts[account_id]
        if a.position is None:
            raise LegFailure(f"{account_id} has no position", [])
        a.position.sl = price
        return {"account": account_id, "sl": price}

    def claim(self, account_id: str) -> float:
        a = self.accounts[account_id]
        amount = a.balance - a.size
        a.balance = a.size
        self.payouts += amount * self.cfg.split
        return amount


def run_sim(days: float = 10, evals: int = 120, size: float = 5000, seed: int = 1,
            cfg: Config | None = None, calendar: Calendar | None = None,
            start: datetime | None = None, price_per_eval: float = 81.0, dt_seconds: int = 30,
            check=None) -> dict:
    cfg = cfg or Config(control_dir=tempfile.mkdtemp())
    cal = calendar or Calendar(covers_until=date(2100, 1, 1))
    start = start or datetime(2027, 1, 4, 10, 0, tzinfo=ET)       # a Monday
    venue = SimVenue(start, cal, cfg, seed=seed, dt_seconds=dt_seconds)
    venue.buy(size, evals)
    ledger, messages = Ledger(), []
    eng = Engine(cfg, venue, cal, ledger, notify=messages.append)
    for _ in range(int(days * 86400 / dt_seconds)):
        venue.step()
        eng.tick()
        if check:
            check(venue, eng)

    results = ledger.events("eval_result")
    rounds = ledger.events("funded_round")
    opens = ledger.events("pair_open")
    nearest = [e["nearest"] for e in opens if e["pair_kind"] == "eval" and e["nearest"] is not None]
    passed = sum(e["passed"] for e in results)
    alive_funded = [a for a in venue.accounts.values() if a.kind is Kind.FUNDED and a.active]
    return {
        "eval pairs opened": sum(e["pair_kind"] == "eval" for e in opens),
        "funded pairs opened": sum(e["pair_kind"] == "funded" for e in opens),
        "evaluations resolved": len(results),
        "evaluations passed": passed,
        "pass rate": passed / len(results) if results else float("nan"),
        "expected pass rate": eng.p_eval,
        "funded rounds": len(rounds),
        "funded rounds won": sum(e["won"] for e in rounds),
        "claims": len(ledger.events("claim")),
        "paid to you": venue.payouts,
        "spent on evaluations": evals * price_per_eval,
        "funded accounts still alive": len(alive_funded),
        "max open first-leg pairs": eng.max_first_leg_seen,
        "closest eval entry (x drawdown)": min(nearest, default=float("inf")),
        "interrupted legs": sum(e["outcome"] == "interrupted" for e in ledger.events("leg_closed")),
        "halted": eng.halted,
        "_ledger": ledger,
        "_messages": messages,
    }
