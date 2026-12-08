"""Polymarket US taker fee (schedule effective 2026-10-19, docs.polymarket.us/fees).

Fee = rate x contracts x p x (1 - p), rounded to the nearest cent with
banker's rounding (half to even). The rate is 0.0695 for standard markets.
Makers pay nothing at the base tier. p(1 - p) is the same for the Yes price
and the No price, so the fee doesn't depend on which side is bought.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal


def taker_fee_usd(contracts: float, price: float, rate: float) -> float:
    exact = Decimal(str(rate)) * Decimal(str(contracts)) * Decimal(str(price)) * (1 - Decimal(str(price)))
    return float(exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN))


def fee_per_share(contracts: float, price: float, rate: float) -> float:
    """The rounded order fee spread over its contracts (what the edge check uses)."""
    if contracts <= 0:
        return 0.0
    return taker_fee_usd(contracts, price, rate) / contracts
