"""Plain data types shared by the engine, the venues and the tests."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class Kind(str, Enum):
    EVAL = "eval"
    FUNDED = "funded"


class Side(str, Enum):
    LONG = "long"
    SHORT = "short"

    @property
    def sign(self) -> int:
        return 1 if self is Side.LONG else -1


@dataclass
class Position:
    side: Side
    notional: float
    entry: float
    tp: float | None
    sl: float | None


@dataclass
class Account:
    id: str
    kind: Kind
    size: float                    # nominal size, e.g. 5000
    balance: float                 # realised balance
    floor: float                   # balance at which the account fails
    target: float | None = None    # eval: balance that passes; funded: None
    position: Position | None = None
    active: bool = True            # False once failed, or (eval) passed
    passed: bool = False
    root_id: str | None = None     # Vest: a funded account promoted from an eval carries the eval's id here

    @property
    def room(self) -> float:
        return self.balance - self.floor


# Outcome of one leg of a pair
PASSED, FAILED, WON, FLAT, INTERRUPTED = "passed", "failed", "won", "flat", "interrupted"


@dataclass
class Pair:
    id: int
    kind: Kind
    long_id: str
    short_id: str
    entry: float                   # mid of the two fills
    d_sl: float                    # stop distance, fraction of price
    opened_at: datetime
    start_balance: dict[str, float] = field(default_factory=dict)
    outcomes: dict[str, str] = field(default_factory=dict)   # account id -> outcome
    closed_at: datetime | None = None

    @property
    def ids(self) -> tuple[str, str]:
        return (self.long_id, self.short_id)

    @property
    def is_open(self) -> bool:
        return self.closed_at is None

    def leg_open(self, account_id: str) -> bool:
        return self.is_open and account_id not in self.outcomes

    def first_leg(self) -> bool:
        """Both accounts still hold their positions."""
        return self.is_open and not self.outcomes
