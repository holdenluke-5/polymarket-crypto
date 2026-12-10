"""Hard limits checked before every trade, in every mode.

- One trade per window (enforced by the runner and again by the ledger).
- Size: the configured contracts, cut down so one trade never costs more than
  ``max_trade_usd`` (before the fee). Below the market's minimum: no trade.
- Daily loss limit (UTC day): today's settled profit, minus everything still
  at stake in open trades, minus this trade's full cost and fee, must stay
  above -``daily_loss_limit_usd``. Hitting the limit halts trading until the
  next UTC midnight (5 PM Mountain).
- Trades per day and consecutive losses: same daily halt.
- Live only: buying power after the trade must stay above the cash reserve.
- A manual halt (Stop button, or a problem the bot couldn't confirm) stays
  until the owner restarts or runs ``resume``.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

from pmus import clock, fees
from pmus.config import Settings
from pmus.ledger import Ledger


@dataclass(frozen=True)
class Check:
    ok: bool
    reason: str
    shares: float = 0.0


class Risk:
    def __init__(self, settings: Settings, ledger: Ledger, clock_fn=time.time) -> None:
        self.s = settings
        self.ledger = ledger
        self._now = clock_fn

    def halt(self, reason: str, *, until: float | None = None) -> None:
        """Stop new trades; until=None means until the owner resumes."""
        self.ledger.set("halt", {"reason": reason, "until": until, "at": self._now()})
        self.ledger.event("halt", reason, level="warning", data={"until": until})

    def resume(self) -> None:
        self.ledger.set("halt", None)
        self.ledger.event("resume", "Trading resumed by the owner.")

    def halted(self) -> str | None:
        h = self.ledger.get("halt")
        if not h:
            return None
        until = h.get("until")
        if until is not None and self._now() >= until:
            self.ledger.set("halt", None)
            self.ledger.event("resume", "Daily halt ended (new UTC day).")
            return None
        if until is None:
            return f"{h.get('reason')} (stays stopped until you resume)"
        return f"{h.get('reason')} (until {clock.iso(until)})"

    def size(self, price: float, min_qty: float) -> float:
        shares = float(self.s.shares)
        if price > 0 and shares * price > self.s.max_trade_usd:
            shares = math.floor(self.s.max_trade_usd / price)
        if shares < max(min_qty, 1.0):
            return 0.0
        return shares

    def entry(self, mode: str, price: float, min_qty: float,
              buying_power: float | None = None) -> Check:
        reason = self.halted()
        if reason:
            return Check(False, f"halted: {reason}")
        shares = self.size(price, min_qty)
        if shares <= 0:
            return Check(False, f"${self.s.max_trade_usd:.2f} buys less than the minimum order at {price * 100:.0f}¢")
        now = self._now()
        day = clock.utc_day(now)
        stats = self.ledger.day_stats(day, mode)
        if stats["opened"] >= self.s.max_trades_per_day:
            self.halt(f"{stats['opened']} trades today, the daily maximum", until=clock.next_utc_midnight(now))
            return Check(False, "daily trade count reached")
        losses = self.ledger.consecutive_losses(mode)
        if losses >= self.s.max_consecutive_losses:
            self.halt(f"{losses} losses in a row", until=clock.next_utc_midnight(now))
            return Check(False, f"{losses} losses in a row")
        cost = shares * price
        # Everything still at stake counts as lost for this check: the
        # previous window's trade may not have settled yet.
        at_stake = sum(float(t["cost_usd"] or 0.0) + float(t["fee_usd"] or 0.0)
                       for t in self.ledger.open_trades() if t["mode"] == mode)
        # A buy still resting on the book could fill in full.
        at_stake += sum(max(0.0, float(t["qty_requested"] or 0.0) - float(t["qty_filled"] or 0.0))
                        * float(t["limit_price"] or 0.0)
                        for t in self.ledger.open_trades() if t["mode"] == mode and t["status"] == "resting")
        worst = stats["pnl_usd"] - at_stake - cost - fees.taker_fee_usd(shares, price, self.s.fee_rate)
        if stats["pnl_usd"] <= -self.s.daily_loss_limit_usd:
            self.halt(f"down ${-stats['pnl_usd']:.2f} today, at the ${self.s.daily_loss_limit_usd:.2f} daily loss limit",
                      until=clock.next_utc_midnight(now))
            return Check(False, "daily loss limit reached")
        if worst < -self.s.daily_loss_limit_usd:
            return Check(False, f"this trade could take today's loss past ${self.s.daily_loss_limit_usd:.2f}")
        if buying_power is not None:
            need = cost + fees.taker_fee_usd(shares, price, self.s.fee_rate)
            if buying_power - need < self.s.min_cash_reserve_usd:
                return Check(False, f"buying power ${buying_power:.2f} is too low "
                                    f"(keeps ${self.s.min_cash_reserve_usd:.2f} in reserve)")
        return Check(True, "ok", shares)

    def after_settle(self, mode: str) -> None:
        now = self._now()
        stats = self.ledger.day_stats(clock.utc_day(now), mode)
        if stats["pnl_usd"] <= -self.s.daily_loss_limit_usd and not self.ledger.get("halt"):
            self.halt(f"down ${-stats['pnl_usd']:.2f} today, at the ${self.s.daily_loss_limit_usd:.2f} daily loss limit",
                      until=clock.next_utc_midnight(now))
        losses = self.ledger.consecutive_losses(mode)
        if losses >= self.s.max_consecutive_losses and not self.ledger.get("halt"):
            self.halt(f"{losses} losses in a row", until=clock.next_utc_midnight(now))
