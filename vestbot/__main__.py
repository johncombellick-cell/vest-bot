"""python -m vestbot sim   |   python -m vestbot run --config config.toml"""
from __future__ import annotations

import argparse

from .config import Config, load
from .schedule import Calendar


def main() -> None:
    ap = argparse.ArgumentParser(prog="vestbot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sim", help="run the strategy against a simulated Vest")
    s.add_argument("--days", type=float, default=10)
    s.add_argument("--evals", type=int, default=120)
    s.add_argument("--size", type=float, default=5000)
    s.add_argument("--seed", type=int, default=1)
    s.add_argument("--config")
    s.add_argument("--events")
    r = sub.add_parser("run", help="run the bot through Edge (dry run unless --live)")
    from .runner import add_args as run_args
    run_args(r)
    d = sub.add_parser("dryrun", help="test the Edge connection on the live pages without trading")
    d.add_argument("--config")
    d.add_argument("--long", help='account for the long leg, e.g. "Account 76"')
    d.add_argument("--short", help='account for the short leg')
    ss = sub.add_parser("setsl", help="walk the TP/SL editor of an open position (dry run, saves nothing)")
    ss.add_argument("--account", required=True, help='e.g. "Account 159"')
    ss.add_argument("--price", type=float)
    ss.add_argument("--config")
    pr = sub.add_parser("pair", help="open one funded pair on two named accounts (dry run unless --live)")
    pr.add_argument("--long", required=True)
    pr.add_argument("--short", required=True)
    pr.add_argument("--notional", type=float)
    pr.add_argument("--config")
    pr.add_argument("--live", action="store_true")
    rp = sub.add_parser("report", help="net profit, passes, fails and payouts from the ledger (read-only)")
    rp.add_argument("--config")
    wd = sub.add_parser("watchdog", help="alert on Telegram if the bot's heartbeat is stale (for a scheduled task)")
    wd.add_argument("--config")
    ct = sub.add_parser("closetest", help="dry run of closing one account's position (never confirms)")
    ct.add_argument("--account", help='e.g. "Account 227"')
    ct.add_argument("--all", action="store_true", help="Close All (flat windows): list what it would close")
    ct.add_argument("--show-dialog", action="store_true",
                    help="open Vest's close confirmation to record it, then back out (nothing is closed)")
    ct.add_argument("--config")
    args = ap.parse_args()

    if args.cmd == "sim":
        from .sim import run_sim
        import tempfile
        cfg = load(args.config) if args.config else Config(control_dir=tempfile.mkdtemp())
        cal = Calendar.from_toml(args.events) if args.events else None
        res = run_sim(args.days, args.evals, args.size, args.seed, cfg=cfg, calendar=cal)
        for k, v in res.items():
            if not k.startswith("_"):
                print(f"{k:34s} {v:,.3f}" if isinstance(v, float) else f"{k:34s} {v}")
    elif args.cmd == "dryrun":
        from .dryrun import run
        cfg = load(args.config) if args.config else Config()
        raise SystemExit(run(cfg, args.long, args.short))
    elif args.cmd == "setsl":
        from .dryrun import run_setsl
        cfg = load(args.config) if args.config else Config()
        raise SystemExit(run_setsl(cfg, args.account, args.price))
    elif args.cmd == "report":
        from .report import run as run_report
        raise SystemExit(run_report(load(args.config) if args.config else Config()))
    elif args.cmd == "watchdog":
        from .watchdog import run as run_watchdog
        raise SystemExit(run_watchdog(load(args.config) if args.config else Config()))
    elif args.cmd == "closetest":
        from .dryrun import run_closetest, run_flattentest
        cfg = load(args.config) if args.config else Config()
        if args.all:
            raise SystemExit(run_flattentest(cfg, args.show_dialog))
        if not args.account:
            ap.error("closetest needs --account or --all")
        raise SystemExit(run_closetest(cfg, args.account, args.show_dialog))
    elif args.cmd == "pair":
        from .pair import run as run_pair
        raise SystemExit(run_pair(args))
    elif args.cmd == "run":
        from .runner import run as run_bot
        raise SystemExit(run_bot(args))


if __name__ == "__main__":
    main()
