"""`python -m vestbot report`: what the bot has earned, from its own ledger (read-only).

Net profit = split (80%) x funded payouts - evaluation fees. Funded payouts are the claim amounts
the bot saw (claim_needed), else the balance gain it read at the close, else an estimate from the
take-profit. Evaluation fees come from each account's plan (10% Goal / 20% Goal) as Vest reported it.

Older ledger rows are corrected here, not in the ledger: a funded leg booked "flat" at exactly the
account size with its partner failed, or "interrupted" and then found with a payout to claim, was a
take-profit claimed before the bot read the result (2026-12-04..12-10, eight of them).
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .config import Config


@dataclass
class Report:
    evals_passed: int = 0
    evals_failed: int = 0
    evals_open: int = 0
    eval_accounts: int = 0
    eval_fees: float = 0.0
    eval_fee_unknown: int = 0
    funded_won: int = 0
    funded_failed: int = 0
    funded_flat: int = 0
    funded_interrupted: int = 0
    funded_open: int = 0
    payouts: float = 0.0
    payout_estimated: int = 0
    corrected: list[str] = field(default_factory=list)
    split: float = 0.8

    @property
    def net(self) -> float:
        return self.split * self.payouts - self.eval_fees

    def lines(self) -> list[str]:
        out = [
            f"Evaluations: {self.eval_accounts} traded, {self.evals_passed} passed, {self.evals_failed} failed, "
            f"{self.evals_open} still open",
            f"  fees: ${self.eval_fees:,.2f}" + (f" ({self.eval_fee_unknown} at the default fee: plan unknown)"
                                                  if self.eval_fee_unknown else ""),
            f"Funded legs: {self.funded_won} won, {self.funded_failed} failed, {self.funded_flat} closed early, "
            f"{self.funded_interrupted} interrupted, {self.funded_open} open",
            f"  payouts: ${self.payouts:,.2f}" + (f" ({self.payout_estimated} estimated from the take-profit)"
                                                  if self.payout_estimated else ""),
            f"Net profit: {self.split:.0%} x ${self.payouts:,.2f} - ${self.eval_fees:,.2f} = ${self.net:,.2f}",
        ]
        if self.corrected:
            out.append(f"Corrected from the ledger ({len(self.corrected)}): " + "; ".join(self.corrected))
        return out


def _fee(plan: str | None, cfg: Config) -> float | None:
    if not plan:
        return None
    if "20% Goal" in plan:
        return cfg.eval_fee_20goal_usd
    if "10% Goal" in plan:
        return cfg.eval_fee_10goal_usd
    return None


def build(db_path: str, cfg: Config, labels: dict[str, str] | None = None) -> Report:
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    events = [{"ts": ts, "kind": k, **json.loads(d)}
              for ts, k, d in db.execute("SELECT ts, kind, data FROM events ORDER BY id")]
    pairs = [json.loads(d) for (d,) in db.execute("SELECT data FROM pairs ORDER BY id")]
    db.close()
    r = Report(split=cfg.split)
    labels = dict(labels or {})
    plans: dict[str, str] = {}
    for e in events:
        if e["kind"] == "edge_account_rules" and e.get("account_id"):
            plans[e["account_id"]] = e.get("plan_name") or plans.get(e["account_id"])
            if str(e.get("account", "")).startswith("Account"):
                labels[e["account_id"]] = e["account"]
    name = lambda aid: labels.get(aid, aid[:8])
    claims: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    closes: dict[tuple[int, str], dict] = {}
    est: dict[tuple[int, str], float] = {}
    opens: dict[int, dict] = {}
    fills: dict[str, list[dict]] = defaultdict(list)
    for e in events:
        k = e["kind"]
        if k == "claim_needed":
            claims[e["account"]].append((datetime.fromisoformat(e["ts"]), e["payout"]))
        elif k == "leg_closed":
            closes[(e["pair"], e["account"])] = e
        elif k == "win_from_claim" and e.get("est_payout"):
            est[(e["pair"], e["account"])] = e["est_payout"]
        elif k == "pair_open":
            opens[e["pair"]] = e
        elif k == "fill":
            fills[e["account"]].append(e)

    def claim_after(aid: str, ts: str, within: timedelta = timedelta(minutes=15)) -> float | None:
        t0 = datetime.fromisoformat(ts)
        for t, amt in claims.get(aid, []):
            if t0 - timedelta(seconds=5) <= t <= t0 + within:
                return amt
        return None

    def tp_estimate(pid: int, aid: str, side: str) -> float | None:
        o = opens.get(pid)
        f = next((x for x in fills.get(aid, []) if x.get("side") == side), None)
        tp = o and o.get("tp_long" if side == "long" else "tp_short")
        if not (o and f and tp):
            return None
        return round(f["notional"] * abs(tp / f["price"] - 1) - 2 * cfg.fee_frac * f["notional"], 2)

    eval_seen: set[str] = set()
    for p in pairs:
        outs = p.get("outcomes") or {}
        ids = [p["long_id"], p["short_id"]]
        if p["kind"] == "eval":
            for aid in ids:
                if aid in eval_seen:
                    continue
                eval_seen.add(aid)
                fee = _fee(plans.get(aid), cfg)
                if fee is None:
                    fee, r.eval_fee_unknown = cfg.eval_fee_10goal_usd, r.eval_fee_unknown + 1
                r.eval_fees += fee
                o = outs.get(aid)
                if o == "passed":
                    r.evals_passed += 1
                elif o in ("failed", "interrupted"):
                    r.evals_failed += 1
                else:
                    r.evals_open += 1
            continue
        for aid in ids:
            side = "long" if aid == p["long_id"] else "short"
            o = outs.get(aid)
            partner = ids[1] if aid == ids[0] else ids[0]
            c = closes.get((p["id"], aid), {})
            if o == "flat" and c.get("balance") is not None and abs(c["balance"] - 5000.0) < 0.005 \
                    and outs.get(partner) == "failed":
                o = "won"
                r.corrected.append(f"pair {p['id']} {name(aid)}: closed early at $5,000.00 -> won")
            elif o == "interrupted" and c and claim_after(aid, c["ts"]) is not None:
                o = "won"
                r.corrected.append(f"pair {p['id']} {name(aid)}: interrupted, then had a payout -> won")
            if o == "won":
                r.funded_won += 1
                amt = claim_after(aid, c["ts"]) if c else None
                if amt is None and c.get("balance") is not None and p.get("start_balance", {}).get(aid):
                    gain = c["balance"] - p["start_balance"][aid]
                    amt = gain if gain > 0 else None
                if amt is None:
                    amt = est.get((p["id"], aid)) or tp_estimate(p["id"], aid, side)
                    r.payout_estimated += 1
                r.payouts += amt or 0.0
            elif o == "failed":
                r.funded_failed += 1
            elif o == "flat":
                r.funded_flat += 1
            elif o == "interrupted":
                r.funded_interrupted += 1
            else:
                r.funded_open += 1
    r.eval_accounts = len(eval_seen)
    return r


def run(cfg: Config) -> int:
    r = build(cfg.db_path, cfg)
    print("\n".join(r.lines()))
    return 0
