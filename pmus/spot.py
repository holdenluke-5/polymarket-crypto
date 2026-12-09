"""Bitcoin spot price, as a stand-in for CF Benchmarks' BRTI.

Polymarket US settles these markets on BRTI, which is licensed data. BRTI is
built from the order books of major US-dollar exchanges (Coinbase, Kraken,
Bitstamp, Gemini and others), so the median of their public quotes is a
close, free stand-in. Each exchange counts at the midpoint of its best bid and
ask (an order-book price, like BRTI), or its last trade if the book looks
wrong; a last trade can be minutes old on a quiet exchange. The model adds
``basis_usd`` of extra uncertainty for the gap. An exchange more than
``max_spot_spread_usd`` from the median of all of them is set aside as stale
or broken; a reading needs at least two remaining exchanges that agree within
``max_spot_spread_usd``; otherwise the bot doesn't trade on it.

Volatility comes from Coinbase's public one-minute candles.
"""

from __future__ import annotations

import math
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable

from pmus.http import Client, HttpError

SOURCES: dict[str, tuple[str, Callable[[Any], float | None]]] = {}


def _f(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) and out > 0 else None


MAX_BOOK_SPREAD = 0.002  # a bid/ask gap wider than 0.2% of the price isn't trusted


def _mid_or_last(bid: Any, ask: Any, last: Any) -> float | None:
    """Midpoint of the best bid and ask; the last trade if the book looks wrong."""
    b, a = _f(bid), _f(ask)
    if b is not None and a is not None and a >= b:
        mid = (a + b) / 2
        if a - b <= MAX_BOOK_SPREAD * mid:
            return mid
    return _f(last)


def _coinbase(body: Any) -> float | None:
    if not isinstance(body, dict):
        return None
    return _mid_or_last(body.get("bid"), body.get("ask"), body.get("price"))


def _first(value: Any) -> Any:
    return value[0] if isinstance(value, list) and value else None


def _kraken(body: Any) -> float | None:
    try:
        result = body["result"]
        pair = next(iter(result.values()))
        return _mid_or_last(_first(pair.get("b")), _first(pair.get("a")), _first(pair.get("c")))
    except (KeyError, TypeError, StopIteration, AttributeError):
        return None


def _bitstamp(body: Any) -> float | None:
    if not isinstance(body, dict):
        return None
    return _mid_or_last(body.get("bid"), body.get("ask"), body.get("last"))


def _gemini(body: Any) -> float | None:
    if not isinstance(body, dict):
        return None
    return _mid_or_last(body.get("bid"), body.get("ask"), body.get("last"))


SOURCES.update({
    "coinbase": ("https://api.exchange.coinbase.com/products/BTC-USD/ticker", _coinbase),
    "kraken": ("https://api.kraken.com/0/public/Ticker?pair=XBTUSD", _kraken),
    "bitstamp": ("https://www.bitstamp.net/api/v2/ticker/btcusd/", _bitstamp),
    "gemini": ("https://api.gemini.com/v1/pubticker/btcusd", _gemini),
})

CANDLES_URL = "https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=60"


@dataclass(frozen=True)
class SpotReading:
    price: float | None
    sources: dict[str, float]
    spread: float | None
    read_at: float
    problem: str | None  # why it's unusable, or None
    set_aside: tuple[str, ...] = ()  # exchanges ignored as too far from the rest


def combine(prices: dict[str, float], max_spread: float, now: float) -> SpotReading:
    if len(prices) < 2:
        return SpotReading(None, prices, None, now,
                           f"only {len(prices)} exchange price{'s' if len(prices) != 1 else ''} available")
    middle = statistics.median(prices.values())
    kept = {k: v for k, v in prices.items() if abs(v - middle) <= max_spread}
    set_aside = tuple(sorted(set(prices) - set(kept)))
    if len(kept) < 2 or (len(prices) >= 3 and len(kept) * 2 <= len(prices)):
        # No majority close to the middle: the exchanges genuinely disagree.
        spread = max(prices.values()) - min(prices.values())
        return SpotReading(None, prices, spread, now,
                           f"exchange prices disagree by ${spread:,.2f}", set_aside)
    spread = max(kept.values()) - min(kept.values())
    if spread > max_spread:
        return SpotReading(None, prices, spread, now,
                           f"exchange prices disagree by ${spread:,.2f}", set_aside)
    return SpotReading(statistics.median(kept.values()), prices, spread, now, None, set_aside)


def sigma_from_closes(closes: list[float], floor: float = 2e-5, cap: float = 5e-4) -> float | None:
    """Per-second volatility of log price from one-minute closes (oldest first)."""
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    if len(rets) < 10:
        return None
    per_minute = statistics.pstdev(rets)
    return min(cap, max(floor, per_minute / math.sqrt(60.0)))


class SpotFeed:
    def __init__(self, http: Client, max_spread: float, clock_fn=time.time,
                 sources: dict[str, tuple[str, Callable[[Any], float | None]]] | None = None) -> None:
        self.http = http
        self.max_spread = max_spread
        self._now = clock_fn
        self.sources = sources or SOURCES
        self._pool = ThreadPoolExecutor(max_workers=len(self.sources), thread_name_prefix="spot")
        self._sigma: float | None = None
        self._sigma_at = 0.0
        self.errors: dict[str, str] = {}

    def _one(self, name: str) -> tuple[str, float | None]:
        url, parse = self.sources[name]
        try:
            price = parse(self.http.get_json(url))
            if price is None:
                self.errors[name] = "unreadable reply"
            else:
                self.errors.pop(name, None)
            return name, price
        except (HttpError, OSError, ValueError) as exc:
            self.errors[name] = str(exc)[:120]
            return name, None

    def read(self) -> SpotReading:
        results = list(self._pool.map(self._one, list(self.sources)))
        prices = {name: price for name, price in results if price is not None}
        return combine(prices, self.max_spread, self._now())

    def sigma(self) -> float | None:
        """Refreshed at most once a minute; the last good value is kept on errors."""
        now = self._now()
        if self._sigma is not None and now - self._sigma_at < 60:
            return self._sigma
        try:
            rows = self.http.get_json(CANDLES_URL)
            # Coinbase returns [time, low, high, open, close, volume], newest first.
            closes = [float(r[4]) for r in sorted(rows, key=lambda r: r[0])][-61:]
            value = sigma_from_closes(closes)
            if value is not None:
                self._sigma, self._sigma_at = value, now
                self.errors.pop("candles", None)
        except (HttpError, OSError, ValueError, TypeError, IndexError) as exc:
            self.errors["candles"] = str(exc)[:120]
        return self._sigma

    def close(self) -> None:
        self._pool.shutdown(wait=False)
