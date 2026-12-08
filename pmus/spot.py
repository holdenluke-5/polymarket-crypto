"""Bitcoin spot price, as a stand-in for CF Benchmarks' BRTI.

Polymarket US settles these markets on BRTI, which is licensed data. BRTI is
built from the order books of major US-dollar exchanges (Coinbase, Kraken,
Bitstamp, Gemini and others), so the median of their public last prices is a
close, free stand-in. The model adds ``basis_usd`` of extra uncertainty for
the gap. A reading needs at least two exchanges that agree within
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


def _coinbase(body: Any) -> float | None:
    return _f(body.get("price")) if isinstance(body, dict) else None


def _kraken(body: Any) -> float | None:
    try:
        result = body["result"]
        pair = next(iter(result.values()))
        return _f(pair["c"][0])
    except (KeyError, TypeError, StopIteration, IndexError):
        return None


def _bitstamp(body: Any) -> float | None:
    return _f(body.get("last")) if isinstance(body, dict) else None


def _gemini(body: Any) -> float | None:
    return _f(body.get("last")) if isinstance(body, dict) else None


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


def combine(prices: dict[str, float], max_spread: float, now: float) -> SpotReading:
    if len(prices) < 2:
        return SpotReading(None, prices, None, now,
                           f"only {len(prices)} exchange price{'s' if len(prices) != 1 else ''} available")
    spread = max(prices.values()) - min(prices.values())
    if spread > max_spread:
        return SpotReading(None, prices, spread, now,
                           f"exchange prices disagree by ${spread:,.2f}")
    return SpotReading(statistics.median(prices.values()), prices, spread, now, None)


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
