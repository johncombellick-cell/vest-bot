"""Circuit breakers: stop opening pairs when reality drifts from the model."""
from __future__ import annotations

import math
from collections import deque
from datetime import datetime, timedelta

from .config import Config
from .venue import Fill


def poisson_binom_cdf(k: int, ps: list[float]) -> float:
    """P(X <= k) for X = number of successes in independent trials with success chances `ps`
    (evaluations of different plans each have their own pass chance)."""
    dist = [1.0]
    for p in ps:
        nxt = [0.0] * (len(dist) + 1)
        for i, q in enumerate(dist):
            nxt[i] += q * (1 - p)
            nxt[i + 1] += q * p
        dist = nxt
    return min(sum(dist[:k + 1]), 1.0)


def binom_cdf(k: int, n: int, p: float) -> float:
    """P(X <= k) for X ~ Binomial(n, p)."""
    if k >= n:
        return 1.0
    total = 0.0
    for i in range(k + 1):
        total += math.exp(math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1)
                          + i * math.log(p) + (n - i) * math.log1p(-p))
    return min(total, 1.0)


def pair_leg_cost(fills: list[Fill]) -> float:
    """(long fill - short fill) / mid, halved, + average fee/notional. Needs one long and one short."""
    longs = [f for f in fills if f.side.sign > 0]
    shorts = [f for f in fills if f.side.sign < 0]
    if len(longs) != 1 or len(shorts) != 1:
        raise ValueError("a pair needs one long and one short fill")
    lo, sh = longs[0], shorts[0]
    mid = (lo.price + sh.price) / 2
    fee = (lo.fee / lo.notional + sh.fee / sh.notional) / 2
    return (lo.price - sh.price) / mid / 2 + fee


class Breakers:
    def __init__(self, cfg: Config, expected_pass_rate: float):
        self.cfg = cfg
        self.p_eval = expected_pass_rate
        self.leg_costs: deque[float] = deque(maxlen=200)
        self.eval_passed = self.eval_total = 0
        self.eval_expected: list[float] = []      # each finished eval's own expected pass chance
        self.funded_won = self.funded_total = 0
        self.leg_failures: deque[datetime] = deque()

    def record_pair(self, fills: list[Fill]) -> float:
        """Entry cost of one pair, per leg, as a fraction of notional.

        Measured across both legs: the long fill minus the short fill is the spread the pair paid
        (plus any move between the two clicks), so market drift between reading the reference price
        and clicking cancels out. Per leg = half of that + the average fee. Recorded once per leg so
        min_fills_for_cost still counts fills. Returns the per-leg cost."""
        per_leg = pair_leg_cost(fills)
        self.leg_costs.extend([per_leg] * len(fills))
        return per_leg

    def round_trip_cost(self) -> float | None:
        if len(self.leg_costs) < self.cfg.min_fills_for_cost:
            return None
        return 2 * sum(self.leg_costs) / len(self.leg_costs)

    def record_eval(self, passed: bool, expected: float | None = None) -> None:
        """`expected`: that eval's pass chance from its own stop and target (a 10% Goal plan ~37%,
        a 20% Goal plan ~23% on the same $300 stop); defaults to the 10% plan's."""
        self.eval_total += 1
        self.eval_passed += passed
        self.eval_expected.append(self.p_eval if expected is None else expected)

    def record_funded_round(self, won: bool) -> None:
        self.funded_total += 1
        self.funded_won += won

    def record_leg_failure(self, ts: datetime) -> None:
        self.leg_failures.append(ts)

    def trips(self, now: datetime) -> list[str]:
        c, out = self.cfg, []
        cost = self.round_trip_cost()
        if cost is not None and cost > c.max_cost_frac:
            out.append(f"round-trip cost {cost * 1e4:.2f} bp is above {c.max_cost_frac * 1e4:.2f} bp")
        if self.eval_total >= c.min_evals_for_test:
            key = (self.eval_passed, len(self.eval_expected))
            if getattr(self, "_pval_key", None) != key:       # recomputed only when an eval finishes
                self._pval_key, self._pval = key, poisson_binom_cdf(self.eval_passed, self.eval_expected)
            pval = self._pval
            if pval < c.pass_rate_alpha:
                exp = sum(self.eval_expected) / len(self.eval_expected)
                out.append(f"pass rate {self.eval_passed}/{self.eval_total} is significantly below "
                           f"the expected {exp:.0%} for these plans (p={pval:.3f})")
        if self.funded_total >= c.min_funded_rounds_for_test and self.funded_won / self.funded_total < c.funded_min_win_rate:
            out.append(f"funded rounds won {self.funded_won}/{self.funded_total}")
        while self.leg_failures and self.leg_failures[0] < now - timedelta(hours=24):
            self.leg_failures.popleft()
        if len(self.leg_failures) >= c.max_leg_failures_24h:
            out.append(f"{len(self.leg_failures)} failed pair entries in 24h")
        return out
