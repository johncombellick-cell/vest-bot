"""Bracket prices, pass probabilities, expected durations and a volatility estimate.

All distances are fractions of price (0.0079 = 0.79%). Cost c is the round-trip cost
(spread + fees, entry and exit) as a fraction of notional.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from .models import Account, Kind, Side


@dataclass(frozen=True)
class Bracket:
    sl: float
    tp: float
    d_sl: float
    d_tp: float


def bracket(side: Side, ref_price: float, notional: float, balance: float, floor: float,
            goal_balance: float, cost: float) -> Bracket:
    """Stop where the account reaches its floor, take-profit where it reaches goal_balance, after costs."""
    room = balance - floor
    d_sl = room / notional - cost
    d_tp = (goal_balance - balance) / notional + cost
    if d_sl <= 0 or d_tp <= 0:
        raise ValueError(f"no valid bracket: d_sl={d_sl:.5f} d_tp={d_tp:.5f}")
    s = side.sign
    return Bracket(sl=ref_price * (1 - s * d_sl), tp=ref_price * (1 + s * d_tp), d_sl=d_sl, d_tp=d_tp)


def eval_goal(acct: Account, buffer_frac: float) -> float:
    assert acct.target is not None
    return acct.target + buffer_frac * acct.size


def leverage_for(acct: Account, cfg) -> float:
    """Notional / size for this account: big_goal_leverage_k for evaluations with a big profit goal
    (when enabled), otherwise leverage_k."""
    big = getattr(cfg, "big_goal_leverage_k", 0.0)
    if (big and acct.kind is Kind.EVAL and acct.target and acct.size
            and (acct.target - acct.size) / acct.size >= cfg.big_goal_frac - 1e-9):
        return big
    return cfg.leverage_k


def funded_goal(acct: Account, min_payout: float = 0.0) -> float:
    """Win what the stop would lose (the TP mirrors the partner's stop), but at least enough that the
    account ends `min_payout` above its starting size, so a win can be claimed (Vest's $300 minimum
    plus a buffer and an exit allowance; 2026-12-03 Account 83 won with a $303.75 TP and netted $298.11)."""
    return max(acct.balance + acct.room, acct.size + min_payout)


def pass_probability(d_sl: float, d_tp: float) -> float:
    return d_sl / (d_sl + d_tp)


def expected_pair_hours(d_sl: float, d_tp: float, var_per_hour: float) -> float:
    """Mean time until both legs of a long/short pair have closed (driftless random walk).

    First event at distance m = min(d_sl, d_tp); the remaining leg then sits m from entry
    with |d_tp - d_sl| to one barrier and 2m to the other.
    """
    m = min(d_sl, d_tp)
    return (m * m + 2 * m * abs(d_tp - d_sl)) / var_per_hour


class VolEstimator:
    """EWMA of squared log returns, sampled at most once a minute."""

    def __init__(self, prior_sigma_per_hour: float, halflife_hours: float):
        self.var_h = prior_sigma_per_hour ** 2
        self.halflife_h = halflife_hours
        self._last: tuple[datetime, float] | None = None

    def update(self, ts: datetime, price: float) -> None:
        if self._last is None:
            self._last = (ts, price)
            return
        t0, p0 = self._last
        dt_h = (ts - t0).total_seconds() / 3600
        if dt_h < 1 / 60:
            return
        self._last = (ts, price)
        if dt_h > 0.25:          # gap (restart, market closed): restart sampling, keep estimate
            return
        r = math.log(price / p0)
        w = 1 - 0.5 ** (dt_h / self.halflife_h)
        self.var_h = (1 - w) * self.var_h + w * (r * r / dt_h)

    def reset_anchor(self) -> None:
        self._last = None


def be_plus_stop(side, entry: float, notional: float, profit_usd: float, fee_frac: float,
                 tick: float = 0.25) -> float:
    """Stop price that closes a position `profit_usd` up net of both fees (open + close), rounded to
    the tick on the safe side (more profit, never less). Long: above entry; short: below."""
    import math
    qty = notional / entry
    move = (profit_usd + 2 * fee_frac * notional) / qty
    if side.sign > 0:
        return math.ceil((entry + move) / tick) * tick
    return math.floor((entry - move) / tick) * tick
