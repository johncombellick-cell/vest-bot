"""python -m vestbot pair --long "Account 74" --short "Account 76" [--notional N] [--live]

One-off: open a single FUNDED hedged pair on two named accounts, built exactly as the engine
builds one (notional = leverage_k * size unless --notional, TP from funded_goal, TP only in
"In $" mode, no Stop Loss). Without --live it is a dry run: the tickets are prepared and the
plan printed, and the venue's guard stops before Buy/Sell. With --live it prints the plan and
asks for the exact word YES before anything is clicked. The live Config exists only in memory.

If only one leg fills, it is NOT closed automatically (the close confirmation dialog is not
mapped yet): the filled account is printed and must be closed by hand on Vest.
"""
from __future__ import annotations

import argparse
import dataclasses
from typing import Callable

from .config import Config, load
from .edge import DryRunStop, EdgeVenue, dump
from .models import Kind, Side
from .pricing import bracket, funded_goal
from .tradelog import TradeLog
from .venue import LegFailure


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="vestbot pair")
    ap.add_argument("--long", required=True, help='account for the long leg, e.g. "Account 74"')
    ap.add_argument("--short", required=True, help='account for the short leg, e.g. "Account 76"')
    ap.add_argument("--notional", type=float, help="position notional in $ (default leverage_k * size)")
    ap.add_argument("--config")
    ap.add_argument("--live", action="store_true", help="really place the two orders (asks YES first)")
    return ap.parse_args(argv)


def _loud(msg: str) -> None:
    bar = "!" * 78
    print(f"\n{bar}\n{msg}\n{bar}\n")


def run(args: argparse.Namespace, *, attach: Callable[..., EdgeVenue] | None = None,
        ask: Callable[[str], str] = input, pw=None) -> int:
    base = load(args.config) if args.config else Config()
    dry_cfg = dataclasses.replace(base, live_trading=False)
    attach = attach or EdgeVenue.attach

    def go(pw) -> int:
        # Always plan on a dry-run venue; a live one is only built after YES.
        v = attach(pw, dry_cfg.cdp_url, live=False, cfg=dry_cfg)
        assert not v.live
        tlog = TradeLog(dry_cfg.log_dir, mode="live" if args.live else "dry")
        v.emit = tlog
        v.labels.update(v.account_names())
        snap = v.snapshot()
        byname = {v.labels.get(a.id): a for a in snap.accounts}
        a_long, a_short = byname.get(args.long), byname.get(args.short)
        for name, a in ((args.long, a_long), (args.short, a_short)):
            if a is None:
                print(f"{name} is not in the account switcher.")
                return 1
            if a.kind is not Kind.FUNDED:
                print(f"{name} is not a funded account ({a.kind.value}); this command is for funded pairs.")
                return 1
            if a.position is not None:
                print(f"{name} already has an open position; not opening a pair.")
                return 1
            if a.id in dry_cfg.exclude_accounts:
                print(f"{name} is in exclude_accounts.")
                return 1
        if a_long.id == a_short.id:
            print("Long and short must be different accounts.")
            return 1
        if not snap.market_open:
            print("NQ market is closed.")
            return 1

        notional = args.notional or dry_cfg.leverage_k * a_long.size
        print(f"NQ mid {snap.price:,.2f}. Funded pair, notional ${notional:,.0f} per leg.")
        legs = []
        for acct, side in ((a_long, Side.LONG), (a_short, Side.SHORT)):
            t = v.prepare(acct.id, side, notional)
            b = bracket(side, t.ref_price, notional, acct.balance, acct.floor, funded_goal(acct, dry_cfg.claim_min_usd + dry_cfg.claim_buffer_usd + dry_cfg.funded_exit_allowance_usd),
                        dry_cfg.cost_frac_default)
            gap = abs(b.sl / t.fail_price - 1)
            print(f"  {v.labels[acct.id]:11s} {side.value:5s} bal {acct.balance:,.2f} floor {acct.floor:,.2f} | "
                  f"ref {t.ref_price:,.2f} TP {b.tp:,.2f} | Vest Fail Price {t.fail_price:,.2f} "
                  f"(engine stop {b.sl:,.2f}, gap {gap:.4%}) | no SL")
            if gap > dry_cfg.fail_price_tolerance:
                print(f"Fail Price differs from the engine's stop by more than "
                      f"{dry_cfg.fail_price_tolerance:.2%}; check size and leverage. Nothing placed.")
                return 1
            legs.append((t, b.tp, t.fail_price))

        if not args.live:
            try:
                v.submit_pair(legs)
                print("Dry-run venue let a click through; this should not happen.")
                return 1
            except DryRunStop as e:
                print("Dry run, stopped before the click:", e)
                print("Logged to", tlog.path())
            return 0

        print("\nThis will place BOTH orders above with real money on Vest.")
        if ask("Type YES to place them: ").strip() != "YES":
            print("Not confirmed. Nothing placed.")
            return 1

        live_cfg = dataclasses.replace(dry_cfg, live_trading=True)      # in memory only
        lv = EdgeVenue(v.page, live=True, cfg=live_cfg)
        lv.labels, lv.kinds = dict(v.labels), dict(v.kinds)
        lv.seen = v.seen      # keep the JSON already captured (the page listener feeds both)
        lv.emit = tlog
        assert lv.live
        try:
            fills = lv.submit_pair(legs)
        except LegFailure as e:
            filled = [lv.labels.get(f.account_id, f.account_id) for f in e.filled]
            tlog("leg_failure", error=str(e), filled=filled)
            _loud(f"PAIR ENTRY FAILED: {e}\n"
                  f"FILLED LEG(S): {', '.join(filled) if filled else 'none'}\n"
                  + ("CLOSE IT BY HAND ON VEST NOW (Positions tab -> Close). The bot will not close it."
                     if filled else "No position was opened."))
            return 2
        for f in fills:
            print(f"Filled {lv.labels.get(f.account_id)} {f.side.value} ${f.notional:,.0f} @ {f.price:,.2f}")
        lv.seen.at.pop("/v3/positions/opened", None)
        lv.refresh_data()
        print("/v3/positions/opened:", dump(lv.seen.bodies.get("/v3/positions/opened")))
        print(f"Gap between the two clicks: {getattr(lv, 'last_gap_s', 0):.2f}s. Logged to {tlog.path()}")
        return 0

    if pw is not None:
        return go(pw)
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        return go(p)


def main(argv: list[str] | None = None) -> int:
    return run(parse_args(argv))
