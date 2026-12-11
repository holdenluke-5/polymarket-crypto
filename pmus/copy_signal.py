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
with only that side allowed).

The practice bot's reading can be several seconds old (it ticks every 5 s by
default, and readings up to 20 s old are accepted). Since 2026-12-09 the bot
takes off its chance however much Bitcoin's move since that reading has cost
the copied side by the bot's own model (``tick_ts``; runner.py), so a pick
whose price is falling isn't bought on a stale chance. A move in the side's
favour is not added. No pick, a stale or different window, or the
paper bot not answering: no trade (or the bot's own model, if
``PMUS_COPY_FALLBACK=own``). Nothing is ever sent to the paper bot.
"""

from __future__ import annotations

import time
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
    tick_ts: float | None = None  # when the practice bot took the reading behind its chance


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def interpret(body: Any, window_start: int, timeframe: str, now: float | None = None) -> CopySignal:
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
    tick_ts = _num(market.get("tick_ts"))
    if tick_ts is None and age is not None and now is not None:
        tick_ts = now - age
    return CopySignal(side, chance, price,
                      f"practice bot bought {side}{paid}; its chance now {chance * 100:.1f}%",
                      tick_ts=tick_ts)


class PaperFeed:
    def __init__(self, http: Client | None = None, url: str = DEFAULT_URL, clock_fn=time.time) -> None:
        # Local and quick: never let a slow paper bot hold up a cycle.
        self.http = http or Client(timeout=2.0, retries=0)
        self.url = url
        self._now = clock_fn

    def read(self, window_start: int, timeframe: str) -> CopySignal:
        try:
            body = self.http.get_json(self.url)
        except (HttpError, ValueError, OSError) as exc:
            return CopySignal(None, None, None, f"couldn't reach the practice bot ({exc})", available=False)
        return interpret(body, window_start, timeframe, now=self._now())


# How long a background read may take (the practice bot's page took 1.1-5.4 s
# to answer on 2026-12-10, so the old 2 s limit timed out in 211 of 246 windows).
BACKGROUND_TIMEOUT_SECONDS = 10.0
# A cached reply older than this is not used.
MAX_REPLY_AGE_SECONDS = 15.0


class BackgroundPaperFeed:
    """The practice bot read in a background thread, so a slow reply never
    holds up a cycle or makes it skip. ``read()`` interprets the newest reply;
    its age is added to the practice bot's own reading age, so the 20 s limit
    and the Bitcoin-move correction (which uses ``tick_ts``) still apply."""

    def __init__(self, http: Client | None = None, url: str = DEFAULT_URL, clock_fn=time.time,
                 *, start: bool = True, every: float = 1.0) -> None:
        import threading

        self.http = http or Client(timeout=BACKGROUND_TIMEOUT_SECONDS, retries=0)
        self.url = url
        self._now = clock_fn
        self.every = every
        self._body: Any = None
        self._at: float | None = None
        self.error: str | None = None
        self._stop = threading.Event()
        if start:
            threading.Thread(target=self._loop, name="paper-feed", daemon=True).start()

    def poll_once(self) -> None:
        try:
            body = self.http.get_json(self.url)
            self._body, self._at, self.error = body, self._now(), None
        except (HttpError, ValueError, OSError) as exc:
            self.error = str(exc)[:160]

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(self.every)

    def close(self) -> None:
        self._stop.set()

    def read(self, window_start: int, timeframe: str) -> CopySignal:
        now = self._now()
        if self._at is None:
            why = f"couldn't reach the practice bot ({self.error})" if self.error else "waiting for the practice bot"
            return CopySignal(None, None, None, why, available=False)
        reply_age = now - self._at
        if reply_age > MAX_REPLY_AGE_SECONDS:
            return CopySignal(None, None, None, f"the practice bot hasn't answered for {reply_age:.0f}s"
                              + (f" ({self.error})" if self.error else ""), available=False)
        body = self._body
        if isinstance(body, dict) and isinstance(body.get("market"), dict):
            market = dict(body["market"])
            age = _num(market.get("tick_age_s"))
            if age is not None:
                market["tick_age_s"] = age + reply_age
            body = {**body, "market": market}
        return interpret(body, window_start, timeframe, now=now)
