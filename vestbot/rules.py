"""Which accounts to pair, and when a new evaluation pair may open."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from .models import Account, Kind, Pair


def nearest_spacing(price: float, first_leg_pairs: Iterable[Pair]) -> float:
    """Distance from price to the closest first-leg pair entry, in units of that pair's stop distance."""
    return min((abs(price / p.entry - 1) / p.d_sl for p in first_leg_pairs), default=float("inf"))


def spacing_ok(price: float, first_leg_pairs: Iterable[Pair], frac_of_stop: float) -> bool:
    """The $75 rule: every pair with both accounts open must be at least frac_of_stop of its stop away."""
    return nearest_spacing(price, first_leg_pairs) >= frac_of_stop


def plan_key(a: Account) -> tuple:
    """Accounts that may be paired: same size and, for evaluations, the same profit goal (a "20% Goal"
    eval runs ~2x longer and may trade at another size than a "10% Goal" one)."""
    goal = round((a.target - a.size) / a.size, 2) if a.kind is Kind.EVAL and a.target and a.size else None
    return (a.size, goal)


def pick_pair(candidates: Iterable[Account], max_mismatch_frac: float) -> tuple[Account, Account] | None:
    """Two accounts of the same size (and eval goal) with the closest balances."""
    by_size: dict[tuple, list[Account]] = defaultdict(list)
    for a in candidates:
        by_size[plan_key(a)].append(a)
    best: tuple[float, Account, Account] | None = None
    for (size, _), group in by_size.items():
        group.sort(key=lambda a: a.balance)
        for x, y in zip(group, group[1:]):
            diff = (y.balance - x.balance) / size
            if diff <= max_mismatch_frac and (best is None or diff < best[0]):
                best = (diff, x, y)
    return (best[1], best[2]) if best else None
