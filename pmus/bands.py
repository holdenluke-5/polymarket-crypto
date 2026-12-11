"""Price-band rules, simulated: "what if the bot only bought at 60–70¢?"

Luke asked (2026-12-09) whether the bot should trade only in the 60–70¢
range, where its first 12 real trades won 75% against the 64.6% needed. Twelve
trades can't tell that from luck, so the rule runs here as a simulation on
every window, with no money involved:

- Same chances and same rules as the real bot (copy mode: the copied side
  only; 4¢ edge after the fee; at least 60 s left; one trade per window),
  except the price must be inside the band.
- A simulated buy fills in full at the quoted ask with the taker fee, the
  first cycle the rule passes. Real fills can be worse (the bad fills the
  last look targets), so the status page also shows the bot's REAL trades
  in the band since the 2026-12-09 update.
- Settled from the window's published result.

Verdict, the same bar as "Ready to trade bigger?": at least 90 settled
trades, profit after fees above zero, and profit per trade at least 2
standard errors above zero. Switching the real bot is then one setting:
PMUS_PRICE_MIN=0.60 and PMUS_PRICE_MAX=0.70 in config.env.
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Any

from pmus import fees, strategy

# (name, lowest price, highest price, label, compare with real trades in the band?)
# "own" (Luke, 2026-12-11): the bot's own chances with its normal rules, kept
# running in simulation while real money copies Terry, so it keeps building a
# track record (the learned chances keep refitting from every window either way).
RULES: tuple[tuple[str, float, float, str, bool], ...] = (
    ("60-70", 0.60, 0.70, "Only 60–70¢", True),
    ("own", 0.50, 0.95, "The bot's own chances, every window (50–95¢)", False),
)
VERDICT_TRADES = 90
VERDICT_Z = 2.0


def step(ledger, settings, *, wslug: str, start: int, tau: float, quote, chances: dict[str, float],
         fee_rate: float, tick: float, now: float) -> None:
    """One cycle: a simulated buy for each rule that has none yet in this window."""
    if not chances or tau < settings.min_seconds_left:
        return
    if len(chances) == 1:
        (side, chance), = chances.items()
        only_side, up = side, (chance if side == "Up" else 1.0 - chance)
    else:
        only_side, up = None, chances["Up"]
    for name, low, high, _label, _real in RULES:
        if ledger.band_trade(wslug, name) is not None:
            continue
        s = replace(settings, price_min=low, price_max=high)
        d = strategy.decide(up_chance=up, quote=quote, tau=tau, settings=s, shares=settings.shares,
                            fee_rate=fee_rate, tick=tick, only_side=only_side)
        if d.action != "buy" or d.price is None:
            continue
        qty = float(settings.shares)
        if d.price * qty > settings.max_trade_usd:
            qty = float(int(settings.max_trade_usd / d.price))
        if qty < 1:
            continue
        ledger.band_insert(window_slug=wslug, window_start=start, rule=name, side=d.side, qty=qty,
                           price=d.price, fee_usd=fees.taker_fee_usd(qty, d.price, fee_rate),
                           chance=d.chance, ts=now)


def _verdict(pnls: list[float]) -> dict[str, Any]:
    n = len(pnls)
    total = sum(pnls)
    mean = total / n if n else 0.0
    sd = math.sqrt(sum((x - mean) ** 2 for x in pnls) / (n - 1)) if n > 1 else 0.0
    z = mean / (sd / math.sqrt(n)) if n > 1 and sd > 0 else None
    ok = n >= VERDICT_TRADES and total > 0 and z is not None and z >= VERDICT_Z
    return {"n": n, "pnl_usd": round(total, 2), "per_trade": round(mean, 4) if n else None,
            "z": None if z is None else round(z, 2), "ready": ok}


def summary(ledger, since: float) -> list[dict[str, Any]]:
    """Each rule: simulated results, the real trades in its band since ``since``, a verdict."""
    out = []
    real = ledger.settled_trades("live", since)
    for name, low, high, label, compare_real in RULES:
        sim = ledger.band_settled(name)
        sim_pnl = [float(r["pnl_usd"]) for r in sim]
        sim_v = _verdict(sim_pnl)
        sim_won = sum(1 for r in sim if r["outcome"] == r["side"])
        contracts = sum(float(r["qty"]) for r in sim)
        need = ((sum(float(r["qty"]) * float(r["price"]) + float(r["fee_usd"]) for r in sim) / contracts)
                if contracts else None)
        in_band = [r for r in real if low <= float(r["avg_price"] or 0) <= high] if compare_real else []
        real_v = _verdict([float(r["pnl_usd"] or 0) for r in in_band])
        out.append({
            "rule": name, "low": low, "high": high, "label": label, "compare_real": compare_real,
            "sim": {**sim_v, "won": round(sim_won / len(sim), 4) if sim else None,
                    "break_even": round(need, 4) if need is not None else None,
                    "open": ledger.band_open_count(name)},
            "real_since_update": {**real_v,
                                  "won": round(sum(1 for r in in_band if r["outcome"] == r["side"]) / len(in_band), 4)
                                  if in_band else None},
            "verdict": (("ready: the bot's own chances have an edge (switching is PMUS_STRATEGY=own, your call)"
                         if name == "own" else "ready: consider PMUS_PRICE_MIN/MAX for this band (your call)")
                        if sim_v["ready"]
                        else f"not yet: needs {VERDICT_TRADES}+ settled, profit above zero and z ≥ {VERDICT_Z:.0f}"),
        })
    return out
