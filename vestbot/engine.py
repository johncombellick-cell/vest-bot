"""The trading loop. Call tick() about once a second.

Each tick:
  1. read the state of every account from Vest
  2. record legs that closed (passed / failed / won) and finished pairs
  3. leave alone any position the bot did not open
  4. flatten everything if a flat window (Friday close, release, holiday) is near
  5. claim funded profits
  6. pair fresh funded accounts (never one alone)
  7. open at most one evaluation pair, only if the $75 rule, the open-pair cap,
     the calendar and the circuit breakers all allow it
"""
from __future__ import annotations

import os
from collections.abc import Callable
from datetime import datetime, time, timedelta, timezone

from .config import Config
from .ledger import Ledger
from .models import (FAILED, FLAT, INTERRUPTED, PASSED, WON, Account, Kind, Pair, Side)
from .pricing import (be_plus_stop, VolEstimator, bracket, eval_goal, expected_pair_hours, funded_goal,
                      leverage_for, pass_probability)
from .rules import nearest_spacing, pick_pair, spacing_ok
from .safety import Breakers
from .schedule import ET, Calendar
from .venue import WrongAccount, AccountUnavailable, Fill, LegFailure, Venue


class _ManualPair:
    """Stands in for a Pair in _be_stop's alerts and ledger records."""
    def __init__(self, label: str) -> None:
        self.id = label


class Engine:
    def __init__(self, cfg: Config, venue: Venue, calendar: Calendar, ledger: Ledger,
                 notify: Callable[[str], None] | None = None):
        self.cfg, self.venue, self.cal, self.ledger = cfg, venue, calendar, ledger
        self.notify = notify or (lambda msg: print(msg, flush=True))
        self.pairs: list[Pair] = ledger.open_pairs()
        self.next_id = ledger.max_pair_id() + 1
        self.vol = VolEstimator(cfg.vol_prior_per_hour, cfg.vol_halflife_hours)
        k = cfg.leverage_k
        self.p_eval = pass_probability(cfg.drawdown_frac / k - cfg.cost_frac_default,
                                       cfg.target_frac / k + cfg.cost_frac_default)
        self.breakers = Breakers(cfg, self.p_eval)
        self.eval_expect: dict[str, float] = {}      # eval account -> its pass chance at entry
        self.claim_notified: dict[str, float] = {}    # account -> payout we told Adam to claim
        self.near_payout_notified: set[str] = set()   # accounts we told Adam are close to payout
        self.skip_logged: set[tuple[str, str]] = set()  # (account, reason) already logged as skipped
        self._replay()
        self.halted: str | None = None
        self.be_stops: set[tuple[int, str]] = set()   # (pair, account) given a breakeven stop
        self.be_stop_tries: dict[tuple[int, str], int] = {}   # failed attempts so far
        self.open_window_logged = None       # ET date the cash-open window was last logged
        self.unmanaged: set[str] = set()
        self.last_pos: dict = {}          # account -> its position as last seen (for how a leg ended)
        self.bracket_missing: dict[str, int] = {}   # account -> ticks in a row seen without its TP
        # funded positions Adam opened by hand as a hedged pair: account -> (partner, its balance when
        # the pair was found, label). Only for the breakeven stop; the bot never closes or pairs them.
        self.manual_pairs: dict[str, tuple[str, float, str]] = {}
        self._last_block: str | None = None
        self.close_by_hand: set[str] = set()          # accounts we asked Adam to close himself
        self.close_tried: dict[str, datetime] = {}    # last close attempt per account
        self.bracket_closing: set[int] = set()        # pairs being closed for a missing bracket
        self.close_all_tried = False                  # Close All used in the current flat window
        self.max_first_leg_seen = 0
        self.unselectable: dict[str, datetime] = {}   # accounts the venue could not select -> when
        self.unselectable_alerted: set[str] = set()
        self.unselectable_since: dict[str, datetime] = {}   # first failed selection (alert after 10 min)
        self.fail_mismatch: dict[str, datetime] = {}  # accounts whose Fail Price disagreed -> when
        self.fail_mismatch_alerted: set[str] = set()
        self.graduate_tried: dict[str, datetime] = {}
        self.entry_cooldown: dict[str, datetime] = {}    # accounts whose form failed before any click
        self.just_claimed: dict[str, datetime] = {}      # funded accounts whose payout was just claimed
        self.reload_before: set[str] = set()              # claimed: reload the page before their next order
        self.entry_alerted: set[str] = set()
        self.graduate_alerted: set[str] = set()
        self.gone_since: dict[str, datetime] = {}     # eval accounts that vanished, waiting for a promotion

    # ---- startup -----------------------------------------------------------
    def _replay(self) -> None:
        """Rebuild circuit-breaker statistics from the ledger after a restart. Entry costs are
        recomputed per pair from the fills logged just before each pair_open (older ledgers logged
        a per-leg cost against a stale reference price, which counted market drift as cost)."""
        pending: list[Fill] = []
        for e in self.ledger.events():
            if e["kind"] == "fill":
                pending.append(Fill(e["account"], Side(e["side"]), e["price"], e["notional"], e["fee"],
                                    e["ref_price"]))
                continue
            if e["kind"] == "pair_open" and len(pending) == 2:
                try:
                    self.breakers.record_pair(pending)
                except ValueError:
                    pass
            if e["kind"] in ("pair_open", "leg_failure"):
                pending = []
            if e["kind"] == "pair_open":
                self.eval_expect.update(e.get("p_pass") or {})
                # paired again means that payout was claimed: a later one must alert again
                # (2026-12-08: Account 170's alert of 19:15 still muted its next payout at 23:35)
                for aid in (e.get("long"), e.get("short")):
                    self.claim_notified.pop(aid, None)
            if e["kind"] == "claim_seen":
                self.claim_notified.pop(e.get("account"), None)
            if e["kind"] == "eval_result":
                self.breakers.record_eval(e["passed"], self.eval_expect.get(e["account"]))
            elif e["kind"] == "funded_round":
                self.breakers.record_funded_round(e["won"])
            elif e["kind"] == "claim_needed":
                self.claim_notified[e["account"]] = e["payout"]
            elif e["kind"] == "near_payout":
                self.near_payout_notified.add(e["account"])
            elif e["kind"] == "leg_failure" and self._order_sent(e):
                self.breakers.record_leg_failure(datetime.fromisoformat(e["ts"]))

    @staticmethod
    def _order_sent(e: dict) -> bool:
        """Did this logged entry failure send an order? Older records have no "clicked": count them
        only if a leg was filled (and closed). The two of 2026-12-03 14:43 failed before any click."""
        if e.get("clicked") is not None:
            return e["clicked"] > 0
        return bool(e.get("closed")) or e.get("pair") is not None

    # ---- helpers -----------------------------------------------------------
    def cost(self) -> float:
        rt = self.breakers.round_trip_cost()
        # measured cost can come out slightly negative (the market moved our way between the clicks)
        return self.cfg.cost_frac_default if rt is None else max(rt, 0.0)

    def busy_ids(self) -> set[str]:
        return {aid for p in self.pairs if p.is_open for aid in p.ids if p.leg_open(aid)}

    def _usable(self, a: Account) -> bool:
        return (a.active and a.position is None and a.room >= self.cfg.min_room_frac * a.size
                and a.id not in self.busy_ids()
                and a.id not in self.unmanaged and a.id not in self.cfg.exclude_accounts
                and a.id not in self.unselectable and a.id not in self.entry_cooldown
                and a.id not in self.fail_mismatch and a.id not in self.just_claimed)

    def _control(self, name: str) -> bool:
        return os.path.exists(os.path.join(self.cfg.control_dir, name))

    # ---- main loop ---------------------------------------------------------
    def tick(self) -> None:
        snap = self.venue.snapshot()
        now, price = snap.ts, snap.price
        self._now = now
        accts = {a.id: a for a in snap.accounts}
        self._price = price
        if snap.market_open:
            self.vol.update(now, price)
        self._reconcile(accts, now, price)
        self._closed_by_hand(accts, now)
        for a in accts.values():
            if a.position is not None:
                self.last_pos[a.id] = a.position
        self._graduate(accts, now)
        self._relay_notices()
        self._watch_unmanaged(accts, now, price)
        self._check_brackets(accts, now)
        if self._flatten_due(now):
            self._flatten(accts, now)
            return
        self.close_all_tried = False
        self._claims(accts, now)
        block = self._entry_block(now, snap.market_open)
        if block:
            if block != self._last_block:
                self.ledger.log(now, "entries_blocked", reason=block)
            self._last_block = block
            return
        self._last_block = None
        self._expire_unselectable(now)
        self._open_funded(accts, now)
        if self.cfg.trade_evals:
            self._open_eval(accts, now, price)
        self.max_first_leg_seen = max(self.max_first_leg_seen,
                                      sum(p.first_leg() for p in self.pairs if p.kind is Kind.EVAL))

    # ---- 2. legs and pairs that closed -------------------------------------
    def _outcome(self, p: Pair, aid: str, a: Account | None, accts: dict[str, Account]) -> str:
        """How a leg ended. On Vest an evaluation that reaches its target is closed by Vest and
        promoted: the eval account leaves /capital/accounts/active and a new funded account appears
        whose root_account_id is the eval's id (seen 2026-12-02 on Accounts 74/76). So:
        PASSED  = a promoted account points back at it, the account itself moved to a funded stage,
                  or its balance reached the target;
        FAILED  = gone with no promotion, inactive, or balance at/below the floor."""
        if p.kind is Kind.EVAL:
            if any(x.root_id == aid for x in accts.values()):
                return PASSED
            if a is not None and (a.passed or a.kind is Kind.FUNDED
                                  or (a.target is not None and a.position is None and a.balance
                                      >= a.target - self.cfg.pass_tolerance_frac * a.size)):
                return PASSED     # Vest passes on equity; the closing fee can leave the balance a few $ short
        if a is None or (not a.active and not a.passed):
            return FAILED
        if a.passed:
            return PASSED
        if a.balance <= a.floor + 1e-6:
            return FAILED
        # A funded win is its take-profit: at least the claim minimum (~$319 on a fresh account). A
        # leg closed at market for a few dollars (2026-12-08: 158 +$6.37, 166's funded +$12.58) is not
        # a win: its partner is left without the profit that pays for it. Counted as FLAT.
        gain = a.balance - p.start_balance[a.id]
        if p.kind is Kind.FUNDED and gain >= self.cfg.funded_win_min_frac * self.cfg.claim_min_usd:
            return WON
        if p.kind is Kind.FUNDED and self._claimed_win(p, aid, a, accts):
            return WON
        return FLAT

    def _pair_tags(self, p: Pair, now: datetime) -> dict:
        """For later analysis (2026-12-10): when the pair opened, and how far its entry is from the
        other open pairs (nearest, and the most recently opened one), in index points."""
        others = [q for q in self.pairs if q is not p and q.is_open]
        last = max(others, key=lambda q: q.opened_at, default=None)
        return {"opened_utc": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
                "opened_et": now.astimezone(ET).strftime("%Y-%m-%d %H:%M:%S"),
                "open_pairs_before": len(others),
                "spacing_pts": round(min(abs(p.entry - q.entry) for q in others), 2) if others else None,
                "prev_spacing_pts": round(p.entry - last.entry, 2) if last else None}

    def _claimed_win(self, p: Pair, aid: str, a: Account, accts: dict[str, Account]) -> bool:
        """A funded leg that hit its take-profit and was claimed before the bot read the result: the
        balance is back at exactly the account size (a market close leaves fees, never a round
        $5,000.00), and the hedge says it won: its partner failed, or the market is at its TP.
        2026-12-04..12-10: eight such wins were booked as "closed early" at $5,000.00."""
        if abs(a.balance - a.size) > 0.005:
            return False
        partner = next((x for x in p.ids if x != aid), None)
        pa = accts.get(partner) if partner else None
        partner_failed = partner is not None and (p.outcomes.get(partner) == FAILED or pa is None
                                                  or not pa.active or pa.balance <= pa.floor + 1e-6)
        pos, price = self.last_pos.get(aid), getattr(self, "_price", None)
        at_tp = (pos is not None and pos.tp is not None and price is not None
                 and pos.side.sign * (price - pos.tp) >= -0.001 * pos.tp)
        if not (partner_failed or at_tp):
            return False
        est = None
        if pos is not None and pos.tp is not None and pos.entry:
            est = round(pos.notional * abs(pos.tp / pos.entry - 1) - 2 * self.cfg.fee_frac * pos.notional, 2)
        self.ledger.log(self._now, "win_from_claim", pair=p.id, account=aid, partner_failed=partner_failed,
                        at_tp=at_tp, est_payout=est)
        return True

    def _be_stop(self, p: Pair, aid: str, accts: dict[str, Account], now: datetime,
                 price: float | None) -> None:
        """Adam, 2026-12-08: once a funded pair's other leg has failed or closed early, the survivor is
        unhedged. Put a stop on it at breakeven + funded_be_stop_usd (net of both fees), keeping its
        take-profit, so it can no longer lose. If the market is already through that price, or Vest
        won't take the stop, tell Adam instead. Once per account and pair."""
        usd = self.cfg.funded_be_stop_usd
        key = (p.id, aid)
        if usd <= 0 or key in self.be_stops:
            return
        a = accts.get(aid)
        pos = a.position if a else None
        if pos is None:
            self.be_stops.add(key)
            return
        stop = be_plus_stop(pos.side, pos.entry, pos.notional, usd, self.cfg.fee_frac)
        name = aid
        if pos.sl is not None and pos.side.sign * (pos.sl - pos.entry) > 0:
            # already has a stop past breakeven (Adam set it by hand after an alert, or an earlier
            # try landed); a stop on the losing side of entry does not count
            self.be_stops.add(key)
            self.ledger.log(now, "be_stop_present", pair=p.id, account=aid, stop=stop, sl=pos.sl)
            return
        if price is not None and pos.side.sign * (price - stop) <= 0:
            self.be_stops.add(key)
            self.ledger.log(now, "be_stop_skipped", pair=p.id, account=aid, stop=stop, price=price)
            self.notify(f"ACTION NEEDED: funded pair {p.id}: {name} ({pos.side.value} @ {pos.entry:,.2f}) is "
                        f"unhedged, but price {price:,.2f} is already past its breakeven+${usd:,.0f} stop "
                        f"{stop:,.2f}, so the bot did not set it. Decide by hand: close it, or let it run to "
                        f"its take-profit or floor.")
            return
        try:
            info = self.venue.set_position_sl(aid, stop)
        except Exception as e:
            # 2026-12-08: a toast made all three tries of the day fail. Try again on the next ticks
            # (unless a stop shows up first); alert at once so Adam can set it by hand meanwhile.
            tries = self.be_stop_tries.get(key, 0) + 1
            self.be_stop_tries[key] = tries
            last = tries >= self.cfg.be_stop_tries
            if last:
                self.be_stops.add(key)
            err = " ".join(f"{type(e).__name__}: {e}".split("Call log:")[0].split())[:200]
            self.ledger.log(now, "be_stop_failed", pair=p.id, account=aid, stop=stop, attempt=tries,
                            error=f"{type(e).__name__}: {e}")
            if tries == 1 or last:
                more = ("Giving up." if last else
                        f"The bot will retry up to {self.cfg.be_stop_tries - 1} more time(s), "
                        f"and stops retrying once it sees a stop on the position.")
                self.notify(f"ACTION NEEDED: funded pair {p.id}: {name} ({pos.side.value} @ {pos.entry:,.2f}) is "
                            f"unhedged and the bot could not set its stop ({err}). Set a stop at "
                            f"{stop:,.2f} (breakeven + ${usd:,.0f}) by hand on Vest. {more}")
            return
        self.be_stops.add(key)
        self.ledger.log(now, "be_stop", pair=p.id, account=aid, stop=stop, side=pos.side.value,
                        entry=pos.entry, info=info)
        self.notify(f"Funded pair {p.id}: partner closed, so set a stop at {stop:,.2f} (breakeven + "
                    f"${usd:,.0f}) on {name} ({pos.side.value} @ {pos.entry:,.2f}); its take-profit stays.")

    def _unsettled(self, a: Account | None) -> bool:
        """Right after Vest closes a position, the free-cash figure the bot reads can still exclude
        the margin and P&L of that position (Account 79, 2026-12-02: read $4,256.87 22 s after the
        liquidation; Vest's Account Value was $4,699.64). No real outcome lands that far below the
        floor (Vest closes at the floor with a few dollars of slippage), so such a balance is not
        trusted for pass/fail."""
        return (a is not None and a.position is None
                and a.balance < a.floor - self.cfg.settle_tolerance_frac * a.size)

    def _outcome_from_price(self, p: Pair, aid: str, price: float) -> str:
        """Fallback when the balance never settles: which way the market went for this leg."""
        side = Side.LONG if aid == p.long_id else Side.SHORT
        moved = side.sign * (price / p.entry - 1)
        if p.kind is Kind.EVAL:
            return PASSED if moved > 0 else FAILED
        return WON if moved > 0 else FAILED

    def _reconcile(self, accts: dict[str, Account], now: datetime, price: float | None = None) -> None:
        for p in self.pairs:
            changed = False
            if p.kind is Kind.FUNDED and len(p.outcomes) == 1:
                # one leg already closed on an earlier tick (or before a restart): its partner's
                # breakeven stop, if it is still due (failed before, or never tried)
                [(gone, out)] = p.outcomes.items()
                partner = next((x for x in p.ids if x != gone), None)
                if out in (FAILED, FLAT) and partner and p.leg_open(partner) and not self._flatten_due(now):
                    self._be_stop(p, partner, accts, now, price)
            for aid in p.ids:
                if not p.leg_open(aid):
                    continue
                a = accts.get(aid)
                if a is not None and a.active and a.position is not None:
                    self.gone_since.pop(aid, None)
                    continue
                if (a is None and p.kind is Kind.EVAL and self._outcome(p, aid, a, accts) == FAILED
                        and (now - self.gone_since.setdefault(aid, now)).total_seconds()
                        < self.cfg.gone_grace_seconds):
                    continue     # vanished: give Vest a moment to show the promoted funded account
                promoted = p.kind is Kind.EVAL and any(x.root_id == aid for x in accts.values())
                how = "balance"
                if self._unsettled(a) and not promoted:
                    first = self.gone_since.setdefault(aid, now)
                    if (now - first).total_seconds() < self.cfg.settle_wait_seconds:
                        continue     # Vest has not credited the closed position yet: wait for it
                    if price is None:
                        continue
                    how = "price"    # still unsettled: judge by the market move from entry
                self.gone_since.pop(aid, None)
                out = (self._outcome_from_price(p, aid, price) if how == "price"
                       else self._outcome(p, aid, a, accts))
                p.outcomes[aid] = out
                changed = True
                lp = self.last_pos.get(aid)      # as seen on the last tick it was open: shows hand edits
                self.ledger.log(now, "leg_closed", pair=p.id, account=aid, outcome=out,
                                balance=a.balance if a and how == "balance" else None,
                                read_balance=a.balance if a else None, decided_by=how,
                                last_tp=lp.tp if lp else None, last_sl=lp.sl if lp else None,
                                last_entry=lp.entry if lp else None)
                partner = next((x for x in p.ids if x != aid), None)
                if (p.kind is Kind.FUNDED and out == FLAT and partner and p.leg_open(partner)
                        and how == "balance"):
                    gain = (a.balance - p.start_balance[aid]) if a else 0.0
                    pa = accts.get(partner)
                    side = "long" if partner == p.long_id else "short"
                    pos = pa.position if pa else None
                    entry = pos.entry if pos else p.entry
                    tp = f"{pos.tp:,.2f}" if pos and pos.tp else "none"
                    fail = None
                    if pos and pos.notional and pa:
                        room = (pa.balance - pa.floor) / pos.notional
                        fail = entry * (1 - room) if side == "long" else entry * (1 + room)
                    self.ledger.log(now, "leg_closed_early", pair=p.id, account=aid, gain=round(gain, 2),
                                    partner=partner, partner_side=side, partner_entry=entry,
                                    partner_tp=pos.tp if pos else None, partner_fail=fail)
                    self.notify(f"ACTION NEEDED: funded pair {p.id}: {aid} closed at ${gain:+,.2f}, not at its "
                                f"take-profit, so {partner} ({side} @ {entry:,.2f}, TP {tp}, Fail Price "
                                f"{'~' + format(fail, ',.2f') if fail else 'unknown'}) is now unhedged: nothing "
                                f"covers its loss. The bot keeps it out of new pairs until it closes.")
                if (p.kind is Kind.FUNDED and out in (FAILED, FLAT) and partner and p.leg_open(partner)
                        and not self._flatten_due(now)):
                    self._be_stop(p, partner, accts, now, price)
                if p.kind is Kind.EVAL and out in (PASSED, FAILED):
                    self.breakers.record_eval(out == PASSED, self.eval_expect.get(aid))
                    self.ledger.log(now, "eval_result", account=aid, passed=out == PASSED,
                                    expected=self.eval_expect.get(aid))
                    if out == PASSED:
                        self.notify(f"Evaluation {aid} passed")
            if len(p.outcomes) == 2:
                p.closed_at = now
                if p.kind is Kind.FUNDED and not ({INTERRUPTED, FLAT} & set(p.outcomes.values())):
                    won = WON in p.outcomes.values()
                    self.breakers.record_funded_round(won)
                    self.ledger.log(now, "funded_round", pair=p.id, won=won)
            if changed:
                self.ledger.save_pair(p)
        self.pairs = [p for p in self.pairs if p.is_open]

    # ---- 3. positions the bot did not open ---------------------------------
    def _watch_unmanaged(self, accts: dict[str, Account], now: datetime,
                         price: float | None = None) -> None:
        busy = self.busy_ids()
        new = []
        for a in accts.values():
            if a.active and a.position is not None and a.id not in busy:
                if a.id not in self.unmanaged:
                    self.unmanaged.add(a.id)
                    new.append(a)
            elif a.id in self.unmanaged and (a.position is None or not a.active):
                self.unmanaged.discard(a.id)
        self._manual_survivors(accts, now, price)
        for a in new:
            partner = self._manual_partner(a, accts)
            self.ledger.log(now, "unmanaged", account=a.id, partner=partner)
            if a.kind is not Kind.FUNDED or not self.cfg.funded_be_stop_usd > 0:
                self.notify(f"{a.id} has a position the bot did not open; leaving that account alone")
            elif partner:
                if partner not in self.manual_pairs:
                    label = f"opened by hand ({min(a.id, partner)} / {max(a.id, partner)})"
                    self.manual_pairs[a.id] = (partner, a.balance, label)
                    self.manual_pairs[partner] = (a.id, accts[partner].balance, label)
                    self.ledger.log(now, "manual_pair", accounts=[a.id, partner])
                    self.notify(f"{a.id} and {partner} have positions the bot did not open, hedging each other. "
                                f"The bot leaves them alone, except: if one fails or closes early, it puts the "
                                f"breakeven+${self.cfg.funded_be_stop_usd:,.0f} stop on the other.")
            else:
                self.notify(f"{a.id} has a position the bot did not open and no opposite partner the bot can "
                            f"identify; leaving that account alone, and it will NOT get a breakeven stop.")

    def _manual_partner(self, a: Account, accts: dict[str, Account]) -> str | None:
        """The one other funded account holding the opposite position of about the same size and entry
        that the bot did not open either; None when there is none, or more than one (no guessing)."""
        if a.kind is not Kind.FUNDED or a.position is None:
            return None
        if a.id in self.manual_pairs:
            return self.manual_pairs[a.id][0]
        pos, busy = a.position, self.busy_ids()
        found = [b.id for b in accts.values()
                 if b.id != a.id and b.kind is Kind.FUNDED and b.active and b.position is not None
                 and b.id not in busy and b.id not in self.manual_pairs
                 and b.position.side is not pos.side
                 and abs(b.position.notional / pos.notional - 1) <= 0.05
                 and abs(b.position.entry / pos.entry - 1) <= 0.002]
        return found[0] if len(found) == 1 else None

    def _manual_survivors(self, accts: dict[str, Account], now: datetime, price: float | None) -> None:
        """A hand-opened funded pair whose one leg failed or closed early: breakeven stop on the other,
        like a bot pair (same retries and alerts). A leg that closed at a real profit: nothing to do."""
        for aid, (partner, start, label) in list(self.manual_pairs.items()):
            a, b = accts.get(aid), accts.get(partner)
            a_open = a is not None and a.active and a.position is not None
            b_open = b is not None and b.active and b.position is not None
            if a_open:
                continue
            if not b_open:
                self.manual_pairs.pop(aid, None)
                self.manual_pairs.pop(partner, None)
                continue
            failed = a is None or not a.active
            gain = 0.0 if failed else a.balance - start
            if not failed and self._unsettled(a):
                continue
            if failed or gain < self.cfg.funded_win_min_frac * self.cfg.claim_min_usd:
                p = _ManualPair(label)
                key = (p.id, partner)
                if key not in self.be_stops:
                    if key not in self.be_stop_tries:
                        self.ledger.log(now, "manual_leg_closed", account=aid, partner=partner,
                                        outcome=FAILED if failed else FLAT, gain=round(gain, 2))
                    self._be_stop(p, partner, accts, now, price)
                    continue
            self.manual_pairs.pop(aid, None)
            self.manual_pairs.pop(partner, None)

    def _check_brackets(self, accts: dict[str, Account], now: datetime) -> None:
        for p in self.pairs:
            if p.kind is Kind.EVAL and getattr(self.venue, "eval_without_brackets", False):
                continue         # Vest closes evaluation accounts itself at pass/fail; no TP/SL sent
            for aid in p.ids:
                a = accts.get(aid)
                tp_only = p.kind is Kind.FUNDED and getattr(self.venue, "funded_tp_only", False)
                missing = bool(p.leg_open(aid) and a and a.position and (
                    a.position.tp is None or (a.position.sl is None and not tp_only)))
                if not missing:
                    self.bracket_missing.pop(aid, None)
                    continue
                # 2026-12-10 02:33: Account 201's take-profit fired; for one read Vest still listed the
                # closing position, without its TP. That is not a missing bracket: act only when it is
                # still missing on the next tick.
                self.bracket_missing[aid] = self.bracket_missing.get(aid, 0) + 1
                if self.bracket_missing[aid] >= 2:
                    self.bracket_missing.pop(aid, None)
                    if p.id not in self.bracket_closing:      # once per pair, even if the close is retried
                        self.bracket_closing.add(p.id)
                        self.notify(f"{aid} is missing its take-profit or stop; closing pair {p.id}")
                        self.breakers.record_leg_failure(now)
                        self.ledger.log(now, "leg_failure", pair=p.id, reason="missing bracket")
                    self._close_pair(p, accts, now, "missing bracket")
                    break

    # ---- 4. flat windows ---------------------------------------------------
    def _flatten_due(self, now: datetime) -> bool:
        if self._control("FLATTEN"):
            return True
        lead = timedelta(minutes=self.cfg.flatten_lead_minutes)
        return now >= self.cal.next_deadline(now) - lead

    CLOSE_RETRY = timedelta(minutes=2)

    def _closed_by_hand(self, accts: dict[str, Account], now: datetime) -> None:
        """Every position Adam was asked to close is gone: lift the halt that request set."""
        if not self.close_by_hand:
            return
        if any((a := accts.get(aid)) is not None and a.active and a.position is not None
               for aid in self.close_by_hand):
            return
        done = sorted(self.close_by_hand)
        self.close_by_hand.clear()
        self.close_tried.clear()
        if self.halted and self.halted.startswith("could not close"):
            self.halted = None
            self.ledger.log(now, "halt_cleared", reason="positions closed by hand", accounts=done)
            self.notify(f"Positions on {', '.join(done)} are closed. The halt is lifted; new pairs may open "
                        f"again when no other rule blocks them.")

    def _close_pair(self, p: Pair, accts: dict[str, Account], now: datetime, reason: str) -> bool:
        """Close every open leg. A leg counts as closed only once Vest shows its position gone; a leg
        the bot could not close stays open in the pair (and in the ledger), so the bot keeps tracking
        it as its own (2026-12-10 13:05: pair 122 was marked closed with both positions still open,
        then reported as hand-opened). Returns True when the pair is fully closed."""
        for aid in p.ids:
            if not p.leg_open(aid):
                continue
            a = accts.get(aid)
            if a and a.position is not None and not self._try_close(aid, now, reason):
                continue
            p.outcomes[aid] = INTERRUPTED
            self.ledger.log(now, "leg_closed", pair=p.id, account=aid, outcome=INTERRUPTED, reason=reason)
        done = all(not p.leg_open(aid) for aid in p.ids)
        if done:
            p.closed_at = now
        self.ledger.save_pair(p)
        return done

    def _try_close(self, aid: str, now: datetime, reason: str) -> bool:
        """Close a position; True only if the venue closed it (it checks Vest's position list). If it
        can't (e.g. the close confirmation isn't mapped), halt new entries and ask Adam to close it by
        hand, once; retried every two minutes meanwhile."""
        last = self.close_tried.get(aid)
        if last is not None and now - last < self.CLOSE_RETRY:
            return False
        self.close_tried[aid] = now
        try:
            self.venue.close_position(aid)
        except Exception as e:
            self.halted = self.halted or f"could not close {aid} ({reason}); close it by hand"
            self.ledger.log(now, "close_failed", account=aid, reason=reason, error=str(e))
            if aid not in self.close_by_hand:
                self.close_by_hand.add(aid)
                due = self.cal.next_deadline(now)
                by = (f" before {due.astimezone(ET):%H:%M} ET" if reason == "flat window ahead" and due else "")
                err = " ".join(str(e).split("Call log:")[0].split())[:200]
                self.notify(f"ACTION NEEDED: close the position on {aid} by hand on Vest{by} ({reason}). "
                            f"The bot could not close it: {err}. New pairs are halted until it is closed.")
            return False
        self.close_tried.pop(aid, None)
        return True

    def _flatten(self, accts: dict[str, Account], now: datetime) -> None:
        open_pairs = [p for p in self.pairs if p.is_open]
        if not open_pairs:
            return
        reason = "FLATTEN file" if self._control("FLATTEN") else "flat window ahead"
        if self.cfg.auto_close_enabled and hasattr(self.venue, "close_all") and not self.close_all_tried:
            # one Close All per flat window; whatever it leaves open goes the per-row way below
            self.close_all_tried = True
            try:
                left = self.venue.close_all(reason)
                for p in open_pairs:
                    for aid in p.ids:
                        a = accts.get(aid)
                        if p.leg_open(aid) and a is not None and a.position is not None and aid not in left:
                            a.position = None          # gone on Vest: _close_pair records it as flattened
                self.ledger.log(now, "close_all", reason=reason, still_open=sorted(left))
            except Exception as e:
                self.ledger.log(now, "close_all_failed", reason=reason, error=str(e))
        closed = [p.id for p in open_pairs if self._close_pair(p, accts, now, reason)]
        self.pairs = [p for p in self.pairs if p.is_open]
        if closed:
            self.notify(f"Closed {len(closed)} pair(s) ({', '.join(map(str, closed))}): {reason}")

    # ---- 5. claims ---------------------------------------------------------
    def _funded_goal(self, a: Account) -> float:
        c = self.cfg
        return funded_goal(a, c.claim_min_usd + c.claim_buffer_usd + c.funded_exit_allowance_usd)

    def _holds_payout(self, a: Account) -> bool:
        """Funded accounts kept out of new pairs: payout claimable (>= $300) or close to it (>= $200),
        so the profit isn't put back at risk."""
        return a.balance - a.size >= min(self.cfg.near_payout_floor_usd, self.cfg.claim_min_usd)

    def _claims(self, accts: dict[str, Account], now: datetime) -> None:
        busy = self.busy_ids()
        for a in accts.values():
            if (a.kind is Kind.FUNDED and a.active and a.position is None and a.id not in busy
                    and a.id not in self.cfg.exclude_accounts
                    and a.balance - a.size >= self.cfg.claim_min_usd and self.cfg.auto_claim):
                amount = self.venue.claim(a.id)
                self.ledger.log(now, "claim", account=a.id, amount=amount, payout=amount * self.cfg.split)
                self.notify(f"Claimed ${amount:,.2f} on {a.id} (you receive ${amount * self.cfg.split:,.2f})")
            elif (a.kind is Kind.FUNDED and a.active and a.position is None and a.id not in busy
                    and a.id not in self.cfg.exclude_accounts and not self.cfg.auto_claim):
                payout = round(a.balance - a.size, 2)
                if payout < self.cfg.near_payout_floor_usd and payout < self.cfg.claim_min_usd:
                    # nothing to claim and not close: the account pairs normally. Forget any earlier
                    # alert, so the next time it gets close or claimable Adam is told again.
                    if self.claim_notified.pop(a.id, None) is not None:
                        # 2026-12-08 18:27 and 19:17: the first Buy click on a funded account right after
                        # its claim sent no order (Vest still settling the payout); the retry 50 s later
                        # filled. Give Vest a few minutes before pairing it again.
                        # Adam, 2026-12-10: refresh the page after a claim instead of only waiting
                        # (the 23:19 failure on Account 226 came after the 5-minute wait).
                        self.reload_before.add(a.id)
                        if self.cfg.claim_settle_minutes > 0:
                            self.just_claimed[a.id] = now
                        self.ledger.log(now, "claim_seen", account=a.id, balance=a.balance,
                                        wait_minutes=self.cfg.claim_settle_minutes, reload_page=True)
                    self.near_payout_notified.discard(a.id)
                elif payout < self.cfg.claim_min_usd:
                    if a.id not in self.near_payout_notified:
                        self.near_payout_notified.add(a.id)
                        self.ledger.log(now, "near_payout", account=a.id, payout=payout)
                        short = self.cfg.claim_min_usd - payout
                        self.notify(f"ACTION NEEDED: {a.id} is close to payout: ${payout:,.2f} profit, "
                                    f"${short:,.2f} short of the ${self.cfg.claim_min_usd:,.0f} claim minimum. The "
                                    f"bot won't trade it, so that profit isn't put at risk. Top it up by hand and "
                                    f"claim, or tell me to let the bot trade it.")
                elif a.id not in self.claim_notified:
                    # once per account until it is claimed (also across restarts: see _replay)
                    self.claim_notified[a.id] = payout
                    self.ledger.log(now, "claim_needed", account=a.id, payout=payout)
                    self.notify(f"ACTION NEEDED: {a.id} has ${payout:,.2f} to claim. Claim it by hand on "
                                f"Vest (Portfolio > Claim Profit); the bot won't pair it until you do.")

    UNSELECTABLE_RETRY = timedelta(minutes=10)    # graduation retries, entry cooldown, Fail Price mismatch
    SELECT_RETRY = timedelta(minutes=2)           # an account missing from the switcher (new purchases)
    SELECT_ALERT_AFTER = timedelta(minutes=10)

    def _relay_notices(self) -> None:
        for msg in getattr(self.venue, "notices", [])[:]:
            self.venue.notices.remove(msg)
            self.ledger.log(self._now, "venue_notice", message=msg)
            self.notify(msg)

    def _graduate(self, accts: dict[str, Account], now: datetime) -> None:
        """Passed evaluations stay listed (Vest status 3) until "Go to Funded Account" is clicked,
        which creates the funded account. Do that for each one, retrying every 10 minutes."""
        if not hasattr(self.venue, "graduate"):
            return
        for a in accts.values():
            if not (a.kind is Kind.EVAL and a.passed and not a.active) or a.id in self.cfg.exclude_accounts:
                continue
            last = self.graduate_tried.get(a.id)
            if last is not None and now - last < self.UNSELECTABLE_RETRY:
                continue
            self.graduate_tried[a.id] = now
            try:
                done = self.venue.graduate(a.id)
                self.ledger.log(now, "graduate", account=a.id, done=done)
            except AccountUnavailable as e:
                self._mark_unselectable(e.account_id, now, str(e))
                continue
            except Exception as e:
                if type(e).__name__ == "DryRunStop":
                    raise
                done = False
                self.ledger.log(now, "graduate_failed", account=a.id, error=f"{type(e).__name__}: {e}")
            if not done and a.id not in self.graduate_alerted:
                self.graduate_alerted.add(a.id)
                self.notify(f"ACTION NEEDED: evaluation {a.id} passed but the bot could not open its "
                            f"'Go to Funded Account' prompt; please click it on Vest. Retrying every 10 minutes.")

    def _mark_unselectable(self, aid: str, now: datetime, why: str) -> None:
        """Leave an account the venue cannot select out of new pairs for 2 minutes, instead of failing
        every tick. Newly bought accounts take a while to reach Vest's switcher (2026-12-03 15:20), so
        Adam is told only if it still can't be selected after 10 minutes, once per account."""
        since = self.unselectable_since.setdefault(aid, now)
        self.unselectable[aid] = now
        self.ledger.log(now, "account_unselectable", account=aid, error=why)
        if now - since >= self.SELECT_ALERT_AFTER and aid not in self.unselectable_alerted:
            self.unselectable_alerted.add(aid)
            self.notify(f"{aid} still can't be selected on Vest after {int((now - since).total_seconds() // 60)} "
                        f"minutes ({why}); skipping it for new pairs and retrying every 2 minutes")

    def _fail_price_mismatch(self, acct: Account, side: Side, t, b, notional: float, now: datetime) -> None:
        """Vest's Fail Price for this account doesn't match the stop the bot computes from its balance
        and drawdown floor (2026-12-03 15:21, Account 92 of a new batch). Only that account is affected:
        skip it for 10 minutes (no halt), log the figures, and tell Adam once per account."""
        vest_loss = abs(t.fail_price / t.ref_price - 1) * notional
        bot_loss = abs(b.sl / t.ref_price - 1) * notional
        self.fail_mismatch[acct.id] = now
        self.ledger.log(now, "fail_price_mismatch", account=acct.id, side=side.value, ref=t.ref_price,
                        notional=notional, fail_price=t.fail_price, expected=b.sl, balance=acct.balance,
                        floor=acct.floor, size=acct.size, vest_loss_usd=round(vest_loss, 2),
                        bot_loss_usd=round(bot_loss, 2))
        if acct.id not in self.fail_mismatch_alerted:
            self.fail_mismatch_alerted.add(acct.id)
            self.notify(f"{acct.id}: Vest's Fail Price {t.fail_price:,.2f} differs from the bot's stop "
                        f"{b.sl:,.2f} (Vest allows about ${vest_loss:,.0f} of loss on ${notional:,.0f}; the bot "
                        f"expected ${bot_loss:,.0f} from balance ${acct.balance:,.2f} and floor "
                        f"${acct.floor:,.2f}). Skipping this account for new pairs, rechecking every 10 minutes; "
                        f"other accounts keep trading.")

    def _expire_unselectable(self, now: datetime) -> None:
        settle = timedelta(minutes=self.cfg.claim_settle_minutes)
        for aid, t in list(self.just_claimed.items()):
            if now - t >= settle:
                del self.just_claimed[aid]
        for d, wait in ((self.unselectable, self.SELECT_RETRY), (self.entry_cooldown, self.UNSELECTABLE_RETRY),
                        (self.fail_mismatch, self.UNSELECTABLE_RETRY)):
            for aid, t in list(d.items()):
                if now - t >= wait:
                    del d[aid]

    # ---- 6/7. opening pairs ------------------------------------------------
    def _entry_block(self, now: datetime, market_open: bool) -> str | None:
        if self._control("STOP"):
            return "STOP file present"
        if self.halted:
            return f"halted: {self.halted}"
        trips = self.breakers.trips(now)
        if trips:
            self.halted = "; ".join(trips)
            self.ledger.log(now, "halt", reason=self.halted)
            self.notify(f"HALTED, no new pairs: {self.halted}")
            return f"halted: {self.halted}"
        if not market_open:
            return "market closed"
        return self.cal.entry_block(now) or self._open_window_block(now)

    def _open_window_block(self, now: datetime) -> str | None:
        """No new pairs around the US cash open (weekdays, ET): fills there cost several bp a leg."""
        start, end = self.cfg.open_no_entry_start, self.cfg.open_no_entry_end
        if not start or not end:
            return None
        t = now.astimezone(ET)
        if t.weekday() >= 5 or not (time.fromisoformat(start) <= t.time() < time.fromisoformat(end)):
            return None
        reason = f"US cash open {start}-{end} ET: no new entries"
        if self.open_window_logged != t.date():
            self.open_window_logged = t.date()
            self.ledger.log(now, "entry_skipped", reason=reason, accounts=[])
        return reason

    def _gate_ok(self, now: datetime, expected_hours: float) -> bool:
        lead = timedelta(minutes=self.cfg.flatten_lead_minutes)
        hours_left = (self.cal.next_deadline(now) - lead - now).total_seconds() / 3600
        return hours_left >= max(self.cfg.min_lead_hours, self.cfg.gate_multiplier * expected_hours)

    def _geometry(self, kind: Kind, a: Account) -> tuple[float, float]:
        notional = leverage_for(a, self.cfg) * a.size
        goal = eval_goal(a, self.cfg.eval_tp_buffer_frac) if kind is Kind.EVAL else self._funded_goal(a)
        b = bracket(Side.LONG, 1.0, notional, a.balance, a.floor, goal, self.cost())
        return b.d_sl, b.d_tp

    def _skip(self, now: datetime, accounts, reason: str, **detail) -> None:
        """Log why free accounts were not paired: once per account and reason (until it is paired)."""
        new = [a.id for a in accounts if (a.id, reason) not in self.skip_logged]
        if not new:
            return
        self.skip_logged.update((aid, reason) for aid in new)
        self.ledger.log(now, "entry_skipped", reason=reason, accounts=new, **detail)

    def _time_check(self, now: datetime, kind: Kind, pr) -> dict | None:
        """The time-before-flat gate for a pair: None if it passes, else the figures that failed it.
        Uses the slower of the two accounts (plans can differ: a 20% Goal eval runs ~2x longer)."""
        hours = max(expected_pair_hours(*self._geometry(kind, a), self.vol.var_h) for a in pr)
        if self._gate_ok(now, hours):
            return None
        lead = timedelta(minutes=self.cfg.flatten_lead_minutes)
        deadline = self.cal.next_deadline(now)
        return {"expected_hours": round(hours, 2),
                "needed_hours": round(max(self.cfg.min_lead_hours, self.cfg.gate_multiplier * hours), 2),
                "hours_available": round((deadline - lead - now).total_seconds() / 3600, 2),
                "deadline": deadline.isoformat(), "vol_per_sqrt_hour": round(self.vol.var_h ** 0.5, 5)}

    def _open_funded(self, accts: dict[str, Account], now: datetime) -> None:
        cands = [a for a in accts.values() if a.kind is Kind.FUNDED and self._usable(a)
                 and not self._holds_payout(a)]
        while (pr := pick_pair(cands, self.cfg.max_balance_mismatch_frac)):
            failed = self._time_check(now, Kind.FUNDED, pr)
            if failed:
                self._skip(now, pr, "not enough time before the next flat deadline", **failed)
                return
            if not self._open_pair(Kind.FUNDED, pr, now):
                return
            cands = [a for a in cands if a not in pr]
        if len(cands) == 1:
            self._skip(now, cands, "no funded partner free")

    def _open_eval(self, accts: dict[str, Account], now: datetime, price: float) -> None:
        cands = [a for a in accts.values() if a.kind is Kind.EVAL and self._usable(a)]
        if not cands:
            return
        first_leg = [p for p in self.pairs if p.kind is Kind.EVAL and p.first_leg()]
        if len(first_leg) >= self.cfg.max_open_first_leg_pairs:
            self._skip(now, cands, "max open eval pairs", open_pairs=len(first_leg))
            return
        if not spacing_ok(price, first_leg, self.cfg.spacing_frac_of_stop):
            self._skip(now, cands, "spacing: price too close to an open pair's entry", price=price,
                       nearest_frac_of_stop=round(nearest_spacing(price, first_leg), 3),
                       needed=self.cfg.spacing_frac_of_stop)
            return
        pr = pick_pair(cands, self.cfg.max_balance_mismatch_frac)
        if not pr:
            self._skip(now, cands, "no eval partner free", free=len(cands))
            return
        failed = self._time_check(now, Kind.EVAL, pr)
        if failed:
            self._skip(now, pr, "not enough time before the next flat deadline", **failed)
            return
        self._open_pair(Kind.EVAL, pr, now, nearest=nearest_spacing(price, first_leg))

    def _open_pair(self, kind: Kind, pr: tuple[Account, Account], now: datetime,
                   nearest: float | None = None) -> bool:
        a_long, a_short = pr if self.next_id % 2 else (pr[1], pr[0])
        notional = max(leverage_for(a, self.cfg) for a in pr) * a_long.size   # same plan: same size
        cost = self.cost()
        legs, brackets = [], []
        claimed = [a.id for a in pr if a.id in self.reload_before]
        if claimed and hasattr(self.venue, "reload_page"):
            # a fresh trade page before the first order on an account whose payout was just claimed
            self.reload_before.difference_update(claimed)
            self.venue.reload_page()
            self.ledger.log(now, "page_reloaded", accounts=claimed, reason="claimed since the last order")
        for acct, side in ((a_long, Side.LONG), (a_short, Side.SHORT)):
            try:
                t = self.venue.prepare(acct.id, side, notional)
            except AccountUnavailable as e:
                self._mark_unselectable(e.account_id, now, str(e))
                return False
            self.unselectable_since.pop(acct.id, None)
            goal = eval_goal(acct, self.cfg.eval_tp_buffer_frac) if kind is Kind.EVAL else self._funded_goal(acct)
            b = bracket(side, t.ref_price, notional, acct.balance, acct.floor, goal, cost)
            if abs(b.sl / t.fail_price - 1) > self.cfg.fail_price_tolerance:
                # read it once more before deciding: the form can lag right after a switch
                self.ledger.log(now, "fail_price_recheck", account=acct.id, side=side.value,
                                fail_price=t.fail_price, expected=b.sl, ref=t.ref_price)
                try:
                    t = self.venue.prepare(acct.id, side, notional)
                except AccountUnavailable as e:
                    self._mark_unselectable(e.account_id, now, str(e))
                    return False
                b = bracket(side, t.ref_price, notional, acct.balance, acct.floor, goal, cost)
            if abs(b.sl / t.fail_price - 1) > self.cfg.fail_price_tolerance:
                self._fail_price_mismatch(acct, side, t, b, notional, now)
                return False
            legs.append((t, b.tp, t.fail_price))     # stop at Vest's own Fail Price
            brackets.append(b)
        try:
            fills = self.venue.submit_pair(legs)
        except WrongAccount as e:
            # Vest booked an order on an account the bot did not select. Close nothing (the stray
            # position and any leg that did fill are left for Adam), block new pairs with the STOP file.
            self.breakers.record_leg_failure(now)
            stop = os.path.join(self.cfg.control_dir, "STOP")
            try:
                with open(stop, "a", encoding="utf-8") as fh:
                    fh.write(f"{now.isoformat()} wrong account: {e}" + chr(10))
            except OSError as err:
                self.halted = f"wrong-account order and STOP file not written ({err})"
            self.ledger.log(now, "leg_failure", reason=str(e), closed=[], clicked=e.clicked,
                            wrong_account=e.actual, intended=e.intended,
                            filled=[f.account_id for f in e.filled])
            legs_txt = ", ".join(f"{f.account_id} {f.side.value} @ {f.price:,.2f}" for f in e.filled)
            self.notify(f"ACTION NEEDED: wrong account. The {e}. That position on {e.actual} is NOT hedged "
                        f"and the bot will not touch it."
                        + (f" Also open from this pair: {legs_txt} (left as is)." if e.filled else "")
                        + f" New pairs are stopped (STOP file created); delete {stop} to resume.")
            return False
        except LegFailure as e:
            for f in e.filled:
                self._try_close(f.account_id, now, "pair entry failed")
            sent = e.clicked is None or e.clicked > 0 or bool(e.filled)
            self.ledger.log(now, "leg_failure", reason=str(e), closed=[f.account_id for f in e.filled],
                            clicked=e.clicked)
            if sent:
                self.breakers.record_leg_failure(now)
                if not e.filled:
                    # 2026-12-10 23:19/23:20: the same just-claimed account failed twice a minute apart,
                    # tripping the halt. Rest both accounts 10 minutes before trying them again.
                    for aid in (a_long.id, a_short.id):
                        self.entry_cooldown[aid] = now
                self.notify(f"Pair entry failed ({e}); closed {len(e.filled)} filled leg(s)"
                            + ("; these two accounts rest 10 minutes" if not e.filled else ""))
            else:
                # nothing was sent (the page wasn't ready): not a failed entry for the breaker, but
                # rest these accounts for 10 minutes so a stuck form doesn't retry every tick
                reason = str(e).splitlines()[0]
                for aid in (a_long.id, a_short.id):
                    self.entry_cooldown[aid] = now
                if reason not in self.entry_alerted:
                    self.entry_alerted.add(reason)
                    self.notify(f"ACTION NEEDED: could not fill in the order form, no order was sent ({reason}). "
                                f"Retrying these accounts every 10 minutes.")
            return False
        leg_cost = self.breakers.record_pair(fills)
        for f in fills:
            self.ledger.log(now, "fill", account=f.account_id, side=f.side.value, price=f.price,
                            ref_price=f.ref_price, fee=f.fee, notional=f.notional, leg_cost=leg_cost)
        p = Pair(id=self.next_id, kind=kind, long_id=a_long.id, short_id=a_short.id,
                 entry=sum(f.price for f in fills) / len(fills), d_sl=brackets[0].d_sl, opened_at=now,
                 start_balance={a_long.id: a_long.balance, a_short.id: a_short.balance})
        self.next_id += 1
        self.pairs.append(p)
        self.ledger.save_pair(p)
        self.notify(f"Opened {kind.value} pair {p.id}: long {a_long.id} @ {fills[0].price:,.2f}, short "
                    f"{a_short.id} @ {fills[1].price:,.2f}, ${notional:,.0f} each")
        p_pass = ({a.id: pass_probability(b.d_sl, b.d_tp) for a, b in zip((a_long, a_short), brackets)}
                  if kind is Kind.EVAL else None)
        if p_pass:
            self.eval_expect.update(p_pass)
        self.ledger.log(now, "pair_open", pair=p.id, pair_kind=kind.value, long=a_long.id, short=a_short.id,
                        entry=p.entry, d_sl=p.d_sl, tp_long=legs[0][1], tp_short=legs[1][1],
                        sl_long=legs[0][2], sl_short=legs[1][2], nearest=nearest, p_pass=p_pass,
                        **self._pair_tags(p, now))
        for a in (a_long, a_short):
            self.skip_logged = {k for k in self.skip_logged if k[0] != a.id}
        return True
