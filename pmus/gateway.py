"""Public Polymarket US market data (gateway.polymarket.us, no account needed).

Shapes verified against live responses on 2026-12-08:
- GET /v1/events/slug/<event-slug> -> {"event": {"markets": [{"slug":
  "cpc-btc-updown-5m-...", "status": "MARKET_STATUS_OPEN", "feeCoefficient",
  "orderPriceMinTickSize", "minimumTradeQty", "marketSides": [{"long": true,
  "price": ...}], "assetPriceTerms": {"priceToBeat": {"value": "47469.66"},
  "settlementPrice": {...}, "windowStart", "windowEnd", "indexSymbol": "BRTI"}}]}}
- GET /v1/markets/<market-slug>/bbo -> {"marketData": {"bestBid": {"value"},
  "bestAsk": {"value"}, "state": "MARKET_STATE_OPEN", "bidShares", "askShares", ...}}

The market is one Yes(=Up) contract. Buying Down = selling Yes, so the Down
price to pay is 1 - (Yes best bid).
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

from pmus import clock
from pmus.http import Client, HttpError

GATEWAY = "https://gateway.polymarket.us"


def _px(obj: Any) -> float | None:
    if isinstance(obj, dict):
        obj = obj.get("value")
    try:
        value = float(obj)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


@dataclass(frozen=True)
class Market:
    event_slug: str
    slug: str
    status: str
    start_ts: int
    end_ts: int
    price_to_beat: float | None
    settle_price: float | None
    outcome: str | None  # "Up" / "Down" once resolved
    fee_coef: float | None
    tick: float
    min_qty: float
    index_symbol: str | None

    @property
    def open(self) -> bool:
        return self.status == "MARKET_STATUS_OPEN"


@dataclass(frozen=True)
class Quote:
    yes_bid: float | None
    yes_ask: float | None
    bid_shares: float | None
    ask_shares: float | None
    state: str
    read_at: float

    @property
    def up_ask(self) -> float | None:
        return self.yes_ask

    @property
    def down_ask(self) -> float | None:
        return None if self.yes_bid is None else round(1.0 - self.yes_bid, 4)

    @property
    def open(self) -> bool:
        return self.state == "MARKET_STATE_OPEN"


def parse_event(payload: Any, start_ts: int, window_seconds: int) -> Market | None:
    event = payload.get("event") if isinstance(payload, dict) else None
    markets = (event or {}).get("markets") or []
    if not markets:
        return None
    m = markets[0]
    terms = m.get("assetPriceTerms") or {}
    status = str(m.get("status") or "")
    outcome = None
    if status == "MARKET_STATUS_RESOLVED":
        for side in m.get("marketSides") or []:
            if _px(side.get("price")) == 1.0:
                outcome = "Up" if side.get("long") else "Down"
        if outcome is None:
            settle, ptb = _px(terms.get("settlementPrice")), _px(terms.get("priceToBeat"))
            if settle is not None and ptb is not None:
                outcome = "Up" if settle >= ptb else "Down"
    return Market(
        event_slug=str((event or {}).get("slug") or ""),
        slug=str(m.get("slug") or ""),
        status=status,
        start_ts=start_ts,
        end_ts=start_ts + window_seconds,
        price_to_beat=_px(terms.get("priceToBeat")),
        settle_price=_px(terms.get("settlementPrice")),
        outcome=outcome,
        fee_coef=_px(m.get("feeCoefficient")),
        tick=_px(m.get("orderPriceMinTickSize")) or 0.01,
        min_qty=_px(m.get("minimumTradeQty")) or 1.0,
        index_symbol=terms.get("indexSymbol"),
    )


def parse_bbo(payload: Any, now: float) -> Quote | None:
    data = payload.get("marketData") if isinstance(payload, dict) else None
    if not data:
        return None
    return Quote(
        yes_bid=_px(data.get("bestBid")),
        yes_ask=_px(data.get("bestAsk")),
        bid_shares=_px(data.get("bidShares")),
        ask_shares=_px(data.get("askShares")),
        state=str(data.get("state") or ""),
        read_at=now,
    )


def parse_book(payload: Any, now: float) -> Quote | None:
    """The best bid and offer of the full book, with the sizes really there."""
    data = payload.get("marketData") if isinstance(payload, dict) else None
    if not data:
        return None

    def best(name: str, pick) -> tuple[float | None, float]:
        levels = []
        for lvl in data.get(name) or []:
            p, q = _px(lvl.get("px")), _px(lvl.get("qty"))
            if p is not None and q is not None and q > 0:
                levels.append((p, q))
        if not levels:
            return None, 0.0
        top = pick(p for p, _ in levels)
        return top, sum(q for p, q in levels if abs(p - top) < 1e-9)

    bid, bid_qty = best("bids", max)
    ask, ask_qty = best("offers", min)
    return Quote(yes_bid=bid, yes_ask=ask, bid_shares=bid_qty, ask_shares=ask_qty,
                 state=str(data.get("state") or ""), read_at=now)


class Gateway:
    def __init__(self, http: Client, timeframe: str, window_seconds: int, base: str = GATEWAY,
                 clock_fn=time.time) -> None:
        self.http = http
        self.timeframe = timeframe
        self.window_seconds = window_seconds
        self.base = base
        self._now = clock_fn
        self._cache: dict[int, tuple[float, Market]] = {}

    def market(self, start_ts: int, *, refresh: bool = False) -> Market | None:
        """The window's market; cached once its price to beat is known."""
        now = self._now()
        hit = self._cache.get(start_ts)
        if hit and not refresh:
            read_at, m = hit
            if m.price_to_beat is not None and m.open:
                return m
            if now - read_at < 5:
                return m
        slug = clock.event_slug(start_ts, self.timeframe)
        try:
            # Also CDN-cached for up to 30 s; the price to beat and the result
            # matter as soon as they're published.
            payload = self.http.get_json(f"{self.base}/v1/events/slug/{slug}?fresh={int(now * 1000)}")
        except HttpError as exc:
            if exc.status == 404:
                return None
            raise
        m = parse_event(payload, start_ts, self.window_seconds)
        if m is not None:
            self._cache[start_ts] = (now, m)
            for old in [k for k in self._cache if k < start_ts - 12 * self.window_seconds]:
                self._cache.pop(old, None)
        return m

    def quote(self, market_slug: str) -> Quote | None:
        """The market's Yes bid/ask, fresh, or None when the exchange has none.

        The gateway sits behind a CDN that caches these answers for up to 30 s
        ("Cache-Control: public, max-age=30", Age up to 29, seen 2026-12-08),
        which in a 5-minute market is ancient: the bot was deciding on prices
        that were gone (no live order filled). A unique query string makes the
        CDN fetch from the exchange (cf-cache-status MISS). If an answer still
        reports an Age, the quote is back-dated by it, so the runner's
        staleness check refuses it. Polling stays at one request every few
        seconds, far under the 25-a-second limit.

        The bbo answers 404 for roughly the first minute of every window
        (2026-12-08); that's "no prices yet", not a network failure.
        """
        return self._read(market_slug, "bbo", parse_bbo)

    def book_quote(self, market_slug: str) -> Quote | None:
        """Like ``quote``, from the full order book. Its sizes are real: the bbo's
        bidShares said 120,000 while the book had 98 to 634 (2026-12-15)."""
        return self._read(market_slug, "book", parse_book)

    def _read(self, market_slug: str, what: str, parse) -> Quote | None:
        now = self._now()
        url = f"{self.base}/v1/markets/{market_slug}/{what}?fresh={int(now * 1000)}"
        resp = self.http.call("GET", url)
        if resp.status == 404:
            return None
        if not resp.ok:
            raise HttpError(f"HTTP {resp.status} from {url}", resp.status, resp.body)
        quote = parse(resp.body, now)
        if quote is None:
            return None
        try:
            age = float(resp.headers.get("age") or 0.0)
        except ValueError:
            age = 0.0
        if age > 0:
            from dataclasses import replace

            quote = replace(quote, read_at=now - age)
        return quote
