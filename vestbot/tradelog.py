"""JSON-lines trade log: logs/trades-YYYYMMDD.jsonl, one object per event, plus the ledger.

Events: plan (accounts, sides, notional, typed amount, ref price, Fail Prices, TP), click /
dry_click (timestamp, Order Value, TP $ and TP fill price), order_ack, gap, fill (price, qty,
fee, slippage vs ref), error, notify, tick_error, and whatever the runner adds.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone


class TradeLog:
    def __init__(self, folder: str = "logs", ledger=None, mode: str = "dry", echo: bool = False):
        self.folder, self.ledger, self.mode, self.echo = folder, ledger, mode, echo
        os.makedirs(folder, exist_ok=True)

    def path(self, now: datetime | None = None) -> str:
        now = now or datetime.now().astimezone()
        return os.path.join(self.folder, f"trades-{now:%Y%m%d}.jsonl")

    def __call__(self, kind: str, **data) -> None:
        now = datetime.now(timezone.utc)
        rec = {"ts": now.isoformat(timespec="milliseconds"), "mode": self.mode, "kind": kind, **data}
        line = json.dumps(rec, default=str)
        with open(self.path(), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        if self.ledger is not None:
            try:
                self.ledger.log(now, f"edge_{kind}", mode=self.mode, **data)
            except Exception:
                pass
        if self.echo:
            print(line, flush=True)
