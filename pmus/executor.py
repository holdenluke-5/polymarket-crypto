"""Turning a decision into a trade: simulated (dry run) or real (live).

Both return a ``Fill``. The live executor sends one immediate-or-cancel limit
order at the quoted price, so it can never pay more than the price the bot
decided on. It then reads the order back and checks the exchange's numbers:
a fill above the limit, a position on the wrong side, or an order it can't
confirm stops all trading (``SafetyStop``) until the owner looks.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from pmus import fees
from pmus.exchange import TERMINAL_STATES, Exchange, order_fill, position_cost, position_qty
from pmus.gateway import Market
from pmus.http import HttpError
from pmus.strategy import Decision


class SafetyStop(Exception):
    """Something about a real order didn't add up: stop trading and tell the owner."""


@dataclass
class Fill:
    filled: float
    avg_price: float | None  # per contract of the side bought (Up or Down terms)
    fee_usd: float
    order_id: str | None = None
    state: str = ""
    note: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def cost_usd(self) -> float:
        return round(self.filled * (self.avg_price or 0.0), 4)


class DryRunExecutor:
    mode = "dry_run"

    def __init__(self, fee_rate: float) -> None:
        self.fee_rate = fee_rate

    def buy(self, decision: Decision, market: Market, shares: float, idempotency_key: str) -> Fill:
        price = float(decision.price or 0.0)
        return Fill(shares, price, fees.taker_fee_usd(shares, price, self.fee_rate),
                    state="SIMULATED", note="dry run: assumed filled in full at the quoted price")


class LiveExecutor:
    mode = "live"

    def __init__(self, exchange: Exchange, *, sleep=time.sleep, poll_seconds: float = 0.5,
                 poll_limit: int = 12) -> None:
        self.ex = exchange
        self._sleep = sleep
        self.poll_seconds = poll_seconds
        self.poll_limit = poll_limit

    def buy(self, decision: Decision, market: Market, shares: float, idempotency_key: str) -> Fill:
        if decision.side == "Down":
            return self._buy_no(decision, market, shares)
        args = (market.slug, str(decision.book_side), float(decision.yes_price), shares, idempotency_key)
        try:
            created = self.ex.create_ioc(*args, tick=market.tick)
        except HttpError as exc:
            if exc.status is not None and 400 <= exc.status < 500 and exc.status != 429:
                # Refused outright on the first try: nothing was placed.
                return Fill(0.0, None, 0.0, state="REJECTED", note=f"exchange refused the order: {exc}")
            # Network trouble or a server error: the order may or may not exist.
            # Retry once with the SAME Idempotency-Key, so it can't become two
            # orders; if that fails in any way, look at the position instead.
            self._sleep(1.0)
            try:
                created = self.ex.create_ioc(*args, tick=market.tick)
            except HttpError as exc2:
                return self._confirm_by_position(decision, market, f"order not confirmed: {exc2}")
        # The create reply's execution events carry the exchange's own words
        # (e.g. why an IOC expired); keep them for the trade's note.
        texts = [str(e.get("text")).strip() for e in (created.get("executions") or [])
                 if isinstance(e, dict) and e.get("text")]
        order_id = str(created.get("id") or "")
        if not order_id:
            return self._confirm_by_position(decision, market, "no order id in the reply")
        order: dict[str, Any] = {}
        for _ in range(self.poll_limit):
            try:
                order = self.ex.order(order_id)
            except HttpError:
                order = {}
            if str(order.get("state")) in TERMINAL_STATES:
                break
            self._sleep(self.poll_seconds)
        if str(order.get("state")) not in TERMINAL_STATES:
            # An IOC order should finish at once; if it hasn't, check the position.
            return self._confirm_by_position(decision, market, f"order {order_id} still {order.get('state')!r}",
                                             order_id=order_id)
        filled, avg_yes, fee = order_fill(order)
        if filled <= 0:
            state = str(order.get("state") or "")
            why = f"exchange said: {'; '.join(texts)}" if texts else "nothing available at that price"
            return Fill(0.0, None, 0.0, order_id, state,
                        f"{why} ({state.replace('ORDER_STATE_', '').lower() or 'no state'})",
                        raw=order)
        if avg_yes is None:
            raise SafetyStop(f"order {order_id} filled {filled} but reported no average price")
        limit = float(decision.yes_price)
        # BID buys Yes at <= limit; ASK sells Yes at >= limit (i.e. buys No at <= 1 - limit).
        if decision.book_side == "BID" and avg_yes > limit + 1e-9:
            raise SafetyStop(f"bought Yes at {avg_yes} above the {limit} limit (order {order_id})")
        if decision.book_side == "ASK" and avg_yes < limit - 1e-9:
            raise SafetyStop(f"sold Yes at {avg_yes} below the {limit} limit (order {order_id})")
        side_price = avg_yes if decision.side == "Up" else round(1.0 - avg_yes, 6)
        self._check_position(decision, market, filled)
        return Fill(filled, side_price, fee, order_id, str(order.get("state")), raw=order)

    def _wait_final(self, order_id: str) -> dict[str, Any]:
        order: dict[str, Any] = {}
        for _ in range(self.poll_limit):
            try:
                order = self.ex.order(order_id)
            except HttpError:
                order = {}
            if str(order.get("state")) in TERMINAL_STATES:
                break
            self._sleep(self.poll_seconds)
        return order

    def _buy_no(self, decision: Decision, market: Market, shares: float) -> Fill:
        """Down: one "buy No" IOC order at the No price, then checks on the account."""
        no_price = float(decision.price)
        try:
            created = self.ex.create_buy_no_ioc(market.slug, no_price, shares, tick=market.tick)
        except HttpError as exc:
            if exc.status is not None and 400 <= exc.status < 500 and exc.status != 429:
                return Fill(0.0, None, 0.0, state="REJECTED", note=f"exchange refused the order: {exc}")
            # No idempotency key on this endpoint: never retry, look instead.
            return self._confirm_by_position(decision, market, f"order not confirmed: {exc}")
        texts = [str(e.get("text")).strip() for e in (created.get("executions") or [])
                 if isinstance(e, dict) and e.get("text")]
        order_id = str(created.get("id") or "")
        if not order_id:
            return self._confirm_by_position(decision, market, "no order id in the reply")
        order = self._wait_final(order_id)
        if str(order.get("state")) not in TERMINAL_STATES:
            return self._confirm_by_position(decision, market, f"order {order_id} still {order.get('state')!r}",
                                             order_id=order_id)
        filled, _avg, fee = order_fill(order)
        state = str(order.get("state") or "")
        if filled <= 0:
            why = f"exchange said: {'; '.join(texts)}" if texts else "nothing available at that price"
            return Fill(0.0, None, 0.0, order_id, state,
                        f"{why} ({state.replace('ORDER_STATE_', '').lower() or 'no state'})", raw=order)
        # Trust the account, not the order's price field (its side is undocumented).
        try:
            pos = self.ex.position(market.slug)
        except HttpError as exc:
            raise SafetyStop(f"couldn't read the position after a fill: {exc}") from exc
        qty = position_qty(pos)
        if qty >= 0:
            raise SafetyStop(f"after buying Down, the account's position in {market.slug} is "
                             f"{qty:+g}, not a No position")
        held = abs(qty)
        cost = position_cost(pos)
        if cost is None or held <= 0:
            raise SafetyStop(f"couldn't read what the No position cost (order {order_id})")
        per = cost / held
        fee_each = fee / held if held else 0.0
        if per > no_price + fee_each + 0.005:
            raise SafetyStop(f"paid {per:.4f} a No contract, above the {no_price:.2f} limit (order {order_id})")
        # The cost basis may or may not include the fee: report the price without it.
        price = per - fee_each if per > no_price + 0.005 else per
        return Fill(min(filled, held), round(price, 6), fee, order_id, state, raw=order)

    def _check_position(self, decision: Decision, market: Market, filled: float) -> None:
        try:
            net = self.ex.net_position(market.slug)
        except HttpError as exc:
            raise SafetyStop(f"couldn't read the position after a fill: {exc}") from exc
        want_positive = decision.side == "Up"
        if (want_positive and net <= 0) or (not want_positive and net >= 0):
            raise SafetyStop(f"after buying {decision.side}, the account's position in "
                             f"{market.slug} is {net:+g}, the wrong side")

    def _confirm_by_position(self, decision: Decision, market: Market, why: str,
                             order_id: str | None = None) -> Fill:
        self._sleep(2.0)
        try:
            net = self.ex.net_position(market.slug)
        except HttpError as exc:
            raise SafetyStop(f"{why}; and the position couldn't be read: {exc}") from exc
        if net == 0:
            return Fill(0.0, None, 0.0, order_id, "UNCONFIRMED", f"{why}; no position, so nothing filled")
        raise SafetyStop(f"{why}; the account now holds {net:+g} in {market.slug}. "
                         "Check the Polymarket US app before resuming.")
