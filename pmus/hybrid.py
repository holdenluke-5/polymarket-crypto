"""Resting (maker) orders: post at the bid early, buy at the ask late.

Why: Polymarket US charges its taker fee only to the order that takes
liquidity. "Standard maker orders get a rebate, not a fee", and at the base
maker tier that rebate is zero (docs.polymarket.us/fees, checked 2026-12-09).
The account's taker fills have been charged the app rate (0.11): about 2.7¢ a
contract at 50¢, plus the 1¢ spread. A resting order that gets filled pays
neither. The catch is adverse selection: a resting bid fills mostly when the
market moves against it. The practice bot's pure maker shadow lost $22.85
(won 53% of fills at 55¢, 73% fill rate, as of 2026-12-08), so this is OFF
for real orders unless PMUS_ENTRY=hybrid, and its simulated results are
measured alongside on Polymarket US's own prices (``HybridShadow``).

The rule mirrors the practice bot's ``hybrid_learned_v1``:

- More than ``maker_take_seconds`` left (default 90 s): rest ONE buy at the
  side's best bid when chance - bid >= ``maker_edge_min`` (no fee), the bid is
  inside [price_min, price_max] and below the ask. In copy mode only the
  copied side.
- While it rests: cancel it if the edge at its price falls below the minimum
  (the chance is re-read every cycle with live Bitcoin prices); if the side's
  best bid rises above it and the edge there still clears, move up to it.
  A cancelled order may be posted again later while there's time.
- At ``maker_take_seconds`` left: cancel what's left. If nothing (or not all)
  filled and the edge AFTER the taker fee at the ask still clears edge_min,
  buy the rest at the ask (the normal taker rule, same side). Never anything
  in the last ``min_seconds_left``.
- One trade per window, held to settlement.

Simulated fills (dry run and the shadow): a resting buy at P fills only when
the side's ask is seen BELOW P, the practice bot's conservative maker rule.

Real resting orders (live, PMUS_ENTRY=hybrid) are GOOD_TILL_DATE, maker-only
(``participateDontInitiate``) and expire on their own a minute before the
window ends. Every fill is checked against the account's position (side, and
cost per contract at most the order's price plus any fee and half a cent).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from pmus import fees, strategy
from pmus.config import Settings
from pmus.exchange import TERMINAL_STATES, Exchange, order_fill, position_cost, position_qty
from pmus.executor import SafetyStop
from pmus.gateway import Market, Quote
from pmus.http import HttpError


# -- pure rules ---------------------------------------------------------------

def side_bid(side: str, q: Quote) -> float | None:
    """The best price someone will pay for one contract of ``side``."""
    if side == "Up":
        return q.yes_bid
    return None if q.yes_ask is None else round(1.0 - q.yes_ask, 6)


def side_ask(side: str, q: Quote) -> float | None:
    """The best price one contract of ``side`` can be bought at now."""
    return q.up_ask if side == "Up" else q.down_ask


@dataclass(frozen=True)
class Post:
    side: str
    price: float
    chance: float
    edge: float


def choose_post(chances: dict[str, float], q: Quote, tau: float, s: Settings) -> tuple[Post | None, str]:
    """Where to rest a buy now, if anywhere (and why not)."""
    if tau <= s.maker_take_seconds:
        return None, f"only {int(tau)}s left: resting orders stop at {int(s.maker_take_seconds)}s"
    if not q.open:
        return None, f"market not open ({q.state or 'unknown'})"
    best: Post | None = None
    why = "no side to rest a buy on"
    for side, chance in chances.items():
        bid, ask = side_bid(side, q), side_ask(side, q)
        if bid is None or ask is None or bid <= 0 or bid >= ask:
            why = f"no {side} bid to join"
            continue
        if not s.price_min <= bid <= s.price_max:
            why = f"{side} bid {bid * 100:.0f}¢ is outside {s.price_min * 100:.0f}–{s.price_max * 100:.0f}¢"
            continue
        edge = chance - bid
        if edge > s.edge_max:
            why = f"edge {edge * 100:.1f}¢ at the {side} bid is too big to trust"
            continue
        if edge < s.maker_edge_min:
            why = f"edge at the {side} bid {edge * 100:+.1f}¢ is under {s.maker_edge_min * 100:.0f}¢"
            continue
        if best is None or edge > best.edge:
            best = Post(side, bid, chance, edge)
    return best, ("ok" if best else why)


def keep_or_move(side: str, price: float, chance: float | None, q: Quote, tau: float,
                 s: Settings) -> tuple[str, float | None, str]:
    """What to do with a resting buy: ("keep"|"move"|"cancel", new price, why)."""
    if tau <= s.maker_take_seconds:
        return "cancel", None, f"{int(tau)}s left: resting orders stop at {int(s.maker_take_seconds)}s"
    if not q.open:
        return "cancel", None, f"market not open ({q.state or 'unknown'})"
    if chance is None:
        return "cancel", None, "no chance for this side any more"
    if chance - price < s.maker_edge_min:
        return "cancel", None, (f"edge at {price * 100:.0f}¢ fell to {(chance - price) * 100:+.1f}¢ "
                                f"(chance {chance * 100:.1f}%)")
    bid, ask = side_bid(side, q), side_ask(side, q)
    if (bid is not None and ask is not None and bid > price + 1e-9 and bid < ask
            and bid <= s.price_max and chance - bid >= s.maker_edge_min):
        return "move", bid, f"outbid: moving up to {bid * 100:.0f}¢"
    return "keep", None, f"resting at {price * 100:.0f}¢ (edge {(chance - price) * 100:+.1f}¢)"


def sim_fill(side: str, price: float, q: Quote) -> bool:
    """Simulated fill: the side's ask traded below the resting price."""
    ask = side_ask(side, q)
    return ask is not None and ask < price - 1e-9


def size_for(s: Settings, price: float, min_qty: float) -> float:
    """Contracts for one order: the configured size, cut to the dollar cap."""
    shares = float(s.shares)
    if price > 0 and shares * price > s.max_trade_usd:
        shares = float(int(s.max_trade_usd / price))
    return shares if shares >= max(min_qty, 1.0) else 0.0


def taker_decision(side: str, chance: float, q: Quote, tau: float, s: Settings, shares: float,
                   rate: float, tick: float) -> strategy.Decision:
    """The normal taker rule, for one side only."""
    up = chance if side == "Up" else 1.0 - chance
    return strategy.decide(up_chance=up, quote=q, tau=tau, settings=s, shares=shares, fee_rate=rate,
                           tick=tick, only_side=side)


# -- order venues ---------------------------------------------------------------

@dataclass
class OrderState:
    filled: float            # contracts filled on this order so far
    state: str               # exchange order state (or SIMULATED_*)
    terminal: bool
    fee: float = 0.0         # fee charged on this order so far
    note: str = ""


class Refused(Exception):
    """The exchange refused a resting order outright: nothing was placed."""


class Unconfirmed(Exception):
    """A resting order may or may not have reached the book; everything in
    that market was cancelled afterwards, so nothing is resting now."""


class SimVenue:
    """Resting orders simulated from quotes (dry run)."""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}
        self._n = 0

    def post(self, side: str, price: float, qty: float, market: Market, expires_at: float) -> str:
        self._n += 1
        oid = f"sim-{self._n}"
        self.orders[oid] = {"side": side, "price": price, "qty": qty, "filled": 0.0, "state": "SIMULATED_RESTING"}
        return oid

    def poll(self, oid: str, quote: Quote | None = None) -> OrderState:
        o = self.orders.get(oid)
        if o is None:
            return OrderState(0.0, "SIMULATED_UNKNOWN", True, note="the simulated order was lost (app restart)")
        if o["state"] == "SIMULATED_RESTING" and quote is not None and sim_fill(o["side"], o["price"], quote):
            o["filled"], o["state"] = o["qty"], "SIMULATED_FILLED"
        return OrderState(o["filled"], o["state"], o["state"] != "SIMULATED_RESTING")

    def cancel(self, oid: str, market_slug: str) -> OrderState:
        o = self.orders.get(oid)
        if o is None:
            return OrderState(0.0, "SIMULATED_UNKNOWN", True)
        if o["state"] == "SIMULATED_RESTING":
            o["state"] = "SIMULATED_CANCELED"
        return OrderState(o["filled"], o["state"], True)


class LiveVenue:
    """Real resting orders on Polymarket US (v1, GTD, maker-only)."""

    def __init__(self, exchange: Exchange, *, sleep=time.sleep, poll_seconds: float = 0.5,
                 poll_limit: int = 12) -> None:
        self.ex = exchange
        self._sleep = sleep
        self.poll_seconds = poll_seconds
        self.poll_limit = poll_limit

    def post(self, side: str, price: float, qty: float, market: Market, expires_at: float) -> str:
        try:
            if side == "Up":
                created = self.ex.post_buy_yes(market.slug, price, qty, expires_at, tick=market.tick)
            else:
                created = self.ex.post_buy_no(market.slug, price, qty, expires_at, tick=market.tick)
        except HttpError as exc:
            if exc.status is not None and 400 <= exc.status < 500 and exc.status != 429:
                raise Refused(f"exchange refused the resting order: {exc}") from exc
            # It may or may not be on the book: take everything in this market
            # off the book; the caller then looks at the position.
            try:
                self.ex.cancel_all([market.slug])
            except HttpError as exc2:
                raise SafetyStop(f"a resting order wasn't confirmed ({exc}) and cancelling everything in "
                                 f"{market.slug} failed too ({exc2})") from exc2
            raise Unconfirmed(f"resting order not confirmed ({exc}); cancelled everything in that market") from exc
        texts = [str(e.get("text") or e.get("orderRejectReason") or "").strip()
                 for e in (created.get("executions") or []) if isinstance(e, dict)
                 and "REJECT" in str(e.get("type") or e.get("orderRejectReason") or "").upper()]
        oid = str(created.get("id") or "")
        if texts and not oid:
            raise Refused(f"exchange rejected the resting order: {'; '.join(t for t in texts if t)}")
        if not oid:
            self._cancel_market(market.slug)
            raise SafetyStop("a resting order came back without an id; cancelled everything in that market")
        # A maker-only order that would have matched at once is rejected; make
        # sure this one is actually on the book before treating it as resting.
        try:
            state = self.poll(oid)
        except HttpError:
            return oid  # unknown for now: the next cycle polls it again
        if state.terminal and state.filled <= 0:
            why = "; ".join(t for t in texts if t) or state.state.replace("ORDER_STATE_", "").lower()
            raise Refused(f"exchange didn't keep the resting order ({why})")
        return oid

    def _cancel_market(self, slug: str) -> None:
        try:
            self.ex.cancel_all([slug])
        except HttpError:
            pass

    def poll(self, oid: str, quote: Quote | None = None) -> OrderState:
        order = self.ex.order(oid)
        filled, _, fee = order_fill(order)
        state = str(order.get("state") or "")
        return OrderState(filled, state, state in TERMINAL_STATES, fee)

    def cancel(self, oid: str, market_slug: str) -> OrderState:
        try:
            self.ex.cancel_order(oid, market_slug)
        except HttpError:
            pass  # e.g. it filled or expired first: the order's state says
        for _ in range(self.poll_limit):
            try:
                st = self.poll(oid)
            except HttpError:
                st = None
            if st is not None and st.terminal:
                return st
            self._sleep(self.poll_seconds)
        # Still not final: take everything in this market off the book.
        self._cancel_market(market_slug)
        try:
            st = self.poll(oid)
        except HttpError as exc:
            raise SafetyStop(f"couldn't confirm resting order {oid} was cancelled: {exc}") from exc
        if not st.terminal:
            raise SafetyStop(f"resting order {oid} is still {st.state!r} after cancelling")
        return st

    def position(self, side: str, market_slug: str) -> tuple[float, float]:
        """(contracts held on ``side``, their cost) in one market; checks the side."""
        try:
            pos = self.ex.position(market_slug)
        except HttpError as exc:
            raise SafetyStop(f"couldn't read the position after a fill: {exc}") from exc
        qty = position_qty(pos)
        if qty == 0:
            return 0.0, 0.0
        if (side == "Up" and qty < 0) or (side == "Down" and qty > 0):
            raise SafetyStop(f"after buying {side}, the account's position in {market_slug} is {qty:+g}, "
                             f"not a {'Yes' if side == 'Up' else 'No'} position")
        cost = position_cost(pos)
        if cost is None:
            raise SafetyStop(f"couldn't read what the {side} position in {market_slug} cost")
        return abs(qty), cost


# -- the simulated comparison ---------------------------------------------------

class HybridShadow:
    """The hybrid rule simulated on Polymarket US quotes, whatever the bot
    really does. No orders; one row per window in ``shadow_orders``."""

    def __init__(self, settings: Settings, ledger, clock_fn=time.time) -> None:
        self.s = settings
        self.ledger = ledger
        self._now = clock_fn

    def step(self, *, wslug: str, start: int, tau: float, quote: Quote, chances: dict[str, float],
             fee_rate: float, tick: float, min_qty: float) -> str:
        s = self.s
        row = self.ledger.shadow_for_window(wslug)
        now = self._now()
        if row is None:
            if tau <= s.maker_take_seconds:
                return "no resting order this window"
            post, why = choose_post(chances, quote, tau, s)
            if post is None:
                return why
            qty = size_for(s, post.price, min_qty)
            if qty <= 0:
                return "too small to post"
            self.ledger.shadow_insert(window_slug=wslug, window_start=start, side=post.side, qty=qty,
                                      price=post.price, chance=post.chance, posted_ts=now)
            return f"posted {post.side} at {post.price * 100:.0f}¢"
        if row["state"] != "resting":
            return row["state"]
        side, price, qty = row["side"], float(row["price"]), float(row["qty"])
        chance = chances.get(side)
        if sim_fill(side, price, quote):
            self.ledger.shadow_update(row["id"], state="filled", how="maker", fill_price=price, fee_usd=0.0,
                                      fill_ts=now, chance_at_fill=chance)
            return f"filled {side} at {price * 100:.0f}¢ (maker)"
        action, new_price, why = keep_or_move(side, price, chance, quote, tau, s)
        if action == "keep":
            return why
        if action == "move":
            self.ledger.shadow_update(row["id"], price=new_price, moves=int(row["moves"] or 0) + 1)
            return why
        if tau > s.maker_take_seconds:
            # Edge gone early: cancel; it may be posted again (a fresh row
            # replaces this one while there's time).
            self.ledger.shadow_delete(row["id"])
            return f"cancelled: {why}"
        # Time to take or let go.
        d = taker_decision(side, chance, quote, tau, s, qty, fee_rate, tick) if chance is not None else None
        if d is not None and d.action == "buy" and d.price is not None:
            fee = fees.taker_fee_usd(qty, d.price, fee_rate)
            self.ledger.shadow_update(row["id"], state="taker", how="taker", fill_price=d.price, fee_usd=fee,
                                      fill_ts=now, chance_at_fill=chance)
            return f"bought {side} at the ask {d.price * 100:.0f}¢ instead"
        self.ledger.shadow_update(row["id"], state="unfilled",
                                  note=(d.reason if d is not None else why)[:200])
        return "not filled; no edge at the ask either"
