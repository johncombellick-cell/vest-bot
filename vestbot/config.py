"""Strategy settings. Defaults follow the playbook plus the $75 spacing rule."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields


@dataclass
class Config:
    # Account rules (1-Step: 10% target, 6% drawdown, 80% split)
    drawdown_frac: float = 0.06
    target_frac: float = 0.10
    split: float = 0.80
    eval_fee_10goal_usd: float = 81.0   # what one 10% Goal evaluation costs (for `vestbot report`)
    eval_fee_20goal_usd: float = 72.0   # 20% Goal evaluation

    # Sizing and brackets
    leverage_k: float = 7.5              # position notional / account size (slider 15% at 50x)
    # Evaluations whose profit target is at least big_goal_frac of their size (Vest's "20% Goal" plan:
    # $1,000 on $5K) can use their own leverage, e.g. 15 -> $75,000 per leg: the same ~23% pass chance
    # as at 7.5x, in about a quarter of the time. 0 = off (they use leverage_k like everything else).
    big_goal_leverage_k: float = 0.0
    big_goal_frac: float = 0.15
    cost_frac_default: float = 1.0e-4    # round-trip cost, fraction of notional, until measured
    eval_tp_buffer_frac: float = 0.001   # evaluation TP clears the target by this much of account size ($5 on $5K)
    fail_price_tolerance: float = 5e-4   # max gap between our stop calculation and Vest's Fail Price

    # Layering: the "$75 rule" = a quarter of the drawdown
    spacing_frac_of_stop: float = 0.25
    max_open_first_leg_pairs: int = 6
    max_balance_mismatch_frac: float = 0.15
    min_room_frac: float = 0.005         # an account this close to its floor is left alone
    pass_tolerance_frac: float = 0.002   # a closed eval this close under its target passed ($10 on $5K: closing fee/funding)
    settle_tolerance_frac: float = 0.01  # a closed account's balance this far below its floor is not settled yet ($50 on $5K)
    settle_wait_seconds: float = 120.0   # wait this long for it to settle, then judge the leg by the price move
    gone_grace_seconds: float = 60.0     # a vanished eval counts as failed only if no promoted account shows up by then

    # Scheduling
    gate_multiplier: float = 1.5         # need this many expected pair-durations before the next flat deadline
    min_lead_hours: float = 1.0
    flatten_lead_minutes: float = 10.0
    vol_halflife_hours: float = 2.0
    vol_prior_per_hour: float = 0.0067   # NQ volatility per sqrt(hour) until measured

    # Claims
    auto_claim: bool = False             # no Claim Profit control found on Vest yet
    claim_min_usd: float = 300.0         # Vest's minimum claim: at or above it the account waits to be claimed
    claim_buffer_usd: float = 15.0       # a funded win should clear the minimum by this much, net of costs
    funded_exit_allowance_usd: float = 4.0   # TP exit slippage + entry slip vs the reference (2026-12-03: ~$3.7)
    funded_win_min_frac: float = 0.8     # a funded leg 'won' only if it gained >= this x claim_min (~its TP); less = closed early
    # Adam, 2026-12-08: when a funded leg fails (or closes early), stop the surviving funded partner at
    # breakeven + this many $ net of fees. 0 = off.
    funded_be_stop_usd: float = 10.0
    be_stop_tries: int = 3            # attempts at the breakeven stop before giving up
    claim_settle_minutes: float = 0.0  # optional wait after a claim; the page is reloaded before its next order anyway
    auto_close_enabled: bool = False  # bot may click a position row Close (flat windows); off until Adam says
    fee_frac: float = 0.000025           # Vest NQ fee per side ("Fee 0.0025%")
    near_payout_floor_usd: float = 200.0 # payout in [this, claim_min): held out of pairing, Adam tops up by hand

    # Circuit breakers
    max_cost_frac: float = 1.5e-4
    min_fills_for_cost: int = 20
    pass_rate_alpha: float = 0.05
    min_evals_for_test: int = 40
    funded_min_win_rate: float = 0.85    # a funded win needs a little past the partner's stop (claim buffer): ~96% expected; a broken hedge is ~50%
    min_funded_rounds_for_test: int = 20
    max_leg_failures_24h: int = 2

    # What the engine opens. `vestbot run` trades funded pairs only unless live_evals = true.
    trade_evals: bool = True             # engine/simulator switch (set from live_evals by `vestbot run`)
    live_evals: bool = False

    # `vestbot run` loop
    max_consecutive_errors: int = 10     # stop the loop after this many failed ticks in a row
    log_dir: str = "logs"

    # Alerts by Telegram, from the TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID environment variables only
    telegram_enabled: bool = True
    # NYSE holidays / early closes, read-only (AI Trading Agent keeps it current). Missing = events.toml only.
    market_calendar_path: str = ""   # e.g. "C:/path/to/market_calendar.json"; empty = events.toml only
    # No new entries around the US cash open (fills there ran 2-3 bp per leg on 2026-12-04). ET, weekdays.
    # Holding and closing are unaffected. Empty strings = off.
    open_no_entry_start: str = "09:25"
    open_no_entry_end: str = "09:45"
    early_close_time: str = "13:00"      # ET; NYSE early close (CME equity futures stop ~13:15, so this is earlier)

    # Live trading through Edge: both this and `run --live` are needed before anything is clicked
    live_trading: bool = False
    cdp_url: str = "http://127.0.0.1:9222"
    # Vest's trade-page route for the Nasdaq 100 perp, newest first: renamed NQ-PERP -> NAS100-PERP on
    # 2026-12-05. The bot opens the first and accepts any; the API symbol stays NDX-USD-PERP.
    trade_routes: list[str] = field(default_factory=lambda: ["NAS100-PERP", "NQ-PERP"])

    # Housekeeping
    exclude_accounts: list[str] = field(default_factory=list)   # accounts the bot must never touch
    db_path: str = "vestbot.sqlite"
    events_path: str = "events.toml"
    control_dir: str = "."               # STOP / FLATTEN files live here


def load(path: str) -> Config:
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    known = {f.name for f in fields(Config)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"unknown config keys: {sorted(unknown)}")
    return Config(**raw)
