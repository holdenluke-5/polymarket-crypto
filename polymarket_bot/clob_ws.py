"""Live order books from the Polymarket CLOB market WebSocket (paper only).

Before this module the paper loop asked the CLOB REST ``/book`` endpoint for
both outcome tokens on every 3-second tick, so the prices it saw were up to a
tick old. The market channel pushes every change instead:

* subscribe: ``{"assets_ids": [...], "type": "market"}`` →
  a ``book`` event per token (full ``bids``/``asks`` levels), then
* ``price_change`` events: ``price_changes[]`` entries with ``asset_id``,
  ``price``, ``size`` (the new total at that price; ``"0"`` removes the
  level) and ``side`` (``BUY`` = bid, ``SELL`` = ask);
* keepalive: the plain text ``PING`` every 10 s, answered by ``PONG``.

(docs.polymarket.com/api-reference/wss/market.md, read 2026-11-23.)

Safety, because a wrong book means a wrong trade decision:

* :meth:`ClobBookFeed.top` returns None — and the caller falls back to REST —
  unless the socket is connected, that token's full ``book`` arrived on THIS
  connection, and some frame (data or PONG) arrived in the last
  ``stale_after_s`` seconds.
* The stream has no sequence numbers, so a dropped frame would silently skew
  the book. The paper loop compares one token's WebSocket book with REST every
  ``VERIFY_EVERY_TICKS`` ticks; a mismatch calls :meth:`invalidate`, which
  reconnects for a fresh full book (REST is used meanwhile).
* The token set changes every window; the feed reconnects with the new set
  rather than adding tokens to an open connection, so every token always
  starts from a full ``book`` dump.
* Paper mode only: the live path keeps REST (``paper._book_top``).
"""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Iterable
from typing import Any

import structlog

log = structlog.get_logger()

DEFAULT_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
PING_INTERVAL_S = 10.0
STALE_AFTER_S = 30.0
VERIFY_EVERY_TICKS = 20  # ~1 minute at the 3 s tick


class ClobBookFeed:
    def __init__(
        self,
        url: str = DEFAULT_URL,
        stale_after_s: float = STALE_AFTER_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._url = url
        self._stale_after_s = stale_after_s
        self._clock = clock
        self._wanted: dict[str, frozenset[str]] = {}
        self._subscribed: frozenset[str] = frozenset()
        self._books: dict[str, dict[str, dict[float, float]]] = {}
        self._last_frame: float | None = None
        self._connected = False
        self._stopped = False
        self._reconnect = False
        self.stats = {"frames": 0, "books": 0, "changes": 0, "reconnects": 0, "mismatches": 0}

    # ------------------------------------------------------------------
    # What the trading tick uses
    # ------------------------------------------------------------------

    def want(self, slot: str, token_ids: Iterable[str]) -> None:
        """Tokens one caller needs (``slot`` = "main", "m15", ...)."""
        self._wanted[slot] = frozenset(t for t in token_ids if t)

    def wanted(self) -> frozenset[str]:
        out: set[str] = set()
        for tokens in self._wanted.values():
            out |= tokens
        return frozenset(out)

    def is_fresh(self) -> bool:
        if not self._connected or self._last_frame is None:
            return False
        return self._clock() - self._last_frame <= self._stale_after_s

    def top(self, token_id: str) -> tuple[float | None, float | None, float | None, float | None] | None:
        """(best_bid, bid_size, best_ask, ask_size), or None when not trustworthy."""
        if not token_id or not self.is_fresh() or token_id not in self._subscribed:
            return None
        book = self._books.get(token_id)
        if book is None:
            return None
        bids = {p: s for p, s in book["bids"].items() if s > 0}
        asks = {p: s for p, s in book["asks"].items() if s > 0}
        best_bid = max(bids) if bids else None
        best_ask = min(asks) if asks else None
        return (
            best_bid,
            bids[best_bid] if best_bid is not None else None,
            best_ask,
            asks[best_ask] if best_ask is not None else None,
        )

    def invalidate(self, token_id: str, reason: str) -> None:
        """Distrust this token's book and reconnect for a fresh full dump."""
        self._books.pop(token_id, None)
        self.stats["mismatches"] += 1
        self._reconnect = True
        log.warning("clob_ws.book_invalidated", token_id=token_id[:16], reason=reason)

    def stop(self) -> None:
        self._stopped = True

    # ------------------------------------------------------------------
    # Frame handling (pure; unit-testable without a socket)
    # ------------------------------------------------------------------

    def handle_message(self, raw: str | bytes | Any) -> int:
        """Absorb one frame; returns the number of book updates applied."""
        self._last_frame = self._clock()
        self.stats["frames"] += 1
        if isinstance(raw, (str, bytes)):
            text = raw.decode() if isinstance(raw, bytes) else raw
            text = text.strip()
            if not text.startswith(("{", "[")):
                return 0  # PONG
            try:
                message = json.loads(text)
            except json.JSONDecodeError:
                return 0
        else:
            message = raw
        events = message if isinstance(message, list) else [message]
        applied = 0
        for event in events:
            if isinstance(event, dict):
                applied += self._apply(event)
        return applied

    def _apply(self, event: dict[str, Any]) -> int:
        kind = event.get("event_type")
        if kind == "book":
            asset = str(event.get("asset_id") or "")
            if asset not in self._subscribed:
                return 0
            self._books[asset] = {
                "bids": _levels(event.get("bids")),
                "asks": _levels(event.get("asks")),
            }
            self.stats["books"] += 1
            return 1
        if kind == "price_change":
            applied = 0
            for change in event.get("price_changes") or []:
                if not isinstance(change, dict):
                    continue
                asset = str(change.get("asset_id") or "")
                book = self._books.get(asset)
                if book is None:
                    continue  # no full book yet: a change can't be placed
                side = str(change.get("side") or "").upper()
                levels = book["bids"] if side == "BUY" else book["asks"] if side == "SELL" else None
                price, size = _num(change.get("price")), _num(change.get("size"))
                if levels is None or price is None or size is None:
                    continue
                if size <= 0:
                    levels.pop(price, None)
                else:
                    levels[price] = size
                applied += 1
            self.stats["changes"] += applied
            return applied
        return 0  # tick_size_change, last_trade_price, ...: not needed

    # ------------------------------------------------------------------
    # Connection loop
    # ------------------------------------------------------------------

    async def run(self) -> None:
        try:
            import websockets
        except Exception as exc:  # noqa: BLE001 — no silent failures
            log.error("clob_ws.unavailable", error=f"{type(exc).__name__}: {exc}")
            return

        backoff = 1.0
        while not self._stopped:
            tokens = self.wanted()
            if not tokens:
                await asyncio.sleep(0.5)
                continue
            try:
                async with self._connect(websockets) as ws:
                    self._subscribed = tokens
                    self._books = {}
                    self._reconnect = False
                    await ws.send(json.dumps({"assets_ids": sorted(tokens), "type": "market"}))
                    self._connected = True
                    self._last_frame = self._clock()
                    backoff = 1.0
                    last_ping = self._clock()
                    while not self._stopped and not self._reconnect:
                        if self.wanted() != self._subscribed:
                            break  # new window: reconnect with the new tokens
                        try:
                            frame = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            pass
                        else:
                            self.handle_message(frame)
                        if self._clock() - last_ping >= PING_INTERVAL_S:
                            await ws.send("PING")
                            last_ping = self._clock()
                        if not self.is_fresh():
                            raise ConnectionError("no frames (not even PONG) for 30s")
                self.stats["reconnects"] += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — reconnect on any socket error
                log.warning(
                    "clob_ws.disconnected", error=f"{type(exc).__name__}: {exc}",
                    retry_in_s=backoff,
                )
                self._connected = False
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)
            finally:
                self._connected = False
        self._connected = False

    def _connect(self, websockets_module: Any) -> Any:
        # Same browser-like headers as the settlement price socket
        # (connectors/chainlink_settlement.py), which Cloudflare lets through.
        from polymarket_exec.connectors.chainlink_settlement import CHROME_UA, WS_ORIGIN

        headers = {"Origin": WS_ORIGIN, "User-Agent": CHROME_UA}
        try:
            return websockets_module.connect(
                self._url, additional_headers=headers, open_timeout=10
            )
        except TypeError:  # websockets < 14
            return websockets_module.connect(self._url, extra_headers=headers, open_timeout=10)


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _levels(raw: Any) -> dict[float, float]:
    out: dict[float, float] = {}
    for level in raw if isinstance(raw, list) else []:
        if not isinstance(level, dict):
            continue
        price, size = _num(level.get("price")), _num(level.get("size"))
        if price is not None and size is not None and size > 0:
            out[price] = size
    return out


def books_agree(ws_top: tuple[Any, Any, Any, Any], rest_bid: float | None, rest_ask: float | None) -> bool:
    """Same best bid and best ask (to the cent) as the REST book."""
    def same(a: float | None, b: float | None) -> bool:
        if a is None or b is None:
            return a is None and b is None
        return abs(a - b) < 0.005

    return same(ws_top[0], rest_bid) and same(ws_top[2], rest_ask)
