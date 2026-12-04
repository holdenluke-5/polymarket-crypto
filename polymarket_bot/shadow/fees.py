"""Polymarket taker-fee math for the shadow forward-tester.

Pure functions, stdlib only. The shadow tester settles each candidate
strategy's would-be trade net of the Polymarket taker fee, so every
PnL number flows through :func:`net_pnl_per_share`. The fee is charged
on entry (per share bought) regardless of how the market resolves.

Fee model (Polymarket): ``fee_per_share(p) = fee_rate * p * (1 - p)``,
a symmetric parabola peaking at ``p = 0.5`` and vanishing at the
certain prices ``p = 0`` and ``p = 1``. With the default 6% rate the
worst-case fee is ``0.06 * 0.25 = 0.015`` (1.5 cents) per share.

Which rate (2026-12-04): Polymarket US, the CFTC-regulated exchange a US
trader can actually use, charges ``0.06 * C * p * (1 - p)`` on taker fills.
The international exchange charged 0.07 on crypto until 2026-11-20, then 0.05
on BTC 5/15-minute Up/Down; US persons can't use it. The paper bot models the
venue it would really trade on, so the default is 0.06. Every fill stores the
fee it paid, so fills before the change keep their 0.07 fee. The environment
variable ``TAKER_FEE_RATE`` overrides it (for example ``0.05``).
"""

from __future__ import annotations

import os


def _env_rate(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        return default
    return value if 0.0 <= value <= 0.25 else default


# Venue taker-fee rate for crypto Up/Down markets (see module docstring).
DEFAULT_TAKER_FEE_RATE = _env_rate("TAKER_FEE_RATE", 0.06)

# The fee rate the fixed-spec shadow candidates registered before 2026-12-04
# use in their "edge must beat fees" entry check. Their specs are frozen, so
# the fee change doesn't move their entries; their settled PnL still pays the
# rate in force at settlement, like every other row.
FROZEN_FEE_GATE_RATE = 0.07

# Shadow candidates that buy with resting limit orders (shadow/maker.py). A
# maker fill pays no taker fee; maker rebates are left out (conservative).
MAKER_MODEL_IDS: frozenset[str] = frozenset({"maker_learned_v1"})
# Candidates that post a limit order first and, if it hasn't filled late in
# the window, may buy at the ask instead (shadow/maker.py, 2026-12-04). Their
# maker fills pay no fee; their taker fills pay it. The two are told apart by
# the recorded reason (``MAKER_REASON_PREFIX``).
HYBRID_MODEL_IDS: frozenset[str] = frozenset({"hybrid_learned_v1"})
MAKER_REASON_PREFIX = "maker:"


def pays_taker_fee(model_id: str, reason: str | None = None) -> bool:
    """Whether a shadow fill by ``model_id`` (with ``reason``) paid the taker fee."""
    if model_id in MAKER_MODEL_IDS:
        return False
    if model_id in HYBRID_MODEL_IDS:
        return not str(reason or "").startswith(MAKER_REASON_PREFIX)
    return True


def taker_fee_per_share(price: float, fee_rate: float = DEFAULT_TAKER_FEE_RATE) -> float:
    """Polymarket taker fee paid per share at entry price ``price``.

    The fee is ``fee_rate * price * (1 - price)``: zero at the certain
    prices (0 and 1) and maximal at 0.5. It is charged on entry and does
    not depend on the eventual outcome.
    """
    return fee_rate * price * (1.0 - price)


def net_pnl_per_share(
    entry_price: float, won: bool, fee_rate: float = DEFAULT_TAKER_FEE_RATE
) -> float:
    """Net PnL per share, after the entry taker fee.

    A winning share pays out 1.0 against the ``entry_price`` cost, so the
    gross is ``1 - entry`` on a win and ``-entry`` on a loss. The taker
    fee is subtracted in both cases because it is charged at entry.
    """
    gross = (1.0 - entry_price) if won else -entry_price
    return gross - taker_fee_per_share(entry_price, fee_rate)


def breakeven_winrate(entry_price: float, fee_rate: float = DEFAULT_TAKER_FEE_RATE) -> float:
    """Win-rate at which expected net PnL per share is exactly zero.

    Let ``p = entry_price`` and ``fee = taker_fee_per_share(p)``. With a
    win-rate ``w`` the expected net PnL per share is

        EV(w) = w * net_pnl(won=True)  + (1 - w) * net_pnl(won=False)
              = w * ((1 - p) - fee)    + (1 - w) * (-p - fee)
              = w * (1 - p) - (1 - w) * p - fee      # the ±fee terms sum to -fee
              = w - p - fee.

    Setting ``EV(w) = 0`` gives the breakeven win-rate

        w* = p + fee = p + fee_rate * p * (1 - p).

    Because ``fee > 0`` for any ``0 < p < 1``, ``w*`` is strictly greater
    than the entry price ``p``: the fee raises the win-rate you must clear
    to break even above the naive "win more often than you pay" bar.
    """
    return entry_price + taker_fee_per_share(entry_price, fee_rate)
