"""Kalshi: public order books and (strategy 24 live only) the trading API.

Added at the owner's request (2026-12-15) for strategy 24, the cross-exchange
pair (Up on one exchange, Down on the other). Kalshi is a CFTC-regulated US
exchange; this is its official API, nothing routes around any restriction.

Public, no account needed (docs.kalshi.com):
- GET /markets?series_ticker=KXBTC15M&status=open -> {markets: [...]}
- GET /markets/{ticker}/orderbook -> {orderbook_fp: {yes_dollars: [[price, qty]],
  no_dollars: [[price, qty]]}}: bids only. A No bid at q is a Yes ask at 1 - q.
- GET /markets/{ticker} -> {market: {result: "yes"/"no", ...}}

Signed (live only):
- headers KALSHI-ACCESS-KEY (key ID), KALSHI-ACCESS-TIMESTAMP (ms) and
  KALSHI-ACCESS-SIGNATURE = base64 signature of timestamp + METHOD + path
  (path with the /trade-api/v2 prefix, no query string). RSA keys sign with
  RSA-PSS SHA-256 (MGF1 SHA-256, salt = digest length); Ed25519 keys sign the
  bytes directly.
- POST /portfolio/events/orders (create order V2): {ticker, side: bid|ask,
  count, price, time_in_force, self_trade_prevention_type, client_order_id,
  reduce_only}. ``side`` is on the Yes book: bid = buy Yes, ask = sell Yes
  (= buy No at 1 - price). Immediate-or-cancel replies say at once how much
  filled (fill_count, remaining_count, average_fill_price, average_fee_paid),
  so nothing is polled.
- GET /portfolio/positions?ticker=... -> {market_positions: [{position_fp
  (+ Yes / - No), market_exposure_dollars, fees_paid_dollars, ...}]}
- GET /portfolio/balance -> {balance (cents) / balance_dollars}
"""

from __future__ import annotations

import base64
import math
import time
import uuid
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any

from pmus.http import Client, HttpError

API_HOST = "https://api.elections.kalshi.com"
API_PREFIX = "/trade-api/v2"
API = API_HOST + API_PREFIX
SERIES_15M = "KXBTC15M"
TAKER_RATE = 0.07


class KalshiAuthError(Exception):
    pass


def fee_usd(contracts: float, price: float, rate: float = TAKER_RATE) -> float:
    """Kalshi's taker fee: rate x C x P x (1 - P), rounded up to the next cent."""
    exact = Decimal(str(rate)) * Decimal(str(contracts)) * Decimal(str(price)) * (1 - Decimal(str(price)))
    return float(exact.quantize(Decimal("0.01"), rounding=ROUND_CEILING))


def _num(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _dollars(d: dict[str, Any], name: str) -> float | None:
    """``<name>_dollars`` ("0.5600"), else the older cents field ``<name>``."""
    v = _num(d.get(f"{name}_dollars"))
    if v is not None:
        return v
    c = _num(d.get(name))
    return None if c is None else c / 100.0


# -- order book -------------------------------------------------------------------
@dataclass(frozen=True)
class Book:
    """Best prices and sizes of one market, in Up/Down terms (Up = Yes)."""
    ref: str                       # Polymarket US market slug or Kalshi ticker
    up_ask: float | None
    up_ask_qty: float
    down_ask: float | None
    down_ask_qty: float
    up_bid: float | None
    up_bid_qty: float
    down_bid: float | None
    down_bid_qty: float
    read_at: float

    def ask(self, side: str) -> tuple[float | None, float]:
        return (self.up_ask, self.up_ask_qty) if side == "Up" else (self.down_ask, self.down_ask_qty)

    def bid(self, side: str) -> tuple[float | None, float]:
        return (self.up_bid, self.up_bid_qty) if side == "Up" else (self.down_bid, self.down_bid_qty)


def _levels(raw: Any, cents: bool) -> list[tuple[float, float]]:
    out = []
    for lvl in raw or []:
        if not isinstance(lvl, (list, tuple)) or len(lvl) < 2:
            continue
        p, q = _num(lvl[0]), _num(lvl[1])
        if p is None or q is None or q <= 0:
            continue
        p = p / 100.0 if cents else p
        if 0.0 < p < 1.0:
            out.append((round(p, 4), q))
    return out


def _best(levels: list[tuple[float, float]]) -> tuple[float | None, float]:
    """The highest bid and the size at it (sort order isn't promised, so look)."""
    if not levels:
        return None, 0.0
    top = max(p for p, _ in levels)
    return top, sum(q for p, q in levels if abs(p - top) < 1e-9)


def parse_orderbook(payload: Any, ticker: str, now: float) -> Book | None:
    if not isinstance(payload, dict):
        return None
    fp = payload.get("orderbook_fp")
    if isinstance(fp, dict):
        yes, no = _levels(fp.get("yes_dollars"), False), _levels(fp.get("no_dollars"), False)
    else:
        ob = payload.get("orderbook")
        if not isinstance(ob, dict):
            return None
        if "yes_dollars" in ob or "no_dollars" in ob:
            yes, no = _levels(ob.get("yes_dollars"), False), _levels(ob.get("no_dollars"), False)
        else:
            yes, no = _levels(ob.get("yes"), True), _levels(ob.get("no"), True)
    yes_bid, yes_bid_qty = _best(yes)
    no_bid, no_bid_qty = _best(no)
    return Book(
        ref=ticker,
        up_ask=None if no_bid is None else round(1.0 - no_bid, 4), up_ask_qty=no_bid_qty,
        down_ask=None if yes_bid is None else round(1.0 - yes_bid, 4), down_ask_qty=yes_bid_qty,
        up_bid=yes_bid, up_bid_qty=yes_bid_qty,
        down_bid=no_bid, down_bid_qty=no_bid_qty,
        read_at=now,
    )


class PublicKalshi:
    """Read-only market data (no account)."""

    def __init__(self, http: Client, base: str = API, clock_fn=time.time) -> None:
        self.http = http
        self.base = base
        self._now = clock_fn
        self._tickers: dict[int, str] = {}
        self._tickers_at = -1e18
        self.last_error: str | None = None

    def ticker_for_close(self, close_ts: int) -> str | None:
        """The open KXBTC15M market closing at ``close_ts`` (looked up every 10 s at most)."""
        if close_ts in self._tickers:
            return self._tickers[close_ts]
        now = self._now()
        if now - self._tickers_at < 10:
            return None
        self._tickers_at = now
        payload = self.http.get_json(f"{self.base}/markets?series_ticker={SERIES_15M}&status=open&limit=20")
        from datetime import datetime

        for m in (payload or {}).get("markets") or []:
            if not isinstance(m, dict):
                continue
            try:
                ts = datetime.fromisoformat(str(m.get("close_time")).replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            if m.get("ticker"):
                self._tickers[int(round(ts))] = str(m["ticker"])
        for k in [k for k in self._tickers if k < now - 7200]:
            self._tickers.pop(k, None)
        return self._tickers.get(close_ts)

    def book(self, ticker: str) -> Book | None:
        now = self._now()
        payload = self.http.get_json(f"{self.base}/markets/{ticker}/orderbook?depth=10")
        return parse_orderbook(payload, ticker, now)

    def market(self, ticker: str) -> dict[str, Any]:
        payload = self.http.get_json(f"{self.base}/markets/{ticker}")
        return dict((payload or {}).get("market") or {})

    def outcome(self, ticker: str) -> str | None:
        res = str(self.market(ticker).get("result") or "").lower()
        return {"yes": "Up", "no": "Down"}.get(res)


# -- signing ------------------------------------------------------------------------
class KalshiSigner:
    """Signs requests with the owner's Kalshi key (RSA or Ed25519, PEM file)."""

    def __init__(self, key_id: str, private_key_pem: bytes, clock_fn=time.time) -> None:
        if not key_id or not private_key_pem:
            raise KalshiAuthError("Kalshi key ID and private key file are both required.")
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise KalshiAuthError("The 'cryptography' package is missing; re-run the installer.") from exc
        try:
            key = serialization.load_pem_private_key(private_key_pem, password=None)
        except (ValueError, TypeError) as exc:
            raise KalshiAuthError("The Kalshi private key file couldn't be read as a PEM key. "
                                  "Use the .key file Kalshi gave you when you made the API key.") from exc
        if isinstance(key, rsa.RSAPrivateKey):
            self.kind = "rsa"
        elif isinstance(key, ed25519.Ed25519PrivateKey):
            self.kind = "ed25519"
        else:
            raise KalshiAuthError("The Kalshi key must be an RSA or Ed25519 key.")
        self._key = key
        self.key_id = key_id.strip()
        self._now = clock_fn

    @classmethod
    def from_file(cls, key_id: str, path: str, clock_fn=time.time) -> "KalshiSigner":
        p = Path(path.strip().strip('"')).expanduser()
        if not p.is_file():
            raise KalshiAuthError(f"The Kalshi private key file wasn't found at {p}.")
        return cls(key_id, p.read_bytes(), clock_fn)

    def __repr__(self) -> str:  # never show key material
        return "KalshiSigner(key_id=***)"

    def sign(self, message: bytes) -> bytes:
        if self.kind == "ed25519":
            return self._key.sign(message)
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        return self._key.sign(message, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                   salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())

    def headers(self, method: str, path: str) -> dict[str, str]:
        path = path.split("?", 1)[0]
        ts = str(int(self._now() * 1000))
        sig = base64.b64encode(self.sign(f"{ts}{method.upper()}{path}".encode("utf-8"))).decode("ascii")
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": sig}


# -- trading --------------------------------------------------------------------------
def _price_str(p: float) -> str:
    return f"{round(p, 4):.4f}"


class KalshiExchange:
    """The owner's Kalshi account. Every order is immediate-or-cancel."""

    def __init__(self, http: Client, signer: KalshiSigner, host: str = API_HOST) -> None:
        self.http = http
        self.signer = signer
        self.host = host
        self.last_server_time: float | None = None

    def _call(self, method: str, path: str, payload: Any = None) -> Any:
        full = API_PREFIX + path
        resp = self.http.call(method, self.host + full, headers=self.signer.headers(method, full),
                              payload=payload)
        server = resp.server_time()
        if server is not None:
            self.last_server_time = server
        if not resp.ok:
            detail = resp.body.get("error") or resp.body.get("message") if isinstance(resp.body, dict) \
                else resp.body
            raise HttpError(f"Kalshi {method} {path}: HTTP {resp.status} {detail}", resp.status, resp.body)
        return resp.body

    def balance_usd(self) -> float | None:
        body = self._call("GET", "/portfolio/balance") or {}
        return _dollars(body, "balance")

    def position(self, ticker: str) -> tuple[float, float | None]:
        """(contracts: + Yes / - No, cost of the position in USD) in one market."""
        body = self._call("GET", f"/portfolio/positions?ticker={ticker}") or {}
        for p in body.get("market_positions") or []:
            if isinstance(p, dict) and str(p.get("ticker")) == ticker:
                qty = _num(p.get("position_fp"))
                if qty is None:
                    qty = _num(p.get("position")) or 0.0
                return qty, _dollars(p, "market_exposure")
        return 0.0, None

    def order_ioc(self, ticker: str, book_side: str, yes_price: float, count: float, *,
                  reduce_only: bool = False) -> dict[str, Any]:
        """One immediate-or-cancel order on the Yes book (bid = buy Yes, ask = sell Yes)."""
        if book_side not in ("bid", "ask"):
            raise ValueError(f"bad book side {book_side!r}")
        if not 0.0 < yes_price < 1.0:
            raise ValueError(f"price {yes_price} outside (0, 1)")
        payload: dict[str, Any] = {
            "ticker": ticker,
            "side": book_side,
            "count": f"{float(count):.2f}",
            "price": _price_str(yes_price),
            "time_in_force": "immediate_or_cancel",
            "self_trade_prevention_type": "taker_at_cross",
            "client_order_id": str(uuid.uuid4()),
        }
        if reduce_only:
            payload["reduce_only"] = True
        return self._call("POST", "/portfolio/events/orders", payload) or {}


def ioc_result(reply: dict[str, Any]) -> tuple[float, float | None, float | None, str]:
    """(filled, average Yes price, fee per contract, order id) from a V2 create reply."""
    body = reply.get("order") if isinstance(reply.get("order"), dict) else reply
    filled = _num(body.get("fill_count_fp"))
    if filled is None:
        filled = _num(body.get("fill_count")) or 0.0
    avg = _num(body.get("average_fill_price"))
    if avg is None:
        avg = _num(body.get("average_fill_price_dollars"))
    if avg is not None and avg > 1.0:   # cents
        avg = avg / 100.0
    fee = _num(body.get("average_fee_paid"))
    if fee is None:
        fee = _num(body.get("average_fee_paid_dollars"))
    return filled, avg, fee, str(body.get("order_id") or "")
