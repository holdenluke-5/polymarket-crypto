"""Limit-order (maker) shadow candidate: buy at the bid instead of the ask.

The 2026-11-23 review found fees were two-thirds of the paper bot's loss
($78 of $116): it always BUYS AT THE ASK (a taker), so it pays
``0.07 * p * (1 - p)`` a share on every trade. A resting limit order that
someone else sells into (a maker fill) pays no taker fee, and it buys one
spread cheaper. The catch: it fills only when the market comes to it, which
is often exactly when the price is moving against it.

This module simulates that, paper only, as ``maker_learned_v1`` — no order is
ever sent anywhere. Each tick, for the current window:

1. **Post** (once per window): with more than ``POST_MIN_SECONDS`` left, take
   the learned Up chance; for each side with a bid, the edge at the bid is
   ``chance - bid`` (no fee). If the better side clears ``EDGE_MIN`` at a
   price of 50–95¢, "post" a 5-share buy at that side's best bid.
2. **Fill**: the order counts as filled only when that side's best ASK later
   drops BELOW our price — sellers traded through our level, so they would
   have sold to us first. Touching our price is NOT a fill (we would be at
   the back of the queue). Queue position is otherwise ignored.
3. **Cancel / expire**: cancel if the chance at our price falls below
   ``KEEP_EDGE`` (the model stopped liking it); expire with
   ``CANCEL_SECONDS`` or less left, or when the window is gone.

A fill is written to ``model_shadow_positions`` like every other candidate
and settles there with NO taker fee (``fees.MAKER_MODEL_IDS``); maker rebates
are left out. Every order, filled or not, stays in ``maker_shadow_orders`` so
the fill rate is visible. Fixed spec, forward-judged; never tuned afterwards.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

import db as _db
from polymarket_bot import learning
from polymarket_bot.shadow import ledger
from polymarket_bot.shadow.fees import MAKER_MODEL_IDS

if TYPE_CHECKING:
    from polymarket_bot.paper import PaperSnapshot

log = structlog.get_logger()

MODEL_ID = "maker_learned_v1"
assert MODEL_ID in MAKER_MODEL_IDS
SHARES = 5.0
EDGE_MIN = 0.02
KEEP_EDGE = 0.0
POST_MIN_SECONDS = 120
CANCEL_SECONDS = 60
MIN_PRICE, MAX_PRICE = 0.50, 0.95
_EPS = 1e-9


@dataclass(frozen=True)
class Order:
    side: str
    price: float
    chance: float | None = None


@dataclass(frozen=True)
class Quotes:
    remaining_seconds: int
    up_bid: float | None
    up_ask: float | None
    down_bid: float | None
    down_ask: float | None


def _side_quotes(q: Quotes, side: str) -> tuple[float | None, float | None]:
    return (q.up_bid, q.up_ask) if side == "Up" else (q.down_bid, q.down_ask)


def decide(q: Quotes, order: Order | None, up_chance: float | None) -> tuple[Any, ...] | None:
    """One tick's action (pure). ``order`` is the window's POSTED order or None.

    Returns ``("fill",)``, ``("cancel", reason)``, ``("expire", reason)``,
    ``("post", side, price, chance)`` or None. ``up_chance`` None (feed
    degraded / no fit) still lets a posted order fill or expire, but never
    posts or cancels on a model view.
    """
    if order is not None:
        _bid, ask = _side_quotes(q, order.side)
        if ask is not None and ask < order.price - _EPS:
            return ("fill",)
        if q.remaining_seconds <= CANCEL_SECONDS:
            return ("expire", "too close to the window end")
        if up_chance is not None:
            chance = up_chance if order.side == "Up" else 1.0 - up_chance
            if chance - order.price < KEEP_EDGE:
                return ("cancel", "the model no longer likes the price")
        return None
    if up_chance is None or q.remaining_seconds <= POST_MIN_SECONDS:
        return None
    best: tuple[float, str, float, float] | None = None
    for side, chance in (("Up", up_chance), ("Down", 1.0 - up_chance)):
        bid, ask = _side_quotes(q, side)
        if bid is None or not (MIN_PRICE <= bid <= MAX_PRICE):
            continue
        if ask is not None and ask <= bid:
            continue  # crossed / locked book: not a real bid to join
        edge = chance - bid
        if edge >= EDGE_MIN and (best is None or edge > best[0]):
            best = (edge, side, bid, chance)
    if best is None:
        return None
    _edge, side, price, chance = best
    return ("post", side, price, chance)


def quotes_from(snapshot: PaperSnapshot) -> Quotes:
    return Quotes(
        remaining_seconds=int(snapshot.remaining_seconds),
        up_bid=snapshot.up_best_bid,
        up_ask=snapshot.up_best_ask,
        down_bid=snapshot.down_best_bid,
        down_ask=snapshot.down_best_ask,
    )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


async def step(snapshot: PaperSnapshot) -> str | None:
    """Advance the simulated order for this tick's window; returns the action."""
    slug = snapshot.window_slug
    if not slug:
        return None
    async with _db.connect() as conn:
        # Orders left 'posted' on windows that are gone (the PC slept, the app
        # restarted) can no longer fill.
        await conn.execute(
            "UPDATE maker_shadow_orders SET state = 'expired', closed_at = ?, "
            "close_reason = 'window ended' "
            "WHERE state = 'posted' AND model_id = ? AND window_slug != ?",
            (_now(), MODEL_ID, slug),
        )
        async with conn.execute(
            "SELECT id, side, price, chance, state FROM maker_shadow_orders "
            "WHERE window_slug = ? AND model_id = ?",
            (slug, MODEL_ID),
        ) as cur:
            row = await cur.fetchone()
        await conn.commit()
    if row is not None and row["state"] != "posted":
        return None  # one order per window, already finished
    order = None if row is None else Order(str(row["side"]), float(row["price"]), row["chance"])
    up_chance = None
    if not snapshot.feed_degraded:
        up_chance = learning.adjust(
            snapshot.fair_up_prob,
            snapshot.up_best_ask,
            snapshot.down_best_ask,
            require_active=False,
        )
    action = decide(quotes_from(snapshot), order, up_chance)
    if action is None:
        return None
    kind = action[0]
    if kind == "fill" and order is not None:
        # Position first, then the order's state: if the second write fails,
        # the next tick sees the order still posted, fills it again, and the
        # unique (window, model) index keeps the position single.
        chance = float(order.chance) if order.chance is not None else order.price
        edge = chance - order.price
        await ledger.record_shadow_signal(
            created_at=snapshot.created_at,
            window_slug=slug,
            model_id=MODEL_ID,
            side=order.side,
            entry_price=order.price,
            fair_prob=chance,
            edge=edge,
            confidence=min(0.99, max(0.0, 0.50 + max(edge, 0.0) * 2.8)),
            reason="maker: bought at the bid; filled when the ask traded below it",
            notional_usd=SHARES * order.price,
            shares=SHARES,
            quote_source=snapshot.quote_source,
            feed_source=snapshot.feed_source,
            spot_at_decision=snapshot.spot_price,
            reference_at_decision=snapshot.reference_price,
            sigma_per_second=snapshot.sigma_per_second,
            drift_per_second=snapshot.drift_per_second,
        )
    async with _db.connect() as conn:
        if kind == "post":
            _k, side, price, chance = action
            await conn.execute(
                "INSERT OR IGNORE INTO maker_shadow_orders(window_slug, model_id, side, "
                "price, chance, posted_at, posted_remaining_s, state) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'posted')",
                (slug, MODEL_ID, side, price, chance, _now(), int(snapshot.remaining_seconds)),
            )
        else:
            state = {"fill": "filled", "cancel": "cancelled", "expire": "expired"}[kind]
            reason = action[1] if len(action) > 1 else "the ask traded through the bid"
            await conn.execute(
                "UPDATE maker_shadow_orders SET state = ?, closed_at = ?, close_reason = ? "
                "WHERE id = ? AND state = 'posted'",
                (state, _now(), reason, row["id"]),
            )
        await conn.commit()
    return kind


async def order_counts() -> dict[str, int]:
    """How many simulated orders ended in each state (for the screen)."""
    async with _db.connect() as conn:
        async with conn.execute(
            "SELECT state, COUNT(*) AS n FROM maker_shadow_orders "
            "WHERE model_id = ? GROUP BY state",
            (MODEL_ID,),
        ) as cur:
            return {str(r["state"]): int(r["n"]) for r in await cur.fetchall()}
