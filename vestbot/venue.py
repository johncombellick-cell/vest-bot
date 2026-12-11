"""What the engine needs from Vest. The simulator and the Edge/Chrome driver both implement this.

Orders are only ever market orders with TP/SL triggers that execute at market:
never resting limit orders, so one of your accounts can never fill another (self-matching).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from .models import Account, Side


@dataclass
class Ticket:
    """An order form filled in but not sent: what Vest shows before you click Buy/Sell."""
    account_id: str
    side: Side
    notional: float
    ref_price: float
    fail_price: float
    amount: float | None = None    # what was typed in the USD box to get `notional` (Vest sizes off its own price)


@dataclass
class Fill:
    account_id: str
    side: Side
    price: float
    notional: float
    fee: float
    ref_price: float


@dataclass
class Snapshot:
    ts: datetime
    price: float
    market_open: bool
    accounts: list[Account]


class AccountUnavailable(Exception):
    """The venue cannot select this account (e.g. it is not in Vest's account switcher)."""

    def __init__(self, account_id: str, msg: str):
        super().__init__(msg)
        self.account_id = account_id


class LegFailure(Exception):
    """One or both legs of a pair did not fill. `filled` lists the legs that did."""

    def __init__(self, msg: str, filled: list[Fill], clicked: int | None = None):
        super().__init__(msg)
        self.filled = filled
        # how many legs had Buy/Sell clicked (orders possibly sent); None = unknown, assume all tried
        self.clicked = clicked


class WrongAccount(LegFailure):
    """Vest placed our order on a different account than the one the bot selected (2026-12-03 14:55:
    meant for Account 81, opened on Account 86). `actual` is the account id in Vest's order response."""

    def __init__(self, msg: str, intended: str, actual: str, filled: list[Fill], clicked: int):
        super().__init__(msg, filled, clicked=clicked)
        self.intended = intended
        self.actual = actual


class Venue(Protocol):
    def snapshot(self) -> Snapshot: ...
    def prepare(self, account_id: str, side: Side, notional: float) -> Ticket: ...
    def submit_pair(self, legs: list[tuple[Ticket, float, float]]) -> list[Fill]:
        """Send both market orders as close together as possible. legs: (ticket, tp_price, sl_price)."""
        ...
    def close_position(self, account_id: str) -> Fill | None: ...
    def set_position_sl(self, account_id: str, price: float) -> dict: ...
    def claim(self, account_id: str) -> float: ...
