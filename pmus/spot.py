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

import bisect
import json
import logging
import math
import statistics
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from pmus.http import Client, HttpError
from pmus.ws import WebSocket, WebSocketError

log = logging.getLogger("pmus.spot")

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
    ages: dict[str, float] = field(default_factory=dict)  # seconds since each price arrived
    how: dict[str, str] = field(default_factory=dict)     # "stream" or "rest" per exchange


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


# ---------------------------------------------------------------------------
# Live prices: streams plus REST in the background
# ---------------------------------------------------------------------------
#
# Polling four exchanges every cycle left the bot's Bitcoin price up to two
# seconds (plus four web requests) old when it decided, while Polymarket US's
# market makers react within a fraction of a second. LiveSpotFeed keeps every
# exchange's price current in background threads, so ``read()`` never waits on
# the network:
#
# - Coinbase and Kraken (the two biggest BRTI exchanges) over their public
#   WebSocket feeds: Coinbase's ``ticker`` channel (best bid/ask at every
#   trade) and Kraken v2 ``ticker`` with ``event_trigger: bbo`` (every change
#   of the best bid or ask). Both also send a heartbeat about once a second.
# - Bitstamp and Gemini over REST, once a second each.
# - A stream that goes quiet for more than STREAM_FRESH_SECONDS, or drops,
#   is covered by REST polling for that exchange until it's back.
# - Prices older than MAX_SOURCE_AGE seconds aren't used, and the bot doesn't
#   decide unless at least one is MAX_NEWEST_AGE seconds old or newer. Ages
#   come from a monotonic clock, so a Windows clock correction can't make an
#   old price look new.
#
# It also keeps four minutes of the combined price (``price_at``), which lets
# copy mode see how far Bitcoin has moved since the practice bot's reading.


@dataclass(frozen=True)
class StreamSpec:
    url: str
    subscribe: tuple[str, ...]                        # messages sent after connecting
    parse: Callable[[Any], float | None]              # one decoded message -> price
    error: Callable[[Any], str | None] = lambda msg: None  # an error message, if it is one


def _coinbase_ws(msg: Any) -> float | None:
    if not isinstance(msg, dict) or msg.get("type") != "ticker" or msg.get("product_id") != "BTC-USD":
        return None
    return _mid_or_last(msg.get("best_bid"), msg.get("best_ask"), msg.get("price"))


def _coinbase_ws_error(msg: Any) -> str | None:
    if isinstance(msg, dict) and msg.get("type") == "error":
        return f"{msg.get('message')}: {msg.get('reason')}"
    return None


def _kraken_ws(msg: Any) -> float | None:
    if not isinstance(msg, dict) or msg.get("channel") != "ticker" or msg.get("type") not in ("snapshot", "update"):
        return None
    for row in msg.get("data") or []:
        if isinstance(row, dict) and row.get("symbol") == "BTC/USD":
            return _mid_or_last(row.get("bid"), row.get("ask"), row.get("last"))
    return None


def _kraken_ws_error(msg: Any) -> str | None:
    if isinstance(msg, dict) and (msg.get("success") is False or msg.get("error")):
        return str(msg.get("error") or "subscription refused")
    return None


STREAMS: dict[str, StreamSpec] = {
    "coinbase": StreamSpec(
        "wss://ws-feed.exchange.coinbase.com",
        (json.dumps({"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["ticker", "heartbeat"]}),),
        _coinbase_ws, _coinbase_ws_error),
    "kraken": StreamSpec(
        "wss://ws.kraken.com/v2",
        (json.dumps({"method": "subscribe", "params": {"channel": "ticker", "symbol": ["BTC/USD"],
                                                       "event_trigger": "bbo", "snapshot": True}}),),
        _kraken_ws, _kraken_ws_error),
}

STREAM_FRESH_SECONDS = 3.0     # a streamed price older than this: poll REST for it too
MAX_SOURCE_AGE = 3.0           # prices older than this aren't used
MAX_NEWEST_AGE = 2.0           # the bot doesn't decide unless some price is at least this new
REST_EVERY = {"coinbase": 2.0, "kraken": 2.0, "bitstamp": 1.0, "gemini": 1.0}
SAMPLE_EVERY = 0.25            # background loop period (also the history's spacing)
HISTORY_SECONDS = 240.0
SILENT_RECONNECT_SECONDS = 15.0  # a stream with no message at all for this long reconnects
SIGMA_EVERY = 60.0


@dataclass(frozen=True)
class _Price:
    price: float
    mono: float  # time.monotonic() when it arrived (ages and ordering: immune to clock changes)
    how: str     # "stream" or "rest"


class LiveSpotFeed:
    """Bitcoin's price from four exchanges, kept current in the background.

    Same interface as SpotFeed (``read``, ``sigma``, ``errors``, ``close``),
    plus ``price_at(ts)`` and ``instant = True`` (reading costs nothing, so
    the bot reads it after Polymarket US's quote and again just before it
    sends an order). ``start=False`` builds it without threads, for tests:
    then ``step()`` and ``on_message()`` are called by hand.
    """

    instant = True

    def __init__(self, http: Client, max_spread: float, clock_fn=time.time, *,
                 sources: dict[str, tuple[str, Callable[[Any], float | None]]] | None = None,
                 streams: dict[str, StreamSpec] | None = None, ws_factory=WebSocket,
                 start: bool = True, mono_fn=None) -> None:
        self.http = http
        self.max_spread = max_spread
        self._now = clock_fn  # wall clock: only for the history that copy mode looks up
        # Ages use a monotonic clock, so a Windows time correction can't make
        # an old price look new (or a new one old). Tests pass one fake clock for both.
        self._mono = mono_fn or (time.monotonic if clock_fn is time.time else clock_fn)
        self.sources = sources or SOURCES
        self.streams = STREAMS if streams is None else streams
        self._ws_factory = ws_factory
        self._lock = threading.Lock()
        self._values: dict[str, _Price] = {}
        self._history: deque[tuple[float, float]] = deque()
        self._last_poll: dict[str, float] = {}
        self._busy: dict[str, bool] = {}
        self._sigma: float | None = None
        self._sigma_at = 0.0
        self._sigma_try = -1e18
        self.errors: dict[str, str] = {}
        self.stream_state: dict[str, str] = {name: "starting" for name in self.streams}
        self._sockets: dict[str, Any] = {}
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._pool: ThreadPoolExecutor | None = None
        if start:
            self._pool = ThreadPoolExecutor(max_workers=len(self.sources) + 1, thread_name_prefix="spot-rest")
            for name, spec in self.streams.items():
                t = threading.Thread(target=self._stream_loop, args=(name, spec), name=f"stream-{name}",
                                     daemon=True)
                t.start()
                self._threads.append(t)
            t = threading.Thread(target=self._bg_loop, name="spot-poller", daemon=True)
            t.start()
            self._threads.append(t)

    # -- storing ---------------------------------------------------------------
    def _store(self, name: str, price: float | None, mono: float, how: str) -> None:
        if price is None:
            return
        with self._lock:
            old = self._values.get(name)
            if old is None or mono >= old.mono:
                self._values[name] = _Price(price, mono, how)

    def on_message(self, name: str, text: str) -> None:
        """One message from an exchange's stream."""
        spec = self.streams[name]
        try:
            msg = json.loads(text)
        except ValueError:
            return
        problem = spec.error(msg)
        if problem:
            self.errors[f"{name} stream"] = problem[:120]
            return
        price = spec.parse(msg)
        if price is not None:
            self._store(name, price, self._mono(), "stream")
            self.errors.pop(f"{name} stream", None)

    # -- background work -------------------------------------------------------
    def _stream_loop(self, name: str, spec: StreamSpec) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            ws = None
            try:
                ws = self._ws_factory(spec.url, timeout=5.0)
                ws.connect()
                self._sockets[name] = ws
                for message in spec.subscribe:
                    ws.send_text(message)
                self.stream_state[name] = "connected"
                backoff = 1.0
                last = self._mono()
                while not self._stop.is_set():
                    try:
                        text = ws.recv()
                    except TimeoutError:
                        if self._mono() - last > SILENT_RECONNECT_SECONDS:
                            raise WebSocketError(f"no messages for {SILENT_RECONNECT_SECONDS:.0f}s")
                        ws.ping()
                        continue
                    last = self._mono()
                    self.on_message(name, text)
            except Exception as exc:  # noqa: BLE001 - a stream must never take the bot down
                if not self._stop.is_set():
                    self.errors[f"{name} stream"] = str(exc)[:120]
                    self.stream_state[name] = "reconnecting (prices from REST meanwhile)"
            finally:
                self._sockets.pop(name, None)
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:  # noqa: BLE001
                        pass
            self._stop.wait(backoff)
            backoff = min(30.0, backoff * 2)

    def _submit(self, fn, *args) -> None:
        if self._pool is None:
            fn(*args)
        else:
            self._pool.submit(fn, *args)

    def _rest_due(self, name: str, now: float) -> bool:
        v = self._values.get(name)
        if name in self.streams and v is not None and v.how == "stream" and now - v.mono <= STREAM_FRESH_SECONDS:
            return False
        return now - self._last_poll.get(name, -1e18) >= REST_EVERY.get(name, 1.0)

    def _poll_one(self, name: str) -> None:
        url, parse = self.sources[name]
        asked = self._mono()
        try:
            price = parse(self.http.get_json(url))
            if price is None:
                self.errors[name] = "unreadable reply"
            else:
                self.errors.pop(name, None)
                # Stamped with the time it was asked for: never newer than it is.
                self._store(name, price, asked, "rest")
        except (HttpError, OSError, ValueError) as exc:
            self.errors[name] = str(exc)[:120]
        except Exception as exc:  # noqa: BLE001
            self.errors[name] = str(exc)[:120]
        finally:
            self._busy[name] = False

    def _refresh_sigma(self) -> None:
        try:
            rows = self.http.get_json(CANDLES_URL)
            closes = [float(r[4]) for r in sorted(rows, key=lambda r: r[0])][-61:]
            value = sigma_from_closes(closes)
            if value is not None:
                self._sigma, self._sigma_at = value, self._mono()
                self.errors.pop("candles", None)
        except (HttpError, OSError, ValueError, TypeError, IndexError) as exc:
            self.errors["candles"] = str(exc)[:120]
        finally:
            self._busy["candles"] = False

    def step(self) -> None:
        """One pass: start the REST reads that are due, refresh volatility, sample."""
        now = self._mono()
        for name in self.sources:
            if self._busy.get(name) or not self._rest_due(name, now):
                continue
            self._busy[name] = True
            self._last_poll[name] = now
            self._submit(self._poll_one, name)
        if (not self._busy.get("candles") and now - self._sigma_at >= SIGMA_EVERY
                and now - self._sigma_try >= 10.0):
            self._busy["candles"] = True
            self._sigma_try = now
            self._submit(self._refresh_sigma)
        self._sample(self._now())

    def _bg_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.step()
            except Exception:  # noqa: BLE001
                log.exception("spot poller pass failed")
            self._stop.wait(SAMPLE_EVERY)

    def _sample(self, now: float) -> None:
        reading = self.read()
        if reading.price is None:
            return
        with self._lock:
            if self._history and now < self._history[-1][0] - 0.5:
                # The PC's clock was set back: the old times no longer line
                # up with anyone else's, so start the history again.
                self._history.clear()
            if self._history and now <= self._history[-1][0]:
                return
            self._history.append((now, reading.price))
            while self._history and self._history[0][0] < now - HISTORY_SECONDS:
                self._history.popleft()

    # -- reading ---------------------------------------------------------------
    def read(self) -> SpotReading:
        now = self._mono()
        with self._lock:
            values = dict(self._values)
        fresh = {name: v for name, v in values.items() if -0.5 <= now - v.mono <= MAX_SOURCE_AGE}
        reading = combine({name: v.price for name, v in fresh.items()}, self.max_spread, self._now())
        return replace(reading, ages={name: round(now - v.mono, 2) for name, v in values.items()},
                       how={name: v.how for name, v in fresh.items()})

    def price_at(self, ts: float) -> float | None:
        """The combined price at time ``ts`` (the last sample at or before it),
        or None when the history doesn't reach back that far."""
        with self._lock:
            if not self._history:
                return None
            times = [t for t, _ in self._history]
            i = bisect.bisect_right(times, ts) - 1
            if i < 0:
                return None
            t, price = self._history[i]
        return price if ts - t <= 2.0 else None

    def sigma(self) -> float | None:
        return self._sigma

    def status(self) -> dict[str, Any]:
        reading = self.read()
        return {"streams": dict(self.stream_state), "how": reading.how, "ages": reading.ages}

    def close(self) -> None:
        self._stop.set()
        for ws in list(self._sockets.values()):
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass
        if self._pool is not None:
            self._pool.shutdown(wait=False)
