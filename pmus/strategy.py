"""Entry rule: the paper trader's best-per-trade rules, on Polymarket US.

Mirrors the "Learning, 4¢ edge, 1 trade a window" strategy from the paper
trader (raw model here: there's no history to learn from on this exchange
yet). For each side, edge = chance - price - fee per share. Trade the better
side when its edge is at least ``edge_min`` (and below ``edge_max``, where a
bigger "edge" means stale or broken data), its price is in
[price_min, price_max], and at least ``min_seconds_left`` remain. At most one
trade per window (enforced again by the ledger). Hold to settlement: no exits.
"""

from __future__ import annotations

from dataclasses import dataclass

from pmus import fees
from pmus.config import Settings
from pmus.gateway import Quote


@dataclass(frozen=True)
class Decision:
    action: str            # "buy" or "skip"
    reason: str
    side: str | None = None        # "Up" or "Down"
    price: float | None = None     # what one contract of that side costs
    yes_price: float | None = None  # the same order on the Yes book (Polymarket US quotes Yes)
    book_side: str | None = None   # "BID" (buy Yes) or "ASK" (sell Yes = buy No)
    chance: float | None = None    # the bot's chance for that side
    fee_per_share: float | None = None
    edge: float | None = None      # after the fee, per contract


def _edge(chance: float, price: float, shares: float, rate: float) -> tuple[float, float]:
    fps = fees.fee_per_share(shares, price, rate)
    return chance - price - fps, fps


def decide(*, up_chance: float, quote: Quote, tau: float, settings: Settings,
           shares: float, fee_rate: float | None = None) -> Decision:
    rate = settings.fee_rate if fee_rate is None else fee_rate
    if tau < settings.min_seconds_left:
        return Decision("skip", f"only {int(tau)}s left (needs {int(settings.min_seconds_left)}s)")
    if not quote.open:
        return Decision("skip", f"market not open ({quote.state or 'unknown'})")
    options = []
    if quote.up_ask is not None:
        edge, fps = _edge(up_chance, quote.up_ask, shares, rate)
        options.append(("Up", quote.up_ask, quote.up_ask, "BID", up_chance, fps, edge))
    if settings.allow_down and quote.down_ask is not None and quote.yes_bid is not None:
        down_chance = 1.0 - up_chance
        edge, fps = _edge(down_chance, quote.down_ask, shares, rate)
        options.append(("Down", quote.down_ask, quote.yes_bid, "ASK", down_chance, fps, edge))
    if not options:
        return Decision("skip", "no prices to trade at")
    side, price, yes_price, book, chance, fps, edge = max(options, key=lambda o: o[6])
    base = dict(side=side, price=price, yes_price=yes_price, book_side=book,
                chance=chance, fee_per_share=fps, edge=edge)
    if edge < settings.edge_min:
        return Decision("skip", f"best edge {edge * 100:+.1f}¢ ({side}) is under "
                                f"{settings.edge_min * 100:.0f}¢", **base)
    if edge > settings.edge_max:
        return Decision("skip", f"edge {edge * 100:.1f}¢ is too big to trust "
                                "(stale or bad data)", **base)
    if not settings.price_min <= price <= settings.price_max:
        return Decision("skip", f"{side} costs {price * 100:.0f}¢, outside "
                                f"{settings.price_min * 100:.0f}–{settings.price_max * 100:.0f}¢", **base)
    return Decision("buy", f"{side} at {price * 100:.0f}¢: chance {chance * 100:.1f}%, "
                           f"edge {edge * 100:+.1f}¢ after the fee", **base)
