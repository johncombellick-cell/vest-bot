# vestbot

An automation bot for a hedged long/short pair strategy on **Vest** (vestmarkets.com), trading the
Nasdaq 100 perpetual (NAS100-PERP, API symbol NDX-USD-PERP).

Vest has no trading API, so the bot drives Vest's own web page in a dedicated browser window
(Microsoft Edge on Windows; Google Chrome or Edge on macOS) over the Chrome DevTools protocol (Playwright). It reads accounts, positions and prices from the
page and its network traffic, fills the order form and clicks Buy/Sell.

> This is a copy for collaboration. It contains code, tests, example configs and the public
> economic-release calendar only. No trade ledger, logs, browser profile, account data, live
> configs or credentials are included.

---

## 1. What the strategy does

Vest sells prop-style **evaluation** accounts (e.g. $5K with a $300 drawdown and a $500 or $1,000
profit goal). A passed evaluation becomes a **funded** account whose profits can be claimed (Vest
keeps 20% of each payout).

The bot pairs two accounts of the same kind: one **long** and one **short**, same size, opened
seconds apart. Whatever the market does, one leg moves toward its goal and the other toward its
drawdown, so each pair usually produces one pass (or funded win) and one fail.

**Evaluations**
- Only the size slider is set: no take-profit or stop. Vest closes the account itself at pass or fail.
- Evaluations pair only with evaluations of the same plan (10% Goal with 10% Goal, 20% Goal with 20% Goal).
- Layering ("$75 rule"): a new pair only opens when every open pair is at least a quarter of the
  drawdown away from the current price ($75 of P&L on a $5K account), capped by
  `max_open_first_leg_pairs`.
- When Vest shows its "Evaluation Passed" popup, the bot clicks "Go to Funded Account" to graduate
  the account, then returns to the trade page. Passed evaluation accounts are never reused.

**Funded accounts**
- Pairs of fresh funded accounts, so a funded account never trades alone.
- Size plus a take-profit in dollars (about $315 net), set so a win clears Vest's $300 minimum claim.
  No stop is needed: Vest fails the account at its drawdown.
- If one funded leg fails or is closed early, the surviving partner gets a stop at breakeven + $10
  (`funded_be_stop_usd`).
- Claims are manual. A funded account with >= $300 profit sits out of pairing and you get one
  "ACTION NEEDED" alert; $200-299 also sits out with an alert; under $200 it keeps pairing.

**Timing**
- Everything should be flat before Friday's 4:10 PM ET close, before each listed news release
  (jobs, CPI, PPI, Fed) and before holidays/early closes.
- A pair only opens if 1.5x its expected duration fits before the next flat deadline.
- No new entries 9:25-9:45 AM ET (wide fills around the US cash open).

**Circuit breakers** (stop opening new pairs, existing pairs keep running)
- Entry cost above `max_cost_frac`, pass rate or funded win rate drifting from the model,
  too many leg failures in 24 h, a wrong-account order, or a news calendar that doesn't cover the
  next 7 days.

**Code map**

| Module | Role |
|---|---|
| `vestbot/engine.py` | Strategy: pairing, layering, graduation, claims, halts |
| `vestbot/edge.py` | Edge/Vest page adapter: reading the page, order form, clicks, safety checks |
| `vestbot/runner.py` | `run` loop, startup checks, YES prompt, alerts |
| `vestbot/pricing.py`, `rules.py` | Sizing, TP/stop maths, Vest account rules |
| `vestbot/schedule.py` | Flat windows: weekends, releases, holidays |
| `vestbot/safety.py` | Circuit breakers |
| `vestbot/sim.py`, `venue.py` | Simulated Vest for tests and `sim` |
| `vestbot/ledger.py`, `tradelog.py`, `report.py` | SQLite ledger, JSONL trade logs, profit report |
| `vestbot/telegram.py`, `watchdog.py` | Telegram alerts, heartbeat watchdog |
| `vestbot/dryrun.py`, `pair.py` | Dry-run checks and one-off funded pair |
| `mapping/map_vest.py`, `map_pass2.py` | Read-only tools that capture Vest pages to map new UI |

---

## 2. Setup (Windows)

1. **Python 3.11 or newer** (uses `tomllib`).
2. In a PowerShell window in this folder:

       python -m venv .venv
       .\.venv\Scripts\Activate.ps1
       pip install -r requirements.txt

   Playwright attaches to your installed Edge, so `playwright install` is not needed.
3. **Edge window for the bot.** `open_edge.ps1` starts Edge with its own profile folder
   (`edge-profile\`, created on first run) and remote debugging on 127.0.0.1:9222:

       .\open_edge.ps1

   Sign in to Vest in that window. Keep the Positions panel expanded and use only that one tab:
   Vest stores the selected account server-side, so a second tab can make orders land on the
   wrong account. The `edge-profile\` folder holds your Vest sign-in: never share it.
4. **Config:** copy `config.example.toml` to `config.toml` and edit it (see section 3).
5. **Telegram alerts (optional):** set two Windows user environment variables, then open a new
   PowerShell window:

       setx TELEGRAM_BOT_TOKEN "<your bot token>"
       setx TELEGRAM_CHAT_ID "<your chat id>"

   The bot reads them from the environment only; they are never written to files or logs. Without
   them the bot still runs and alerts on the desktop only.

---

## 2b. Setup (macOS)

You do not need a new browser: the bot uses your installed **Google Chrome**, but in a separate
instance with its own profile folder (`browser-profile/`), so your everyday Chrome, its tabs and
sign-ins are untouched. Edge for Mac also works (`VESTBOT_BROWSER=edge`).

1. **Python 3.11 or newer.** Check with `python3 --version`. If it is older, install it from
   python.org or with Homebrew (`brew install python@3.12`).
2. In Terminal, in this folder:

       python3 -m venv .venv
       source .venv/bin/activate
       pip install -r requirements.txt

   Playwright attaches to your installed Chrome, so `playwright install` is not needed.
3. **Browser window for the bot:**

       ./open_browser.sh                      # Chrome
       VESTBOT_BROWSER=edge ./open_browser.sh # or Edge

   A new Chrome window opens on Vest. Sign in to Vest there, keep the Positions panel expanded and
   use only that one tab (same reasons as on Windows). Leave this window open while the bot runs;
   use your normal Chrome for everything else. `browser-profile/` holds your Vest sign-in: never
   share it.
4. **Config:** `cp config.example.toml config.toml` and edit it (section 3).
5. **Telegram alerts (optional):** create `~/.vestbot.env` (outside this folder) with

       export TELEGRAM_BOT_TOKEN="<your bot token>"
       export TELEGRAM_CHAT_ID="<your chat id>"

   then `chmod 600 ~/.vestbot.env` and add `source ~/.vestbot.env` to `~/.zshrc`. The scripts below
   read it too. Without it the bot alerts with macOS notifications (allow notifications for
   "Script Editor" / Terminal if macOS asks).
6. **Keep the Mac awake** during market hours. `run_forever.sh` runs under `caffeinate` for you;
   for a manual run use `caffeinate -ims python -m vestbot run ...`. Keep it plugged in: closing a
   laptop lid still sleeps it unless an external display is attached.

macOS scripts (equivalents of the PowerShell ones):
- `open_browser.sh`: opens the bot's browser on 127.0.0.1:9222 (does nothing if it is already up).
  The bot also runs it itself if the browser disappears.
- `run_forever.sh`: restarts the bot 30 s after it exits, starts the browser if it is down, keeps
  the Mac awake.
- `watchdog.sh` + `./install_watchdog_mac.sh`: a launchd job running the heartbeat watchdog every
  5 minutes (`./install_watchdog_mac.sh --remove` to take it out).

---

## 3. Configuration

All settings and their defaults are in `vestbot/config.py`; `config.toml` overrides only what it
lists, and unknown keys are rejected.

| File | Purpose |
|---|---|
| `config.example.toml` | Starting point for `config.toml` (sizing, spacing, excluded accounts, paths) |
| `config-20goal.example.toml` | Extra settings if you hold Vest "20% Goal" evaluations (15x eval size) |
| `events.toml` | US release dates (jobs, CPI, PPI, FOMC) through **2027-11-30** |
| `events.example.toml` | Format reference for `events.toml` |
| `market_calendar.example.json` | Format for an optional NYSE holiday file (`market_calendar_path`) |

Key settings:
- `leverage_k` (7.5): position = 7.5 x account size.
- `big_goal_leverage_k`, `big_goal_frac`: separate leverage for evaluations with large goals.
- `spacing_frac_of_stop` (0.25) and `max_open_first_leg_pairs` (6): layering.
- `exclude_accounts`: Vest account names the bot must never touch, e.g. `["Account 12"]`.
- `claim_min_usd`, `claim_buffer_usd`, `near_payout_floor_usd`: claim rules.
- `funded_be_stop_usd`: breakeven stop for the surviving funded leg (0 = off).
- `auto_close_enabled` (false): lets the bot click Close in flat windows. Off by default; not yet
  proven live.
- `market_calendar_path`: empty by default. **Holidays are not in `events.toml`**, so either point
  this at a holiday file or add `[[closure]]` entries to `events.toml`.

Live trading is never switched on from a file: it needs `--live` on the command line plus typing
`YES` at startup.

---

## 4. Running

Always dry run first. A dry run reads everything and stops right before each click; nothing is
placed. Dry runs write to `vestbot-dryrun.sqlite`, live runs to `vestbot.sqlite`.

    python -m pytest -q                                   # tests (no Vest, no Edge needed)
    python -m vestbot sim --days 10 --evals 120           # strategy against the simulator
    python -m vestbot dryrun --long "Account 1" --short "Account 2"   # fill both order forms, no clicks
    python -m vestbot run --interval 15                   # dry run of the full loop (funded only)
    python -m vestbot run --evals                         # dry run including evaluation pairs
    python -m vestbot run --evals --live                  # LIVE: asks you to type YES
    python -m vestbot pair --long "Account 1" --short "Account 2" [--live]   # one funded pair
    python -m vestbot setsl --account "Account 1"         # walk the TP/SL editor, saves nothing
    python -m vestbot closetest --account "Account 1"     # walk the Close flow, never confirms
    python -m vestbot report                              # profit / pass / fail / payouts from the ledger

Use your own Vest account names in place of "Account 1" / "Account 2".

Other scripts:
- `run_forever.ps1`: restarts the bot 30 s after it exits and starts Edge if it is down. Live
  restarts wait at the YES prompt unless you add `--yes` yourself.
- `watchdog.ps1`: run from Windows Task Scheduler every 5 minutes; sends a Telegram alert if the
  bot's heartbeat (`logs\heartbeat.json`) is more than 3 minutes old while the market is open.

Every run writes `logs\trades-YYYYMMDD.jsonl` (plan, clicks, fills, slippage, errors) and failure
screenshots to `logs\`.

**Restart:** Ctrl+C in the bot's window, run the start command again, type YES. The bot picks up
its open pairs from the ledger and leaves alone any position it did not open.

---

## 5. Safety

- **STOP file:** create an empty file named `STOP` in `control_dir` (default: this folder) to block
  new pairs. Open pairs keep being managed. Delete it to resume.
- **FLATTEN file:** asks the bot to close everything it opened (needs `auto_close_enabled`;
  otherwise it halts and tells you which accounts to close by hand).
- **Halts:** circuit breakers stop new pairs and send a "HALTED" alert with the reason. A halt
  lasts until the cause is cleared or the bot is restarted.
- **Wrong-account guard:** before each click the bot confirms Vest's selected account, then checks
  the account in Vest's order response. On a mismatch it alerts and writes the STOP file.
- **Market guard:** the bot confirms the page is trading NDX-USD-PERP and the mid price is within
  1% before touching any form.
- **Logged out / no internet:** alerts after 3 failed ticks and keeps retrying; stops after
  `max_consecutive_errors` failed ticks in a row.
- Never close one leg of a pair by hand without checking its partner: Vest shows accounts
  separately, so the other leg becomes unhedged.

---

## 6. Tests

    python -m pytest -q

211 tests, all offline: they use a simulated Vest and fake page objects, so no Edge window,
Vest login or network is needed. All passed on this package on 2026-12-11 (Python 3.13, Linux).

---

## 7. Known limits

- **Closing positions is not automated** in normal use (`auto_close_enabled = false`). Before
  Friday's 4:10 PM ET close or a news release, the bot alerts you to close open pairs by hand.
- **Claims are manual:** click Claim on Vest's Portfolio page.
- **`events.toml` expires 2027-11-30.** Before then, add the next releases from the BLS and Federal
  Reserve calendars and move `covers_until` forward; otherwise the bot stops opening pairs once
  coverage is under 7 days ahead.
- **Holidays** are not included (see `market_calendar_path` above).
- **The page adapter depends on Vest's UI.** Route names, buttons and dialogs have changed before
  (e.g. NQ-PERP renamed NAS100-PERP on 2026-12-05). If Vest changes its page, use
  `mapping/map_vest.py` to capture the new page and update `vestbot/edge.py`. Captures contain your
  account data: do not commit or share them.
- Live parts run on Windows (Edge, PowerShell scripts, toasts) and macOS (Chrome or Edge, shell
  scripts, Notification Center). Tests and the simulator run anywhere.
- Strategy figures (pass rates, costs, durations) come from a model and a few weeks of live data;
  they are not a promise of profit.

---

## Files never to share

`config.toml` and any live config, `vestbot.sqlite`, `vestbot-dryrun.sqlite`, `logs\`,
`edge-profile\`, `browser-profile/`, `~/.vestbot.env`, `mapping\` captures (`.html`, `.png`, `.json`, `.txt`), and your Telegram token
and chat id. `.gitignore` already lists them.
