"""Authenticated Polymarket US API calls (api.polymarket.us), used only in live mode.

Orders go through the v2 endpoint, whose prices are explicitly Yes-book
prices and whose side is BID (buy Yes) or ASK (sell Yes, i.e. buy No):
- POST /v2/orders  {marketSlug, side, price: {value, currency}, quantity,
  time_in_force}  + optional Idempotency-Key header -> {id, executions, pending}
- GET  /v2/order/{id} -> {order: {state, cumQuantity, leavesQuantity,
  avgPx (Yes price), commissionNotionalTotalCollected, ...}}
Down (buy No) uses v1: POST /v1/orders {marketSlug, intent:
ORDER_INTENT_BUY_SHORT, type: ORDER_TYPE_LIMIT, price, quantity, tif:
TIME_IN_FORCE_IMMEDIATE_OR_CANCEL, ...} (see create_buy_no_ioc).
Account:
- GET  /v1/account/balances -> {balances: [{currentBalance, buyingPower, currency, ...}]}
- GET  /v1/portfolio/positions -> {positions: {<slug>: {netPositionDecimal, cost, ...}}}
- POST /v1/orders/open/cancel {slugs: [...]} -> {canceledOrderIds}

Every order is a limit order at the quoted price with time in force
IMMEDIATE_OR_CANCEL: it fills at that price or better right away, or not at
all, and never rests on the book.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pmus.auth import Signer
from pmus.gateway import _px
from pmus.http import Client, HttpError

API = "https://api.polymarket.us"

TERMINAL_STATES = {
    "ORDER_STATE_FILLED", "ORDER_STATE_CANCELED", "ORDER_STATE_REJECTED",
    "ORDER_STATE_EXPIRED", "ORDER_STATE_REPLACED",
}


@dataclass(frozen=True)
class Balance:
    current: float | None
    buying_power: float | None
    currency: str


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def format_price(price: float, tick: float = 0.01) -> str:
    steps = round(price / tick)
    decimals = max(0, len(f"{tick:.10f}".rstrip("0").split(".")[1]))
    return f"{steps * tick:.{decimals}f}"


def format_qty(qty: float) -> str:
    text = f"{qty:.2f}".rstrip("0").rstrip(".")
    return text or "0"


class Exchange:
    def __init__(self, http: Client, signer: Signer, base: str = API) -> None:
        self.http = http
        self.signer = signer
        self.base = base
        self.last_server_time: float | None = None

    def _call(self, method: str, path: str, payload: Any = None,
              extra_headers: dict[str, str] | None = None) -> Any:
        headers = self.signer.headers(method, path)
        headers.update(extra_headers or {})
        resp = self.http.call(method, self.base + path, headers=headers, payload=payload)
        server = resp.server_time()
        if server is not None:
            self.last_server_time = server
        if not resp.ok:
            detail = resp.body.get("message") if isinstance(resp.body, dict) else resp.body
            raise HttpError(f"{method} {path}: HTTP {resp.status} {detail}", resp.status, resp.body)
        return resp.body

    def balance(self) -> Balance:
        body = self._call("GET", "/v1/account/balances") or {}
        rows = body.get("balances") or []
        usd = next((r for r in rows if str(r.get("currency", "")).upper() == "USD"), rows[0] if rows else {})
        return Balance(_num(usd.get("currentBalance")), _num(usd.get("buyingPower")),
                       str(usd.get("currency") or "USD"))

    def positions(self) -> dict[str, dict[str, Any]]:
        body = self._call("GET", "/v1/portfolio/positions") or {}
        return dict(body.get("positions") or {})

    def net_position(self, market_slug: str) -> float:
        return position_qty(self.positions().get(market_slug) or {})

    def create_ioc(self, market_slug: str, book_side: str, yes_price: float, quantity: float,
                   idempotency_key: str, tick: float = 0.01) -> dict[str, Any]:
        if book_side not in ("BID", "ASK"):
            raise ValueError(f"bad book side {book_side!r}")
        payload = {
            "marketSlug": market_slug,
            "side": book_side,
            "price": {"value": format_price(yes_price, tick), "currency": "USD"},
            "quantity": format_qty(quantity),
            "time_in_force": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
        }
        return self._call("POST", "/v2/orders", payload, {"Idempotency-Key": idempotency_key}) or {}

    def create_buy_no_ioc(self, market_slug: str, no_price: float, quantity: float,
                          tick: float = 0.01) -> dict[str, Any]:
        """Buy No (Down) with the v1 order intent ORDER_INTENT_BUY_SHORT.

        Polymarket US doesn't fill a v2 ASK that would open a No position
        (three live tries on 2026-12-08 were accepted but filled nothing), so
        Down uses the explicit "buy No" intent. The docs don't say whether
        this order's price is the No price or the Yes price, so the No price
        is sent: the bot only buys at 50-95c, and read as a Yes price that
        limit would mean a No price of at most 50c, i.e. never more than the
        bot decided to pay. The fill is then checked against the account's
        position (side and cost basis) before it's trusted.
        """
        payload = {
            "marketSlug": market_slug,
            "intent": "ORDER_INTENT_BUY_SHORT",
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": format_price(no_price, tick), "currency": "USD"},
            "quantity": float(format_qty(quantity)),
            "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
            "synchronousExecution": True,
        }
        return self._call("POST", "/v1/orders", payload) or {}

    def order(self, order_id: str) -> dict[str, Any]:
        """An order by id: v2 first, then v1 (orders placed with v1 intents)."""
        try:
            body = self._call("GET", f"/v2/order/{order_id}") or {}
            found = body.get("order") or {}
            if found:
                return found
        except HttpError as exc:
            if exc.status not in (400, 404):
                raise
        body = self._call("GET", f"/v1/order/{order_id}") or {}
        return body.get("order") or {}

    def position(self, market_slug: str) -> dict[str, Any]:
        return self.positions().get(market_slug) or {}

    def cancel_all(self, slugs: list[str] | None = None) -> list[str]:
        body = self._call("POST", "/v1/orders/open/cancel", {"slugs": slugs or []}) or {}
        return list(body.get("canceledOrderIds") or [])


def position_cost(pos: dict[str, Any]) -> float | None:
    """Total cost basis of a position in USD (its ``cost`` amount)."""
    return _px(pos.get("cost"))


def position_qty(pos: dict[str, Any]) -> float:
    value = _num(pos.get("netPositionDecimal"))
    if value is None:
        value = _num(pos.get("netPosition")) or 0.0
    return value


def order_fill(order: dict[str, Any]) -> tuple[float, float | None, float]:
    """(filled contracts, average Yes price, fees in USD) from a v2 order."""
    filled = _num(order.get("cumQuantity")) or 0.0
    avg = _px(order.get("avgPx"))
    if avg is not None and avg <= 0:
        avg = None
    fee = _px(order.get("commissionNotionalTotalCollected")) or 0.0
    return filled, avg, fee
