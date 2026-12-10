"""Turning a decision into a trade: simulated (dry run) or real (live).

Both return a ``Fill``. The live executor sends one immediate-or-cancel limit
order at the quoted price, so it can never pay more than the price the bot
decided on. It then reads the order back and checks the exchange's numbers:
a fill above the limit, a position on the wrong side, or an order it can't
confirm stops all trading (``SafetyStop``) until the owner looks.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from pmus import fees
from pmus.exchange import TERMINAL_STATES, Exchange, fee_bps, order_fill, position_cost, position_qty
from pmus.gateway import Market
from pmus.http import HttpError
from pmus.strategy import Decision


log = logging.getLogger("pmus.orders")


def _log_order(label: str, body: Any) -> None:
    """Keep the exchange's full reply in the log file (for fees and audits)."""
    try:
        log.info("%s: %s", label, json.dumps(body, default=str)[:6000])
    except Exception:  # noqa: BLE001 - logging must never break trading
        pass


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
    route: str = ""  # which order endpoint placed it ("v1" or "v2")

    @property
    def cost_usd(self) -> float:
        return round(self.filled * (self.avg_price or 0.0), 4)


class DryRunExecutor:
    mode = "dry_run"

    def __init__(self, fee_rate: float) -> None:
        self.fee_rate = fee_rate

    def buy(self, decision: Decision, market: Market, shares: float, idempotency_key: str,
            **_: float) -> Fill:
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

    def buy(self, decision: Decision, market: Market, shares: float, idempotency_key: str, *,
            prior_qty: float = 0.0, prior_cost: float = 0.0) -> Fill:
        """``prior_qty``/``prior_cost``: what this market's position already
        held before this order (a resting order's fills, hybrid entry), so the
        checks look at this order's part of the position only."""
        fill = self._buy_v1(decision, market, shares, prior_qty=prior_qty, prior_cost=prior_cost)
        if fill.state == "REJECTED" and decision.side == "Up" and prior_qty <= 0:
            # v1 refused it outright, so nothing was placed: try the v2 order
            # (which works for Up but is charged the app fee rate).
            v2 = self._buy_v2(decision, market, shares, idempotency_key)
            v2.note = f"{v2.note + '; ' if v2.note else ''}v1 refused ({fill.note}), sent as v2"
            return v2
        return fill

    def _buy_v2(self, decision: Decision, market: Market, shares: float, idempotency_key: str) -> Fill:
        yes_limit = float(decision.yes_limit if decision.book_side == "BID" and decision.yes_limit is not None
                          else decision.yes_price)
        args = (market.slug, str(decision.book_side), yes_limit, shares, idempotency_key)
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
        limit = yes_limit
        # BID buys Yes at <= limit; ASK sells Yes at >= limit (i.e. buys No at <= 1 - limit).
        if decision.book_side == "BID" and avg_yes > limit + 1e-9:
            raise SafetyStop(f"bought Yes at {avg_yes} above the {limit} limit (order {order_id})")
        if decision.book_side == "ASK" and avg_yes < limit - 1e-9:
            raise SafetyStop(f"sold Yes at {avg_yes} below the {limit} limit (order {order_id})")
        side_price = avg_yes if decision.side == "Up" else round(1.0 - avg_yes, 6)
        _log_order(f"v2 order {order_id}", order)
        self._check_position(decision, market, filled)
        return Fill(filled, side_price, fee, order_id, str(order.get("state")), raw=order, route="v2")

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

    def _buy_v1(self, decision: Decision, market: Market, shares: float, *,
                prior_qty: float = 0.0, prior_cost: float = 0.0) -> Fill:
        """One v1 IOC order (Up: buy Yes; Down: buy No) at the side's own
        price, then checks on the account: the position must be on the right
        side and must not have cost more than the limit."""
        up = decision.side == "Up"
        # The most one contract of the side may cost (the quote, plus any slippage allowed).
        price = float(decision.limit if decision.limit is not None else decision.price)
        try:
            if up:
                created = self.ex.create_buy_yes_ioc(market.slug, price, shares, tick=market.tick)
            else:
                created = self.ex.create_buy_no_ioc(market.slug, price, shares, tick=market.tick)
        except HttpError as exc:
            if exc.status is not None and 400 <= exc.status < 500 and exc.status != 429:
                return Fill(0.0, None, 0.0, state="REJECTED", note=f"exchange refused the order: {exc}",
                            route="v1")
            # No idempotency key on this endpoint: never retry, look instead.
            return self._confirm_by_position(decision, market, f"order not confirmed: {exc}")
        _log_order("v1 create reply", created)
        texts = [str(e.get("text")).strip() for e in (created.get("executions") or [])
                 if isinstance(e, dict) and e.get("text")]
        order_id = str(created.get("id") or "")
        if not order_id:
            return self._confirm_by_position(decision, market, "no order id in the reply")
        order = self._wait_final(order_id)
        if str(order.get("state")) not in TERMINAL_STATES:
            return self._confirm_by_position(decision, market, f"order {order_id} still {order.get('state')!r}",
                                             order_id=order_id)
        _log_order(f"v1 order {order_id}", order)
        filled, avg, fee = order_fill(order)
        state = str(order.get("state") or "")
        if filled <= 0:
            why = f"exchange said: {'; '.join(texts)}" if texts else "nothing available at that price"
            return Fill(0.0, None, 0.0, order_id, state,
                        f"{why} ({state.replace('ORDER_STATE_', '').lower() or 'no state'})",
                        raw=order, route="v1")
        # Trust the account, not the order's price field.
        try:
            pos = self.ex.position(market.slug)
        except HttpError as exc:
            raise SafetyStop(f"couldn't read the position after a fill: {exc}") from exc
        _log_order(f"position {market.slug}", pos)
        qty = position_qty(pos)
        if (up and qty <= 0) or (not up and qty >= 0):
            raise SafetyStop(f"after buying {decision.side}, the account's position in {market.slug} is "
                             f"{qty:+g}, not a {'Yes' if up else 'No'} position")
        held = abs(qty) - prior_qty
        cost = position_cost(pos)
        if cost is not None:
            cost -= prior_cost
        if cost is None or held <= 0:
            raise SafetyStop(f"couldn't read what the {decision.side} position cost (order {order_id})")
        per = cost / held
        fee_each = fee / held if held else 0.0
        if per > price + fee_each + 0.005:
            raise SafetyStop(f"paid {per:.4f} a {decision.side} contract, above the {price:.2f} limit "
                             f"(order {order_id})")
        # The cost basis may or may not include the fee: report the price without it.
        paid = per - fee_each if per > price + 0.005 else per
        if up and avg is not None and 0 < avg <= price + 1e-9:
            paid = avg  # the order's own average Yes price, when it's believable
        return Fill(min(filled, held), round(paid, 6), fee, order_id, state, raw=order, route="v1")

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
