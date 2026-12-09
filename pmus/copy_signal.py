"""Copy mode: follow the practice (paper) bot's picks on Polymarket US.

The paper trader on the same PC (http://127.0.0.1:7860, a separate program)
watches the Chainlink price its own markets settle on, uses learned chances
fitted on thousands of windows, and trades the "4¢ edge, 1 trade a window"
rules. Its comparison log showed its picks carrying over to Polymarket US
(10 windows checked on 2026-12-08: one outcome disagreement). Luke asked
(2026-12-08 10:54 PM MT) for the real-money bot to copy it.

Each cycle the bot reads the paper bot's ``/api/simple`` (read-only, local):

- **pick**: an open paper position in the SAME window (same start time and
  timeframe) gives the side.
- **chance**: the paper bot's current chance for that side (its learned
  chance, ``market.chance_up``), taken only while its market is that same
  window and its reading is fresh and not degraded.

The real-money bot then buys that side only if its own Polymarket US price
still leaves ``edge_min`` after the fee with that chance (strategy.decide
with only that side allowed). No pick, a stale or different window, or the
paper bot not answering: no trade (or the bot's own model, if
``PMUS_COPY_FALLBACK=own``). Nothing is ever sent to the paper bot.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pmus.http import Client, HttpError

DEFAULT_URL = "http://127.0.0.1:7860/api/simple"
MAX_TICK_AGE_SECONDS = 20.0


@dataclass(frozen=True)
class CopySignal:
    side: str | None          # "Up" / "Down", or None when there's nothing to copy
    chance: float | None      # paper bot's chance for that side
    paper_price: float | None  # what the paper bot paid
    reason: str               # plain-English status (why None, or what was copied)
    available: bool = True    # False when the paper bot couldn't be read at all


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def interpret(body: Any, window_start: int, timeframe: str) -> CopySignal:
    """The copy signal for one window from a paper ``/api/simple`` reply (pure)."""
    if not isinstance(body, dict):
        return CopySignal(None, None, None, "the practice bot's reply wasn't readable", available=False)
    bot = body.get("bot") or {}
    if str(bot.get("state", "")).lower() not in ("running", ""):
        return CopySignal(None, None, None, f"the practice bot is {bot.get('state')}", available=False)
    market = body.get("market") or {}
    if _num(market.get("start_ts")) != float(window_start) or market.get("timeframe") != timeframe:
        return CopySignal(None, None, None, "the practice bot is watching a different window")
    if market.get("degraded") or not market.get("fresh", True):
        return CopySignal(None, None, None, "the practice bot's prices are stale or degraded")
    age = _num(market.get("tick_age_s"))
    if age is not None and age > MAX_TICK_AGE_SECONDS:
        return CopySignal(None, None, None, f"the practice bot's last reading is {age:.0f}s old")
    pick = None
    for pos in body.get("positions") or []:
        if _num(pos.get("start_ts")) == float(window_start) and str(pos.get("window_slug", "")).find(
                f"-{timeframe}-") >= 0:
            pick = pos
            break
    if pick is None:
        return CopySignal(None, None, None, "the practice bot hasn't picked this window")
    side = "Up" if str(pick.get("side", "")).lower() == "up" else "Down"
    up = _num(market.get("chance_up"))
    if up is None:
        up = _num(market.get("chance_up_raw"))
    if up is None or not 0.0 < up < 1.0:
        return CopySignal(None, None, None, "the practice bot has no chance for this window")
    chance = up if side == "Up" else 1.0 - up
    price = _num(pick.get("entry_price"))
    paid = f" at {price * 100:.0f}¢" if price is not None else ""
    return CopySignal(side, chance, price,
                      f"practice bot bought {side}{paid}; its chance now {chance * 100:.1f}%")


class PaperFeed:
    def __init__(self, http: Client | None = None, url: str = DEFAULT_URL) -> None:
        # Local and quick: never let a slow paper bot hold up a cycle.
        self.http = http or Client(timeout=2.0, retries=0)
        self.url = url

    def read(self, window_start: int, timeframe: str) -> CopySignal:
        try:
            body = self.http.get_json(self.url)
        except (HttpError, ValueError, OSError) as exc:
            return CopySignal(None, None, None, f"couldn't reach the practice bot ({exc})", available=False)
        return interpret(body, window_start, timeframe)
