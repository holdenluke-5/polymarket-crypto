"""Authenticated Polymarket US API calls (api.polymarket.us), used only in live mode.

Orders go through v1 with an explicit intent and marked as placed by a
trading system (manualOrderIndicator AUTOMATIC):
- POST /v1/orders {marketSlug, intent: ORDER_INTENT_BUY_LONG (Up) or
  ORDER_INTENT_BUY_SHORT (Down), type: ORDER_TYPE_LIMIT, price, quantity,
  tif: TIME_IN_FORCE_IMMEDIATE_OR_CANCEL, manualOrderIndicator,
  synchronousExecution} -> {id, executions}
- GET  /v1/order/{id} -> {order: {state, cumQuantity, avgPx,
  commissionNotionalTotalCollected, commissionsBasisPoints, ...}}
Polymarket US charges API taker trades a 0.0695 fee coefficient (and, through
2026-12-31, rebates 70% of it); the coefficient is fixed when an order is
inserted. The first live fill (2026-12-08 7:35 PM MT, a v2 order, which has no
way to say it was automated) was charged the app rate (about 0.11).
The v2 endpoint stays as a fallback for Up if v1 refuses an order:
- POST /v2/orders  {marketSlug, side, price: {value, currency}, quantity,
  time_in_force}  + optional Idempotency-Key header -> {id, executions, pending}
- GET  /v2/order/{id} -> {order: {state, cumQuantity, leavesQuantity,
  avgPx (Yes price), commissionNotionalTotalCollected, ...}}
Account:
- GET  /v1/account/balances -> {balances: [{currentBalance, buyingPower, currency, ...}]}
- GET  /v1/portfolio/positions -> {positions: {<slug>: {netPositionDecimal, cost, ...}}}
- POST /v1/orders/open/cancel {slugs: [...]} -> {canceledOrderIds}
- POST /v1/order/{id}/cancel {marketSlug} -> {} (one order)

Taker orders are limit orders with time in force IMMEDIATE_OR_CANCEL: they
fill at that price or better right away, or not at all. Resting orders (the
"hybrid" entry, off unless PMUS_ENTRY=hybrid) are GOOD_TILL_DATE limit buys
with ``participateDontInitiate`` (the exchange rejects them rather than let
them take liquidity, so they can only ever be makers, which pay no fee), set
to expire on their own a minute before the window ends even if the bot dies.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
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

    def create_v1_ioc(self, market_slug: str, intent: str, price: float, quantity: float,
                      tick: float = 0.01) -> dict[str, Any]:
        """One immediate-or-cancel v1 limit BUY with an explicit intent."""
        if intent not in ("ORDER_INTENT_BUY_LONG", "ORDER_INTENT_BUY_SHORT"):
            raise ValueError(f"bad intent {intent!r}")
        return self._v1_ioc(market_slug, intent, price, quantity, tick)

    def create_v1_sell_ioc(self, market_slug: str, intent: str, price: float, quantity: float,
                           tick: float = 0.01) -> dict[str, Any]:
        """One immediate-or-cancel v1 limit SELL of a held position. Used only
        by strategy 24 to sell a side that found no partner (xpair.py)."""
        if intent not in ("ORDER_INTENT_SELL_LONG", "ORDER_INTENT_SELL_SHORT"):
            raise ValueError(f"bad intent {intent!r}")
        return self._v1_ioc(market_slug, intent, price, quantity, tick)

    def _v1_ioc(self, market_slug: str, intent: str, price: float, quantity: float,
                tick: float = 0.01) -> dict[str, Any]:
        payload = {
            "marketSlug": market_slug,
            "intent": intent,
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": format_price(price, tick), "currency": "USD"},
            "quantity": float(format_qty(quantity)),
            "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
            "synchronousExecution": True,
        }
        return self._call("POST", "/v1/orders", payload) or {}

    def create_v1_resting(self, market_slug: str, intent: str, price: float, quantity: float,
                          expires_at: float, tick: float = 0.01) -> dict[str, Any]:
        """One resting v1 limit BUY that can only ever be a maker.

        GOOD_TILL_DATE until ``expires_at`` (so it cancels itself even if the
        bot stops), ``participateDontInitiate`` ("order must rest on the book
        prior to matching (maker only)": rejected if it would match at once).
        ``price`` is on the Yes book, like every Polymarket US order price.
        """
        if intent not in ("ORDER_INTENT_BUY_LONG", "ORDER_INTENT_BUY_SHORT"):
            raise ValueError(f"bad intent {intent!r}")
        payload = {
            "marketSlug": market_slug,
            "intent": intent,
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": format_price(price, tick), "currency": "USD"},
            "quantity": float(format_qty(quantity)),
            "tif": "TIME_IN_FORCE_GOOD_TILL_DATE",
            "goodTillTime": rfc3339(expires_at),
            "participateDontInitiate": True,
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        }
        return self._call("POST", "/v1/orders", payload) or {}

    def post_buy_yes(self, market_slug: str, yes_price: float, quantity: float, expires_at: float,
                     tick: float = 0.01) -> dict[str, Any]:
        """Rest a buy of Yes (Up) at ``yes_price``."""
        return self.create_v1_resting(market_slug, "ORDER_INTENT_BUY_LONG", yes_price, quantity, expires_at, tick)

    def post_buy_no(self, market_slug: str, no_price: float, quantity: float, expires_at: float,
                    tick: float = 0.01) -> dict[str, Any]:
        """Rest a buy of No (Down) paying at most ``no_price``: on the Yes book
        that's a price of ``1 - no_price`` (see create_buy_no_ioc)."""
        return self.create_v1_resting(market_slug, "ORDER_INTENT_BUY_SHORT", round(1.0 - float(no_price), 6),
                                      quantity, expires_at, tick)

    def cancel_order(self, order_id: str, market_slug: str) -> None:
        """Cancel one order (POST /v1/order/{id}/cancel)."""
        self._call("POST", f"/v1/order/{order_id}/cancel", {"marketSlug": market_slug})

    def create_buy_yes_ioc(self, market_slug: str, yes_price: float, quantity: float,
                           tick: float = 0.01) -> dict[str, Any]:
        """Buy Yes (Up) with ORDER_INTENT_BUY_LONG at the Yes price."""
        return self.create_v1_ioc(market_slug, "ORDER_INTENT_BUY_LONG", yes_price, quantity, tick)

    def create_buy_no_ioc(self, market_slug: str, no_price: float, quantity: float,
                          tick: float = 0.01) -> dict[str, Any]:
        """Buy No (Down) with the v1 order intent ORDER_INTENT_BUY_SHORT.

        Polymarket US: "when you place an order, the price always refers to
        the YES side. If you want to buy NO at $0.40, you're really selling
        YES at $0.60" (docs.polymarket.us/concepts/orders). So the limit for
        paying at most ``no_price`` for No is a Yes price of ``1 - no_price``.
        Until 2026-12-08 the No price itself was sent, which asked to sell Yes
        at no less than the No price: never more than the bot meant to pay,
        but it never filled (0 of 6 live Down orders). The fill is still
        checked against the account's position (side and cost) before it's
        trusted.
        """
        yes_price = round(1.0 - float(no_price), 6)
        return self.create_v1_ioc(market_slug, "ORDER_INTENT_BUY_SHORT", yes_price, quantity, tick)

    def create_sell_yes_ioc(self, market_slug: str, yes_floor: float, quantity: float,
                            tick: float = 0.01) -> dict[str, Any]:
        """Sell held Yes (Up) for no less than ``yes_floor`` (ORDER_INTENT_SELL_LONG)."""
        return self.create_v1_sell_ioc(market_slug, "ORDER_INTENT_SELL_LONG", yes_floor, quantity, tick)

    def create_sell_no_ioc(self, market_slug: str, no_floor: float, quantity: float,
                           tick: float = 0.01) -> dict[str, Any]:
        """Sell held No (Down) for no less than ``no_floor`` (ORDER_INTENT_SELL_SHORT).
        Prices are on the Yes book, as for buying No: getting at least q for No
        is buying Yes back at no more than 1 - q."""
        return self.create_v1_sell_ioc(market_slug, "ORDER_INTENT_SELL_SHORT", round(1.0 - float(no_floor), 6),
                                  quantity, tick)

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


def rfc3339(ts: float) -> str:
    """A UTC time as RFC 3339 (the JSON form of a protobuf Timestamp)."""
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def position_cost(pos: dict[str, Any]) -> float | None:
    """Total cost basis of a position in USD (its ``cost`` amount)."""
    return _px(pos.get("cost"))


def position_qty(pos: dict[str, Any]) -> float:
    value = _num(pos.get("netPositionDecimal"))
    if value is None:
        value = _num(pos.get("netPosition")) or 0.0
    return value


def fee_bps(order: dict[str, Any]) -> str | None:
    """The commission rate the exchange recorded on an order, as it wrote it."""
    value = order.get("commissionsBasisPoints")
    return None if value in (None, "") else str(value)


def order_fill(order: dict[str, Any]) -> tuple[float, float | None, float]:
    """(filled contracts, average price, fees in USD) from a v1 or v2 order."""
    filled = _num(order.get("cumQuantity")) or 0.0
    avg = _px(order.get("avgPx"))
    if avg is not None and avg <= 0:
        avg = None
    fee = _px(order.get("commissionNotionalTotalCollected")) or 0.0
    return filled, avg, fee
