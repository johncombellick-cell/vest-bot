"""python -m vestbot dryrun : exercise the Edge adapter against the live Vest pages without trading.

Reads accounts and positions, fills the order form for a long on one idle account and a short on
another (size, TP and SL), checks Vest's Fail Price against the engine's stop, and stops right
before Buy/Sell. It also finds the Close button of an existing position without clicking it.
Screenshots of each filled form go to mapping/.
"""
from __future__ import annotations

import os
import re

from .config import Config
from .edge import DryRunStop, EdgeVenue, NotMapped, dump, money, position_ids
from .models import Side
from .pricing import bracket, eval_goal, funded_goal, leverage_for
from .models import Kind


def run(cfg: Config, long_name: str | None, short_name: str | None, shots: str = "mapping") -> int:
    from playwright.sync_api import sync_playwright

    os.makedirs(shots, exist_ok=True)
    problems: list[str] = []
    with sync_playwright() as pw:
        v = EdgeVenue.attach(pw, cfg.cdp_url, live=False, cfg=cfg)
        assert not v.live
        start_label = v.active_label()
        print("Active account:", start_label)
        v.labels.update(v.account_names())
        print("Switcher accounts:", sorted(v.labels.values(), key=lambda s: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", s)]))

        snap = v.snapshot()
        raw_cap = v.seen.bodies.get("/v3/capital/accounts/active")
        raw_acc = v.seen.bodies.get("/v3/accounts")
        first = lambda x: (x[0] if isinstance(x, list) and x else x.get("accounts", [None])[0] if isinstance(x, dict) else None)
        print("capital row keys:", sorted((first(raw_cap) or {}).keys()))
        print("accounts row:", dump(first(raw_acc)))
        print(f"NQ mid {snap.price:,.2f}, market open {snap.market_open}")
        for a in snap.accounts:
            pos = f"{a.position.side.value} ${a.position.notional:,.0f} @ {a.position.entry:,.2f} TP {a.position.tp} SL {a.position.sl}" if a.position else "-"
            print(f"  {v.labels.get(a.id, a.id[-4:]):12s} {a.kind.value:6s} size {a.size:,.0f} bal {a.balance:,.2f} "
                  f"floor {a.floor:,.2f} target {a.target} pos {pos}")

        byname = {v.labels.get(a.id): a for a in snap.accounts}
        idle = [a for a in snap.accounts if a.position is None and a.id in v.labels
                and a.id not in cfg.exclude_accounts]
        a_long = byname.get(long_name) if long_name else (idle[0] if idle else None)
        a_short = byname.get(short_name) if short_name else (idle[1] if len(idle) > 1 else a_long)
        if not a_long or not a_short:
            print("Need at least one account without a position for the form test.")
            return 1
        busy = [v.labels.get(a.id) for a in (a_long, a_short) if a.position is not None]
        if busy:
            print(f"SKIPPED the order-form test: {', '.join(busy)} has a live position, and the dry run "
                  f"doesn't touch the form of an account with an open position.")
            return 0

        legs = []
        for acct, side in ((a_long, Side.LONG), (a_short, Side.SHORT)):
            notional = leverage_for(acct, cfg) * acct.size
            t = v.prepare(acct.id, side, notional)
            try:
                tp_txt = v.page.locator('[data-testid="trading-power"]').first.inner_text()
                power = money(tp_txt.replace("K", "").split("$")[-1]) * (1000 if "K" in tp_txt else 1)
                print(f"{v.labels[acct.id]} Trading Power {' '.join(tp_txt.split())} -> ${notional:,.0f} "
                      f"is {notional / power:.1%} of it; typed ${t.amount or notional:,.2f} -> "
                      f"Order Value ${v.last_order_value or 0:,.2f}")
            except Exception as e:
                print(f"{v.labels[acct.id]} Trading Power not read: {e}")
            goal = eval_goal(acct, cfg.eval_tp_buffer_frac) if acct.kind is Kind.EVAL else funded_goal(acct, cfg.claim_min_usd + cfg.claim_buffer_usd + cfg.funded_exit_allowance_usd)
            b = bracket(side, t.ref_price, notional, acct.balance, acct.floor, goal, cfg.cost_frac_default)
            gap = abs(b.sl / t.fail_price - 1)
            ok = gap <= cfg.fail_price_tolerance
            print(f"{v.labels[acct.id]} {side.value} ${notional:,.0f}: Vest Fail Price {t.fail_price:,.2f}, "
                  f"engine stop {b.sl:,.2f} (gap {gap:.4%}) {'OK' if ok else 'MISMATCH'}; TP {b.tp:,.2f}")
            if not ok:
                problems.append(f"Fail Price mismatch on {v.labels[acct.id]}")
            legs.append((t, b.tp, t.fail_price))     # same as the engine: stop at Vest's Fail Price

        for i, leg in enumerate(legs):
            t = leg[0]
            try:
                v.select_account(t.account_id)
                v._fill_form(t.side, t.notional)
                if v.kinds.get(t.account_id) is Kind.EVAL:
                    v._untick_tpsl()
                    print(f"{v.labels[t.account_id]} {t.side.value}: evaluation, TP/SL left off")
                else:
                    info = v._set_brackets(t.side, leg[1], leg[2], notional=t.notional, ref=t.ref_price)
                    sl_box = v.page.locator('input[data-testid="tpsl-input-sl"]').input_value()
                    print(f"{v.labels[t.account_id]} {t.side.value} funded, In $: Profit ${info['tp_usd']:,.2f} "
                          f"-> TP fill {info['tp_fill']:,.2f}; Stop Loss box {sl_box!r} (no SL; Fail Price "
                          f"{info['fail']})")
                    if sl_box:
                        problems.append(f"leg {i + 1}: Stop Loss box not empty")
                v.page.screenshot(path=os.path.join(shots, f"dryrun_leg{i + 1}.png"))
                v._guarded_click(v.SEL_SUBMIT[leg[0].side], f"{leg[0].side.value} on {v.labels[leg[0].account_id]}")
                problems.append("guard let a submit click through")
            except DryRunStop as e:
                print("Stopped before the click:", e)
            except NotMapped as e:
                print("Leg check failed, nothing clicked:", e)
                problems.append(f"leg {i + 1}: {e}")
            finally:
                v.clear_form()
            if v.page.locator('input[data-testid="size-input"]').input_value():
                problems.append("size box not cleared")

        # Both legs back to back, as a live pair would go: time between the two would-be clicks
        try:
            v.submit_pair(legs)
            problems.append("submit_pair returned without stopping")
        except DryRunStop as e:
            print(f"Pair walk-through stopped before both clicks; gap {v.last_gap_s:.2f}s")
        finally:
            v.clear_form()

        # Close button of an existing position (found, not clicked). Funded legs only: an evaluation
        # dry run leaves every other account (and its positions) untouched.
        evals_only = all(v.kinds.get(a.id) is Kind.EVAL for a in (a_long, a_short))
        pids = position_ids(v.seen.bodies.get("/v3/positions/opened") or {})
        held = next((aid for aid in pids if aid in v.labels and aid not in cfg.exclude_accounts), None)
        if evals_only:
            print("Evaluation legs: close-button and Claim Profit checks skipped (other accounts untouched)")
        elif held:
            try:
                v.close_position(held)
                problems.append("close_position returned without stopping")
            except DryRunStop as e:
                print("Close button found, stopped before the click:", e)

        # Claim Profit on the long-leg account (normally Account 76, $0 payout); funded only
        if not evals_only:
            claim_id = a_long.id
            got = v.claim(claim_id)
            print(f"claim({v.labels[claim_id]}) returned {got}")
            if got != 0.0:
                problems.append(f"claim returned {got}")
            try:
                v.claim(claim_id, force_dialog=True)
                problems.append("claim(force_dialog) returned without stopping")
            except DryRunStop as e:
                print("Claim dialog walked, stopped before the click:", e)
            if v.page.locator('[role="dialog"]').count():
                problems.append("a dialog is still open")
            print("after claim checks:", v.page.url)

        # Nothing was traded
        v.seen.at.clear()
        v.refresh_data()
        orders = v.seen.bodies.get("/v3/positions/opened-orders")
        after = position_ids(v.seen.bodies.get("/v3/positions/opened") or {})
        print("open orders after:", orders, "| positions unchanged:", after == pids)
        if after != pids:
            problems.append("positions changed during the dry run")

        # put the window back on the account it started on
        start_id = next((aid for aid, n in v.labels.items() if re.search(rf"\b{re.escape(n)}(?!\d)", start_label)), None)
        if start_id:
            v.select_account(start_id)
        print("Active account now:", v.active_label())

    print("DRY RUN PASSED" if not problems else "DRY RUN PROBLEMS: " + "; ".join(problems))
    return 0 if not problems else 1


def run_setsl(cfg: Config, account: str, price: float | None = None) -> int:
    """python -m vestbot setsl --account "Account 159": walk the positions row's TP/SL editor for that
    account's open position up to the confirm button (dry run only: nothing is saved), with the
    breakeven + funded_be_stop_usd stop the bot would set. Prints what it found."""
    from playwright.sync_api import sync_playwright
    from .pricing import be_plus_stop

    with sync_playwright() as pw:
        v = EdgeVenue.attach(pw, cfg.cdp_url, live=False, cfg=cfg)
        assert not v.live
        found = []
        v.emit = lambda kind, **d: found.append((kind, d))
        v.labels.update(v.account_names())
        snap = v.snapshot()
        acct = next((a for a in snap.accounts if v.labels.get(a.id) == account), None)
        if acct is None or acct.position is None:
            print(f"{account}: no open position (or not in the switcher). Pick an account with an open funded position.")
            return 1
        pos = acct.position
        stop = price or be_plus_stop(pos.side, pos.entry, pos.notional, cfg.funded_be_stop_usd or 10.0, cfg.fee_frac)
        print(f"{account}: {pos.side.value} ${pos.notional:,.0f} @ {pos.entry:,.2f}, TP {pos.tp}; "
              f"breakeven+${cfg.funded_be_stop_usd:,.0f} stop {stop:,.2f}; mid {snap.price:,.2f}")
        ok = False
        try:
            v.set_position_sl(acct.id, stop)
            print("PROBLEM: set_position_sl returned without stopping")
        except DryRunStop as e:
            ok = True
            print("Stopped before the click:", e)
        except Exception as e:
            print(f"Editor walk failed, nothing saved: {type(e).__name__}: {e}")
        for kind, d in found:
            if kind == "sl_dialog":
                print("TP/SL editor text:", d.get("text"))
                print("  buttons:", d.get("buttons"))
                print("  testids:", d.get("testids"))
        print("Screenshot: logs/setsl-*.png")
    print("SETSL DRY RUN PASSED" if ok else "SETSL DRY RUN FAILED")
    return 0 if ok else 1


def run_closetest(cfg: Config, account: str, show_dialog: bool = False) -> int:
    """python -m vestbot closetest --account "Account 227": find that account's NQ position row on the
    Positions tab, check it is the right row (account name, side), scroll it into view, and stop
    before clicking its Close button. With --show-dialog: click the row's Close only to open Vest's
    confirmation (the button is a dialog trigger), record its text and buttons, and back out with
    Escape. Never confirms anything; never touches "Close All". Run it with the bot stopped."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        v = EdgeVenue.attach(pw, cfg.cdp_url, live=False, cfg=cfg)
        assert not v.live
        found = []
        v.emit = lambda kind, **d: found.append((kind, d))
        v.labels.update(v.account_names())
        snap = v.snapshot()
        acct = next((a for a in snap.accounts if v.labels.get(a.id) == account), None)
        if acct is None or acct.position is None:
            print(f"{account}: no open NQ position. Pick an account with an open position.")
            return 1
        pos = acct.position
        print(f"{account}: {pos.side.value} ${pos.notional:,.0f} @ {pos.entry:,.2f}")
        ok = False
        try:
            v.close_position(acct.id, show_dialog=show_dialog)
            print("PROBLEM: close_position returned without stopping")
        except DryRunStop as e:
            ok = True
            print("Stopped:", e)
        except Exception as e:
            print(f"Close walk failed, nothing closed: {type(e).__name__}: {e}")
        for kind, d in found:
            if kind in ("close_row", "close_row_dom", "close_dialog"):
                print(kind, d)
        print("Screenshots: logs/fail-close-*.png (if any)")
    print("CLOSETEST PASSED" if ok else "CLOSETEST FAILED")
    return 0 if ok else 1


def run_flattentest(cfg: Config, show_dialog: bool = False) -> int:
    """python -m vestbot closetest --all: list every position Close All would close, find the
    button, and stop before clicking it. With --show-dialog: open its confirmation only to record
    it, then Escape. Never confirms. Run it with the bot stopped."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        v = EdgeVenue.attach(pw, cfg.cdp_url, live=False, cfg=cfg)
        assert not v.live
        found = []
        v.emit = lambda kind, **d: found.append((kind, d))
        v.labels.update(v.account_names())
        v.snapshot()
        ok = False
        try:
            v.close_all("flatten dry run", show_dialog=show_dialog)
            print("Nothing to close (no open positions)." if not found or not found[0][1].get("positions")
                  else "PROBLEM: close_all returned without stopping")
            ok = not found or not found[0][1].get("positions")
        except DryRunStop as e:
            ok = True
            print("Stopped:", e)
        except Exception as e:
            print(f"Close All walk failed, nothing closed: {type(e).__name__}: {e}")
        for kind, d in found:
            if kind == "close_all_plan":
                for x in d["positions"]:
                    print(f"  would close: {x['account']} {x['symbol']} {x['side']} {x['quantity']}")
            elif kind == "close_all_dialog":
                print("Close All confirmation:", d)
    print("FLATTEN DRY RUN PASSED" if ok else "FLATTEN DRY RUN FAILED")
    return 0 if ok else 1
