"""The bot's chance that a window settles Up.

Polymarket US settles a window Up when the BRTI average over the last minute
before the window ends is at least the price to beat (itself a one-minute
BRTI average taken before the window starts, published on the market).

Bitcoin's log price is modelled as a random walk with per-second volatility
``sigma``. With ``tau`` seconds left, the settlement value is the walk's
average over the final 60 seconds, so its variance (in log terms) is
``sigma^2 * (tau - 40)`` when tau >= 60 (the 60-second average contributes
sigma^2 * 60 / 3) and ``sigma^2 * tau^3 / (3 * 60^2)`` inside the last minute
(where the part already elapsed is taken as the current price, an
approximation; the bot doesn't open trades then). Our spot is a stand-in for
BRTI, so ``basis_usd`` of independent noise is added on top.
"""

from __future__ import annotations

import math

AVG_SECONDS = 60.0


def settle_variance(sigma: float, tau: float) -> float:
    tau = max(tau, 0.0)
    if tau >= AVG_SECONDS:
        # Walk to the start of the averaging minute, then the average's own spread.
        return sigma * sigma * ((tau - AVG_SECONDS) + AVG_SECONDS / 3.0)
    return sigma * sigma * tau ** 3 / (3.0 * AVG_SECONDS ** 2)


def up_chance(spot: float, price_to_beat: float, sigma: float, tau: float,
              basis_usd: float = 0.0) -> float:
    """P(settlement average >= price to beat), clamped to [0.005, 0.995]."""
    if spot <= 0 or price_to_beat <= 0 or sigma <= 0:
        return 0.5
    var = settle_variance(sigma, tau) + (basis_usd / spot) ** 2
    if var <= 0:
        return 0.995 if spot >= price_to_beat else 0.005
    z = math.log(spot / price_to_beat) / math.sqrt(var)
    p = 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))
    return min(0.995, max(0.005, p))
