"""Strategy, risk limits, signing, the exchange client and both executors."""
from __future__ import annotations

import base64
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from conftest import TEST_KEY_ID, TEST_SECRET, TEST_SEED, settings
from pmus import auth, exchange, strategy
from pmus.executor import DryRunExecutor, LiveExecutor, SafetyStop
from pmus.gateway import Market, Quote
from pmus.http import Response
from pmus.risk import Risk

START = 1796714100
MARKET = Market("btc-updown-5m-2026-12-08-0715z", "cpc-btc-updown-5m-2026-12-08-0715z",
                "MARKET_STATUS_OPEN", START, START + 300, 47469.66, None, None, 0.11, 0.01, 0.01, "BRTI")


def quote(bid: float | None, ask: float | None, state: str = "MARKET_STATE_OPEN") -> Quote:
    return Quote(bid, ask, 100.0, 100.0, state, 0.0)


# ------------------------------------------------------------------ strategy

def test_buys_up_when_the_edge_after_fee_clears_4c() -> None:
    d = strategy.decide(up_chance=0.70, quote=quote(0.58, 0.60), tau=200, settings=settings(), shares=5)
    # fee 5 x 0.6 x 0.4 x 0.0695 = 0.0834 -> $0.08 -> 1.6c a contract; edge = 0.70 - 0.60 - 0.016
    assert d.action == "buy" and d.side == "Up" and d.book_side == "BID"
    assert d.yes_price == 0.60 and d.edge == pytest.approx(0.084)


def test_buys_down_by_selling_yes_at_the_bid() -> None:
    d = strategy.decide(up_chance=0.25, quote=quote(0.35, 0.37), tau=200, settings=settings(), shares=5)
    # Down costs 1 - 0.35 = 65c; chance 75%; fee 5*.65*.35*.0695 = .079 -> .08
    assert d.action == "buy" and d.side == "Down" and d.book_side == "ASK"
    assert d.price == pytest.approx(0.65) and d.yes_price == 0.35
    assert d.edge == pytest.approx(0.75 - 0.65 - 0.016)


def test_skips_small_edges_stale_edges_cheap_shares_and_late_windows() -> None:
    s = settings()
    assert strategy.decide(up_chance=0.63, quote=quote(0.58, 0.60), tau=200, settings=s, shares=5).action == "skip"
    huge = strategy.decide(up_chance=0.99, quote=quote(0.30, 0.40), tau=200, settings=s, shares=5)
    assert huge.action == "skip" and "too big" in huge.reason
    cheap = strategy.decide(up_chance=0.60, quote=quote(0.40, 0.45), tau=200, settings=s, shares=5)
    assert cheap.action == "skip" and "outside" in cheap.reason
    assert "left" in strategy.decide(up_chance=0.9, quote=quote(0.5, 0.6), tau=59, settings=s, shares=5).reason
    closed = strategy.decide(up_chance=0.9, quote=quote(0.5, 0.6, "MARKET_STATE_HALTED"), tau=200,
                             settings=s, shares=5)
    assert closed.action == "skip" and "not open" in closed.reason
    no_down = strategy.decide(up_chance=0.25, quote=quote(0.35, 0.37), tau=200,
                              settings=settings(allow_down=False), shares=5)
    assert no_down.side == "Up" and no_down.action == "skip"


def test_the_order_limit_allows_slippage_only_while_the_edge_still_clears() -> None:
    s = settings()
    # 70% at 60c: still +6.4c at 62c, so the limit is the full 2c above the quote.
    d = strategy.decide(up_chance=0.70, quote=quote(0.58, 0.60), tau=200, settings=s, shares=5)
    assert d.limit == pytest.approx(0.62) and d.yes_limit == pytest.approx(0.62)
    assert "limit 62¢" in d.reason
    # 66.5% at 60c clears by 0.9c; one cent more wouldn't: no slippage.
    d = strategy.decide(up_chance=0.665, quote=quote(0.58, 0.60), tau=200, settings=s, shares=5)
    assert d.action == "buy" and d.limit == pytest.approx(0.60)
    # Never above price_max, and none at all with slippage 0.
    assert strategy.limit_for(0.999, 0.94, 5, 0.0695, s) == pytest.approx(0.95)
    assert strategy.limit_for(0.70, 0.60, 5, 0.0695, settings(slippage=0.0)) == pytest.approx(0.60)
    # Down: the limit is on the No price; there's no Yes-book limit.
    d = strategy.decide(up_chance=0.25, quote=quote(0.35, 0.37), tau=200, settings=s, shares=5)
    assert d.side == "Down" and d.limit == pytest.approx(0.67) and d.yes_limit is None
    # Planning with a higher fee rate shrinks the room.
    assert strategy.limit_for(0.665, 0.60, 2, 0.11, s) == pytest.approx(0.60)


# ---------------------------------------------------------------------- risk

def test_size_respects_the_dollar_cap_and_minimum(ledger) -> None:
    r = Risk(settings(shares=10, max_trade_usd=5.0), ledger)
    assert r.size(0.60, 0.01) == 8          # 10 x 0.60 = $6 > $5 -> 8 contracts
    assert r.size(0.40, 0.01) == 10
    assert Risk(settings(max_trade_usd=0.5), ledger).size(0.9, 1.0) == 0


def _settled(ledger, n: int, pnl: float, start: int = START, mode: str = "dry_run") -> None:
    for i in range(n):
        tid = ledger.begin_trade(window_slug=f"w{start}-{i}-{pnl}", market_slug="m", window_start=start,
                                 window_end=start + 300, mode=mode, side="Up", book_side="BID",
                                 limit_price=0.6, yes_price=0.6, qty_requested=5, idempotency_key="k",
                                 opened_ts=start + i)
        ledger.update_trade(tid, status="settled", qty_filled=5, cost_usd=3.0, fee_usd=0.08,
                            pnl_usd=pnl, settled_ts=start + 300 + i)


def test_daily_loss_limit_halts_until_midnight(ledger) -> None:
    now = START + 1000
    r = Risk(settings(daily_loss_limit_usd=10, max_consecutive_losses=50), ledger, clock_fn=lambda: now)
    _settled(ledger, 3, -3.08)
    check = r.entry("dry_run", 0.6, 0.01)
    assert not check.ok and "past $10.00" in check.reason  # -9.24 - 3 - 0.08 < -10
    _settled(ledger, 1, -3.08, start=START + 1)
    assert not r.entry("dry_run", 0.6, 0.01).ok
    assert "daily loss limit" in (r.halted() or "")
    later = Risk(settings(), ledger, clock_fn=lambda: 1796774400.0 + 5)
    assert later.halted() is None  # new UTC day


def test_consecutive_losses_and_trade_count_halt(ledger) -> None:
    now = START + 2000
    _settled(ledger, 3, -0.5)
    r = Risk(settings(max_consecutive_losses=3), ledger, clock_fn=lambda: now)
    assert not r.entry("dry_run", 0.6, 0.01).ok and "3 losses in a row" in r.halted()
    r.resume()
    _settled(ledger, 1, +1.0, start=START + 5)
    r2 = Risk(settings(max_trades_per_day=4), ledger, clock_fn=lambda: now)
    assert not r2.entry("dry_run", 0.6, 0.01).ok


def test_open_stake_counts_against_the_daily_limit(ledger) -> None:
    now = START + 100
    tid = ledger.begin_trade(window_slug="prev", market_slug="m", window_start=START - 300,
                             window_end=START, mode="dry_run", side="Up", book_side="BID",
                             limit_price=0.6, yes_price=0.6, qty_requested=5, idempotency_key="k")
    ledger.update_trade(tid, status="open", qty_filled=5, cost_usd=4.5, fee_usd=0.08)
    r = Risk(settings(daily_loss_limit_usd=8), ledger, clock_fn=lambda: now)
    assert not r.entry("dry_run", 0.7, 0.01).ok  # -4.58 - 3.5 - fee < -8
    assert r.entry("dry_run", 0.5, 0.01).ok      # -4.58 - 2.5 - 0.09 > -8


def test_live_needs_buying_power_above_the_reserve(ledger) -> None:
    r = Risk(settings(min_cash_reserve_usd=20), ledger, clock_fn=lambda: START)
    assert not r.entry("live", 0.6, 0.01, buying_power=22.0).ok
    assert r.entry("live", 0.6, 0.01, buying_power=60.0).ok


def test_a_manual_halt_stays_until_resumed(ledger) -> None:
    r = Risk(settings(), ledger, clock_fn=lambda: START)
    r.halt("safety")
    assert "until you resume" in r.halted() and not r.entry("dry_run", 0.6, 0.01).ok
    r.resume()
    assert r.halted() is None


# ---------------------------------------------------------------- signing

def test_signature_is_ed25519_over_timestamp_method_path() -> None:
    signer = auth.Signer(TEST_KEY_ID, TEST_SECRET, clock_fn=lambda: 1700000000.123)
    h = signer.headers("post", "/v2/orders?x=1")
    assert h["X-PM-Access-Key"] == TEST_KEY_ID and h["X-PM-Timestamp"] == "1700000000123"
    pub = Ed25519PrivateKey.from_private_bytes(TEST_SEED).public_key()
    pub.verify(base64.b64decode(h["X-PM-Signature"]), b"1700000000123POST/v2/orders")
    assert "SEED" not in repr(signer) and TEST_KEY_ID not in repr(signer)


def test_bad_secrets_are_refused_clearly() -> None:
    with pytest.raises(auth.AuthError):
        auth.Signer("", TEST_SECRET)
    with pytest.raises(auth.AuthError):
        auth.Signer(TEST_KEY_ID, base64.b64encode(b"short").decode())


# --------------------------------------------------------------- exchange

def _ex(http) -> exchange.Exchange:
    return exchange.Exchange(http, auth.Signer(TEST_KEY_ID, TEST_SECRET))


def test_ioc_order_payload_uses_yes_prices_and_an_idempotency_key(http, transport) -> None:
    transport.on("POST", exchange.API + "/v2/orders", {"id": "o1", "pending": False})
    out = _ex(http).create_ioc(MARKET.slug, "ASK", 0.35, 5, "pmus-key")
    call = transport.calls[-1]
    assert out["id"] == "o1"
    assert json.loads(call["body"]) == {
        "marketSlug": MARKET.slug, "side": "ASK", "price": {"value": "0.35", "currency": "USD"},
        "quantity": "5", "time_in_force": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL"}
    assert call["headers"]["Idempotency-Key"] == "pmus-key" and "X-PM-Signature" in call["headers"]
    with pytest.raises(ValueError):
        _ex(http).create_ioc(MARKET.slug, "BUY", 0.35, 5, "k")


def test_posts_are_never_retried_by_the_http_layer(http, transport) -> None:
    transport.on("POST", exchange.API + "/v2/orders", {"message": "boom"}, status=503)
    with pytest.raises(Exception):
        _ex(http).create_ioc(MARKET.slug, "BID", 0.6, 5, "k")
    assert sum(c["method"] == "POST" for c in transport.calls) == 1


def test_balance_positions_and_order_parsing(http, transport) -> None:
    transport.on("GET", exchange.API + "/v1/account/balances",
                 {"balances": [{"currency": "USD", "currentBalance": 512.5, "buyingPower": 500.0}]},
                 headers={"date": "Tue, 08 Dec 2026 08:00:00 GMT"})
    transport.on("GET", exchange.API + "/v1/portfolio/positions",
                 {"positions": {MARKET.slug: {"netPositionDecimal": "-5"}}})
    ex = _ex(http)
    bal = ex.balance()
    assert (bal.current, bal.buying_power, bal.currency) == (512.5, 500.0, "USD")
    assert ex.last_server_time == pytest.approx(1796716800.0)
    assert ex.net_position(MARKET.slug) == -5.0 and ex.net_position("other") == 0.0
    assert exchange.order_fill({"cumQuantity": "5", "avgPx": {"value": "0.59"},
                                "commissionNotionalTotalCollected": {"value": "0.08"}}) == (5.0, 0.59, 0.08)
    assert exchange.order_fill({"cumQuantity": "0", "avgPx": {"value": "0.0000"}}) == (0.0, None, 0.0)
    assert exchange.format_price(0.6000000001) == "0.60" and exchange.format_qty(5.0) == "5"


# -------------------------------------------------------------- executors

def _decision(side: str = "Up", limit: float | None = None) -> strategy.Decision:
    if side == "Up":
        return strategy.Decision("buy", "test", "Up", 0.60, 0.60, "BID", 0.70, 0.016, 0.084,
                                 limit, limit)
    return strategy.Decision("buy", "test", "Down", 0.65, 0.35, "ASK", 0.75, 0.016, 0.084, limit, None)


def test_live_orders_go_out_at_the_decisions_limit() -> None:
    up = FakeExchange(net=5, cost=3.05)  # 61c a contract: above the quote, within the limit
    f = _live(up).buy(_decision(limit=0.62), MARKET, 5, "k")
    assert up.created[0][1:3] == ("BUY_LONG", 0.62) and f.filled == 5
    with pytest.raises(SafetyStop, match="above the 0.62 limit"):
        _live(FakeExchange(net=5, cost=3.25)).buy(_decision(limit=0.62), MARKET, 5, "k")
    down = FakeExchange(net=-5, cost=3.30)
    _live(down).buy(_decision("Down", limit=0.67), MARKET, 5, "k")
    assert down.created[0][1:3] == ("BUY_SHORT", 0.67)
    v2 = FakeExchange({"state": "ORDER_STATE_FILLED", "cumQuantity": "5", "avgPx": {"value": "0.61"},
                       "commissionNotionalTotalCollected": {"value": "0.08"}})
    f = _live(v2)._buy_v2(_decision(limit=0.62), MARKET, 5, "k")
    assert v2.created[0][1:3] == ("BID", 0.62) and f.avg_price == pytest.approx(0.61)


def test_dry_run_fills_in_full_at_the_quote() -> None:
    f = DryRunExecutor(0.0695).buy(_decision(), MARKET, 5, "k")
    assert (f.filled, f.avg_price, f.fee_usd, f.cost_usd) == (5, 0.60, 0.08, 3.0)


class FakeExchange:
    def __init__(self, order: dict | None = None, net: float = 5.0, create_error=None,
                 cost: float | None = None, v1_error=None) -> None:
        self._order = order or {"state": "ORDER_STATE_FILLED", "cumQuantity": "5",
                                "avgPx": {"value": "0.59"}, "commissionNotionalTotalCollected": {"value": "0.08"}}
        self.net = net
        self.cost = cost
        self.create_error = create_error
        self.v1_error = v1_error
        self.created: list[tuple] = []

    def create_ioc(self, slug, book_side, yes_price, qty, key, tick=0.01):
        self.created.append((slug, book_side, yes_price, qty, key))
        if self.create_error:
            raise self.create_error
        return {"id": "o1"}

    def create_buy_yes_ioc(self, slug, yes_price, qty, tick=0.01):
        self.created.append((slug, "BUY_LONG", yes_price, qty))
        if self.v1_error or self.create_error:
            raise self.v1_error or self.create_error
        return {"id": "o3"}

    def create_buy_no_ioc(self, slug, no_price, qty, tick=0.01):
        self.created.append((slug, "BUY_SHORT", no_price, qty))
        if self.v1_error or self.create_error:
            raise self.v1_error or self.create_error
        return {"id": "o2"}

    def order(self, order_id):
        return self._order

    def net_position(self, slug):
        return self.net

    def position(self, slug):
        pos = {"netPositionDecimal": str(self.net)}
        if self.cost is not None:
            pos["cost"] = {"value": str(self.cost), "currency": "USD"}
        return pos


def _live(ex) -> LiveExecutor:
    return LiveExecutor(ex, sleep=lambda s: None, poll_limit=3)


def test_live_fill_is_read_back_and_checked() -> None:
    # Up goes through v1 "buy Yes" (marked automated, for the API fee rate).
    up = FakeExchange(net=5, cost=2.95)
    f = _live(up).buy(_decision(), MARKET, 5, "k")
    assert up.created[0][1:3] == ("BUY_LONG", 0.60) and len(up.created) == 1
    assert (f.filled, f.avg_price, f.fee_usd, f.order_id, f.route) == (5.0, 0.59, 0.08, "o3", "v1")
    # The v2 path (now only a fallback) reads the order back the same way.
    f = _live(FakeExchange())._buy_v2(_decision(), MARKET, 5, "k")
    assert (f.filled, f.avg_price, f.fee_usd, f.order_id, f.route) == (5.0, 0.59, 0.08, "o1", "v2")
    # Down goes through "buy No" at the No price; its cost comes from the account.
    down = FakeExchange({"state": "ORDER_STATE_FILLED", "cumQuantity": "5", "avgPx": {"value": "0.64"},
                         "commissionNotionalTotalCollected": {"value": "0.08"}}, net=-5, cost=3.20)
    f = _live(down).buy(_decision("Down"), MARKET, 5, "k")
    assert down.created[0][1:3] == ("BUY_SHORT", 0.65)
    assert (f.filled, f.avg_price, f.fee_usd, f.order_id) == (5.0, 0.64, 0.08, "o2")
    # A cost basis that includes the fee is reported without it.
    with_fee = FakeExchange({"state": "ORDER_STATE_FILLED", "cumQuantity": "5",
                             "commissionNotionalTotalCollected": {"value": "0.08"}}, net=-5, cost=3.33)
    assert _live(with_fee).buy(_decision("Down"), MARKET, 5, "k").avg_price == pytest.approx(0.65)


def test_live_stops_on_a_price_worse_than_the_limit_or_the_wrong_side() -> None:
    # v1 Up: judged by what the account's Yes position cost.
    with pytest.raises(SafetyStop, match="above the 0.60 limit"):
        _live(FakeExchange(net=5, cost=3.20)).buy(_decision(), MARKET, 5, "k")
    with pytest.raises(SafetyStop, match="not a Yes position"):
        _live(FakeExchange(net=-5, cost=2.95)).buy(_decision(), MARKET, 5, "k")
    with pytest.raises(SafetyStop, match="cost"):
        _live(FakeExchange(net=5, cost=None)).buy(_decision(), MARKET, 5, "k")
    # An average price above the limit isn't taken as the price paid.
    odd = FakeExchange({"state": "ORDER_STATE_FILLED", "cumQuantity": "5", "avgPx": {"value": "0.40"},
                        "commissionNotionalTotalCollected": {"value": "0.08"}}, net=5, cost=2.95)
    assert _live(odd).buy(_decision(), MARKET, 5, "k").avg_price == pytest.approx(0.40)
    # v2: judged by the order's average Yes price and the position's side.
    worse = FakeExchange({"state": "ORDER_STATE_FILLED", "cumQuantity": "5", "avgPx": {"value": "0.61"}})
    with pytest.raises(SafetyStop):
        _live(worse)._buy_v2(_decision(), MARKET, 5, "k")
    with pytest.raises(SafetyStop, match="wrong side"):
        _live(FakeExchange(net=-5))._buy_v2(_decision(), MARKET, 5, "k")


def test_live_unfilled_and_refused_orders_are_not_trades() -> None:
    none = FakeExchange({"state": "ORDER_STATE_CANCELED", "cumQuantity": "0", "avgPx": {"value": "0"}})
    assert _live(none).buy(_decision(), MARKET, 5, "k").filled == 0
    from pmus.http import HttpError

    # v1 refused outright (nothing placed): Up falls back to v2 once.
    refused = FakeExchange(create_error=HttpError("bad", 400))
    f = _live(refused).buy(_decision(), MARKET, 5, "k")
    assert f.filled == 0 and f.state == "REJECTED" and len(refused.created) == 2
    assert "v1 refused" in f.note
    fallback = FakeExchange(v1_error=HttpError("unknown field", 400))
    f = _live(fallback).buy(_decision(), MARKET, 5, "k")
    assert (f.filled, f.route) == (5.0, "v2") and "sent as v2" in f.note
    assert [c[1] for c in fallback.created] == ["BUY_LONG", "BID"]
    # Down has no fallback (a v2 ASK doesn't open a No position).
    down = FakeExchange(v1_error=HttpError("unknown field", 400))
    assert _live(down).buy(_decision("Down"), MARKET, 2, "k").state == "REJECTED"
    assert len(down.created) == 1
    # A v1 network failure on Up is never retried or sent again as v2.
    lost = FakeExchange(v1_error=HttpError("timeout"), net=0)
    assert _live(lost).buy(_decision(), MARKET, 5, "k").state == "UNCONFIRMED"
    assert len(lost.created) == 1


def test_live_retries_once_with_the_same_key_then_checks_the_position() -> None:
    from pmus.http import HttpError

    flaky = FakeExchange(create_error=HttpError("timeout"), net=0)
    f = _live(flaky)._buy_v2(_decision(), MARKET, 5, "key-1")
    assert f.filled == 0 and f.state == "UNCONFIRMED"
    assert [c[4] for c in flaky.created] == ["key-1", "key-1"]
    # A retry that the exchange refuses (e.g. as a duplicate key) is NOT proof
    # that nothing was placed: the position decides.
    class Dupe(FakeExchange):
        def create_ioc(self, *a, **k):
            self.created.append(a)
            raise HttpError("timeout") if len(self.created) == 1 else HttpError("duplicate", 409)

    dupe = Dupe(net=5)
    with pytest.raises(SafetyStop):
        _live(dupe)._buy_v2(_decision(), MARKET, 5, "key-1")
    assert len(dupe.created) == 2
    held = FakeExchange(create_error=HttpError("timeout"), net=5)
    with pytest.raises(SafetyStop, match="Check the Polymarket US app"):
        _live(held).buy(_decision(), MARKET, 5, "key-1")


def test_live_order_that_never_finishes_is_confirmed_by_position() -> None:
    stuck = FakeExchange({"state": "ORDER_STATE_PENDING_NEW"}, net=0)
    assert _live(stuck).buy(_decision(), MARKET, 5, "k").state == "UNCONFIRMED"


def test_http_response_server_time() -> None:
    assert Response(200, {}, {"date": "Tue, 08 Dec 2026 08:00:00 GMT"}).server_time() == pytest.approx(1796716800.0)
    assert Response(200, {}, {}).server_time() is None


def test_an_unfilled_live_order_keeps_the_exchanges_reason() -> None:
    class Said(FakeExchange):
        def create_ioc(self, *a, **k):
            self.created.append(a)
            return {"id": "o9", "executions": [{"text": "IOC expired: no liquidity"}]}

        def create_buy_no_ioc(self, *a, **k):
            return self.create_ioc(*a, **k)

    none = Said({"state": "ORDER_STATE_EXPIRED", "cumQuantity": "0", "avgPx": {"value": "0"}})
    f = _live(none).buy(_decision("Down"), MARKET, 2, "k")
    assert f.filled == 0 and f.order_id == "o9"
    assert "IOC expired: no liquidity" in f.note and "(expired)" in f.note



def test_buy_no_stops_on_overpaying_the_wrong_side_or_no_cost() -> None:
    filled = {"state": "ORDER_STATE_FILLED", "cumQuantity": "5", "commissionNotionalTotalCollected": {"value": "0.08"}}
    with pytest.raises(SafetyStop, match="above the 0.65 limit"):
        _live(FakeExchange(filled, net=-5, cost=3.60)).buy(_decision("Down"), MARKET, 5, "k")
    with pytest.raises(SafetyStop, match="not a No position"):
        _live(FakeExchange(filled, net=5, cost=3.20)).buy(_decision("Down"), MARKET, 5, "k")
    with pytest.raises(SafetyStop, match="cost"):
        _live(FakeExchange(filled, net=-5, cost=None)).buy(_decision("Down"), MARKET, 5, "k")


def test_buy_no_refusals_and_doubts() -> None:
    from pmus.http import HttpError

    refused = FakeExchange(create_error=HttpError("bad", 400))
    f = _live(refused).buy(_decision("Down"), MARKET, 2, "k")
    assert f.state == "REJECTED" and len(refused.created) == 1
    # A network failure is never retried here (no idempotency key): the position decides.
    lost = FakeExchange(create_error=HttpError("timeout"), net=0)
    assert _live(lost).buy(_decision("Down"), MARKET, 2, "k").state == "UNCONFIRMED"
    assert len(lost.created) == 1
    held = FakeExchange(create_error=HttpError("timeout"), net=-2)
    with pytest.raises(SafetyStop):
        _live(held).buy(_decision("Down"), MARKET, 2, "k")
    none = FakeExchange({"state": "ORDER_STATE_CANCELED", "cumQuantity": "0"}, net=0)
    f = _live(none).buy(_decision("Down"), MARKET, 2, "k")
    assert f.filled == 0 and "(canceled)" in f.note


def test_buy_yes_payload_is_v1_buy_long_marked_automatic(http, transport) -> None:
    transport.on("POST", exchange.API + "/v1/orders", {"id": "o8", "executions": []})
    _ex(http).create_buy_yes_ioc(MARKET.slug, 0.51, 2)
    body = json.loads(transport.calls[-1]["body"])
    assert body["intent"] == "ORDER_INTENT_BUY_LONG" and body["price"] == {"value": "0.51", "currency": "USD"}
    assert body["manualOrderIndicator"] == "MANUAL_ORDER_INDICATOR_AUTOMATIC"
    with pytest.raises(ValueError):
        _ex(http).create_v1_ioc(MARKET.slug, "ORDER_INTENT_SELL_LONG", 0.5, 2)
    assert exchange.fee_bps({"commissionsBasisPoints": "695"}) == "695"
    assert exchange.fee_bps({}) is None


def test_buy_no_payload_and_order_lookup_fallback(http, transport) -> None:
    transport.on("POST", exchange.API + "/v1/orders", {"id": "o7", "executions": []})
    out = _ex(http).create_buy_no_ioc(MARKET.slug, 0.57, 2)
    body = json.loads(transport.calls[-1]["body"])
    assert out["id"] == "o7" and body == {
        "marketSlug": MARKET.slug, "intent": "ORDER_INTENT_BUY_SHORT", "type": "ORDER_TYPE_LIMIT",
        # Prices are Yes prices: paying at most 57c for No = selling Yes at >= 43c.
        "price": {"value": "0.43", "currency": "USD"}, "quantity": 2.0,
        "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL", "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        "synchronousExecution": True}
    transport.on("GET", exchange.API + "/v2/order/o7", {"message": "not found"}, status=404)
    transport.on("GET", exchange.API + "/v1/order/o7", {"order": {"id": "o7", "state": "ORDER_STATE_FILLED"}})
    assert _ex(http).order("o7")["state"] == "ORDER_STATE_FILLED"
