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

**Hybrid, ``hybrid_learned_v1`` (added 2026-12-04).** Same posting rule, but
an order still unfilled with ``TAKER_SWITCH_SECONDS`` (90) or less left may
switch to buying at the ASK, paying the taker fee, when the edge there after
that fee is still at least ``TAKER_EDGE_MIN`` (2¢). It keeps resting while
the edge at the ask is smaller, and expires at ``CANCEL_SECONDS`` like K1.
The question it answers: does falling back to the ask on the strongest
trades beat waiting only at the bid (K1) and always paying the ask (the bot)?
Its maker fills settle with no fee, its taker fills with the fee
(``fees.pays_taker_fee``); order state ``taker`` marks a switch.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

import db as _db
from polymarket_bot import learning
from polymarket_bot.shadow import ledger
from polymarket_bot.shadow.fees import (
    HYBRID_MODEL_IDS,
    MAKER_MODEL_IDS,
    MAKER_REASON_PREFIX,
    taker_fee_per_share,
)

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

HYBRID_MODEL_ID = "hybrid_learned_v1"
assert HYBRID_MODEL_ID in HYBRID_MODEL_IDS
TAKER_SWITCH_SECONDS = 90
TAKER_EDGE_MIN = 0.02


@dataclass(frozen=True)
class Spec:
    """One limit-order candidate. ``taker_switch_seconds`` None = never takes."""

    model_id: str
    taker_switch_seconds: int | None = None
    taker_edge_min: float = TAKER_EDGE_MIN


MAKER_ONLY = Spec(MODEL_ID)
HYBRID = Spec(HYBRID_MODEL_ID, taker_switch_seconds=TAKER_SWITCH_SECONDS)
SPECS: tuple[Spec, ...] = (MAKER_ONLY, HYBRID)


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


def taker_switch(
    q: Quotes, order: Order, up_chance: float | None, spec: Spec
) -> tuple[Any, ...] | None:
    """The hybrid's switch to the ask, or None (pure)."""
    if spec.taker_switch_seconds is None or up_chance is None:
        return None
    if q.remaining_seconds > spec.taker_switch_seconds:
        return None
    _bid, ask = _side_quotes(q, order.side)
    if ask is None or not (MIN_PRICE <= ask <= MAX_PRICE):
        return None
    chance = up_chance if order.side == "Up" else 1.0 - up_chance
    if chance - ask - taker_fee_per_share(ask) < spec.taker_edge_min - _EPS:
        return None
    return ("take", ask, chance)


def decide(
    q: Quotes, order: Order | None, up_chance: float | None, spec: Spec = MAKER_ONLY
) -> tuple[Any, ...] | None:
    """One tick's action (pure). ``order`` is the window's POSTED order or None.

    Returns ``("fill",)``, ``("take", ask, chance)`` (hybrid only),
    ``("cancel", reason)``, ``("expire", reason)``, ``("post", side, price,
    chance)`` or None. ``up_chance`` None (feed degraded / no fit) still lets
    a posted order fill or expire, but never posts, takes or cancels on a
    model view.
    """
    if order is not None:
        _bid, ask = _side_quotes(q, order.side)
        if ask is not None and ask < order.price - _EPS:
            return ("fill",)
        if q.remaining_seconds <= CANCEL_SECONDS:
            return ("expire", "too close to the window end")
        take = taker_switch(q, order, up_chance, spec)
        if take is not None:
            return take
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


async def step(snapshot: PaperSnapshot, spec: Spec = MAKER_ONLY) -> str | None:
    """Advance ``spec``'s simulated order for this tick's window; returns the action."""
    model_id = spec.model_id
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
            (_now(), model_id, slug),
        )
        async with conn.execute(
            "SELECT id, side, price, chance, state FROM maker_shadow_orders "
            "WHERE window_slug = ? AND model_id = ?",
            (slug, model_id),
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
    action = decide(quotes_from(snapshot), order, up_chance, spec)
    if action is None:
        return None
    kind = action[0]
    if kind == "take" and order is not None:
        _k, ask, chance = action
        edge = float(chance) - float(ask)
        await ledger.record_shadow_signal(
            created_at=snapshot.created_at,
            window_slug=slug,
            model_id=model_id,
            side=order.side,
            entry_price=float(ask),
            fair_prob=float(chance),
            edge=edge,
            confidence=min(0.99, max(0.0, 0.50 + max(edge, 0.0) * 2.8)),
            reason="taker: limit order unfilled late in the window; bought at the ask "
                   "(edge after the fee still 2c+)",
            notional_usd=SHARES * float(ask),
            shares=SHARES,
            quote_source=snapshot.quote_source,
            feed_source=snapshot.feed_source,
            spot_at_decision=snapshot.spot_price,
            reference_at_decision=snapshot.reference_price,
            sigma_per_second=snapshot.sigma_per_second,
            drift_per_second=snapshot.drift_per_second,
        )
    if kind == "fill" and order is not None:
        # Position first, then the order's state: if the second write fails,
        # the next tick sees the order still posted, fills it again, and the
        # unique (window, model) index keeps the position single.
        chance = float(order.chance) if order.chance is not None else order.price
        edge = chance - order.price
        await ledger.record_shadow_signal(
            created_at=snapshot.created_at,
            window_slug=slug,
            model_id=model_id,
            side=order.side,
            entry_price=order.price,
            fair_prob=chance,
            edge=edge,
            confidence=min(0.99, max(0.0, 0.50 + max(edge, 0.0) * 2.8)),
            reason=f"{MAKER_REASON_PREFIX} bought at the bid; filled when the ask traded below it",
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
                (slug, model_id, side, price, chance, _now(), int(snapshot.remaining_seconds)),
            )
        else:
            state = {
                "fill": "filled", "take": "taker", "cancel": "cancelled", "expire": "expired",
            }[kind]
            if kind == "fill":
                reason = "the ask traded through the bid"
            elif kind == "take":
                reason = "unfilled late; bought at the ask instead"
            else:
                reason = action[1]
            await conn.execute(
                "UPDATE maker_shadow_orders SET state = ?, closed_at = ?, close_reason = ? "
                "WHERE id = ? AND state = 'posted'",
                (state, _now(), reason, row["id"]),
            )
        await conn.commit()
    return kind


async def step_all(snapshot: PaperSnapshot) -> dict[str, str | None]:
    """Advance every limit-order candidate; one failing never stops the other."""
    out: dict[str, str | None] = {}
    for spec in SPECS:
        try:
            out[spec.model_id] = await step(snapshot, spec)
        except Exception as exc:  # noqa: BLE001 — a candidate must never break the loop
            log.warning("shadow.maker_error", model_id=spec.model_id, error=str(exc))
            out[spec.model_id] = None
    return out


async def order_counts(model_id: str = MODEL_ID) -> dict[str, int]:
    """How many simulated orders ended in each state (for the screen)."""
    async with _db.connect() as conn:
        async with conn.execute(
            "SELECT state, COUNT(*) AS n FROM maker_shadow_orders "
            "WHERE model_id = ? GROUP BY state",
            (model_id,),
        ) as cur:
            return {str(r["state"]): int(r["n"]) for r in await cur.fetchall()}
