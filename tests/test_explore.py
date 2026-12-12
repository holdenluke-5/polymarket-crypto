from __future__ import annotations

import threading
import time

import pytest

from conftest import settings
from pmus import clock, explore
from pmus.gateway import GATEWAY, Gateway
from pmus.spot import SpotReading

T0 = 1_797_000_000 - (1_797_000_000 % 900)  # a 15-minute (and 5-minute) boundary


class FakeSpot:
    def __init__(self, price=90_000.0, sigma=1e-4):
        self.price, self._sigma = price, sigma

    def read(self):
        return SpotReading(self.price, {"a": self.price, "b": self.price}, 0.0, time.time(), None)

    def sigma(self):
        return self._sigma


def _event(slug, ptb=90_000.0, status="MARKET_STATUS_OPEN", up_won=None):
    sides = []
    if up_won is not None:
        sides = [{"long": True, "price": "1" if up_won else "0"}, {"long": False, "price": "0" if up_won else "1"}]
    return {"event": {"slug": slug, "markets": [{
        "slug": "cpc-" + slug, "status": status, "feeCoefficient": "0.0695", "orderPriceMinTickSize": "0.01",
        "minimumTradeQty": "1", "marketSides": sides,
        "assetPriceTerms": {"priceToBeat": {"value": str(ptb)}, "indexSymbol": "BRTI"}}]}}


def _bbo(bid, ask):
    return {"marketData": {"bestBid": {"value": str(bid)}, "bestAsk": {"value": str(ask)},
                           "state": "MARKET_STATE_OPEN", "bidShares": "100", "askShares": "100"}}


def _kmarket(close_ts, yes_bid, yes_ask, no_ask=None, strike=90_000.0, result=""):
    m = {"ticker": f"KXBTC15M-T{close_ts}", "close_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(close_ts)),
         "open_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(close_ts - 900)),
         "status": "active", "floor_strike": strike, "result": result,
         "yes_bid_dollars": f"{yes_bid:.4f}", "yes_ask_dollars": f"{yes_ask:.4f}"}
    if no_ask is not None:
        m["no_ask_dollars"] = f"{no_ask:.4f}"
    return m


class World:
    """Routes for the 5m and 15m windows at T0 and Kalshi, changeable per test."""

    def __init__(self, transport, now):
        self.t = transport
        self.now = now
        self.set_pm("5m", 0.55, 0.57)
        self.set_pm("15m", 0.55, 0.57)
        self.set_kalshi(0.50, 0.52)

    def set_pm(self, tf, bid, ask, ptb=90_000.0, **ev):
        slug = clock.event_slug(T0, tf)
        self.t.on("GET", f"{GATEWAY}/v1/events/slug/{slug}", _event(slug, ptb, **ev))
        self.t.on("GET", f"{GATEWAY}/v1/markets/cpc-{slug}/bbo", _bbo(bid, ask))

    def set_kalshi(self, yes_bid, yes_ask, no_ask=None, strike=90_000.0, result=""):
        m = _kmarket(T0 + 900, yes_bid, yes_ask, no_ask, strike, result)
        self.t.on("GET", f"{explore.KALSHI}/markets", {"markets": [m]})
        self.t.on("GET", f"{explore.KALSHI}/markets/{m['ticker']}", {"market": m})


@pytest.fixture
def world(transport):
    return World(transport, T0 + 120)


def make(ledger, http, world, **over):
    clk = lambda: world.now  # noqa: E731
    s = settings(shares=4, max_trade_usd=4, **over)
    ex = explore.Explorer(ledger, s, FakeSpot(), http=http, clock_fn=clk,
                          gw5=Gateway(http, "5m", 300, clock_fn=clk), gw15=Gateway(http, "15m", 900, clock_fn=clk))
    return ex


def test_kalshi_fee_rounds_up():
    assert explore.kalshi_fee_usd(4, 0.5) == 0.07   # 0.07 exactly
    assert explore.kalshi_fee_usd(1, 0.5) == 0.02   # 0.0175 -> 0.02
    assert explore.kalshi_fee_usd(100, 0.25) == 1.32


def test_parse_kalshi_dollars_and_cents():
    qs = explore.parse_kalshi_markets({"markets": [
        {"ticker": "A", "close_time": "2026-12-12T18:00:00Z", "yes_bid_dollars": "0.4100", "yes_ask_dollars": "0.4300",
         "no_ask_dollars": "0.5900", "floor_strike": 90123.4, "result": ""},
        {"ticker": "B", "close_time": "2026-12-12T18:15:00Z", "yes_bid": 41, "yes_ask": 43, "result": "no"}]}, 0.0)
    a, b = qs
    assert (a.up_ask, a.down_ask, a.strike) == (0.43, 0.59, 90123.4)
    assert a.close_ts == 1797098400.0
    assert (b.up_ask, b.down_ask, b.outcome) == (0.43, 0.59, "Down")  # no ask from 1 - yes bid


def test_pm_pair_never_under_a_dollar(ledger, http, world):
    ex = make(ledger, http, world)
    ex.cycle()
    p = ex.pm_pair
    assert p["seen"] >= 2 and p["under_1"] == 0 and p["min_cost"] > 1.0
    row = explore.table_rows(ledger, ex)[0]
    assert row["key"] == "pm_pair" and row["verdict"] == "impossible"


def test_cross_exchange_pair_records_both_legs_and_settles(ledger, http, world):
    # Kalshi Up at 40c, Polymarket US Down at 1 - 0.55 = 45c: 85c + fees < $1.
    world.set_kalshi(0.38, 0.40, no_ask=0.62)
    ex = make(ledger, http, world)
    ex.cycle()
    legs = ex.store.rows("x_pair")
    assert {(r["venue"], r["side"], r["price"]) for r in legs} == {("kalshi", "Up", 0.40), ("pm", "Down", 0.45)}
    ex.cycle()  # one pair per window
    assert len(ex.store.rows("x_pair")) == 2
    # Both settle on the same index: Up won on both venues.
    world.now = T0 + 900 + 60
    world.set_pm("15m", 0.55, 0.57, status="MARKET_STATUS_RESOLVED", up_won=True)
    world.set_kalshi(0.38, 0.40, no_ask=0.62, result="yes")
    ex.settle(world.now)
    rows = ex.store.rows("x_pair")
    total = sum(r["pnl_usd"] for r in rows)
    fee = sum(r["fee_usd"] for r in rows)
    assert total == pytest.approx(4 - 4 * 0.85 - fee, abs=1e-6)
    row = next(r for r in explore.table_rows(ledger, ex) if r["key"] == "x_pair")
    assert row["n"] == 1 and row["pnl_usd"] > 0


def test_no_pair_when_it_costs_a_dollar_or_more(ledger, http, world):
    world.set_kalshi(0.54, 0.56)   # Kalshi agrees with Polymarket US: no cheap pair
    ex = make(ledger, http, world)
    ex.cycle()
    assert ex.store.rows("x_pair") == []


def test_kalshi_signal_buys_on_polymarket(ledger, http, world):
    # Kalshi says Up is 80% at the same start price; Polymarket US asks 57c for Up.
    world.set_kalshi(0.79, 0.81)
    ex = make(ledger, http, world)
    ex.cycle()
    (r,) = ex.store.rows("k_signal")
    assert (r["venue"], r["side"], r["price"], r["timeframe"]) == ("pm", "Up", 0.57, "15m")
    assert "Kalshi 80.0%" in r["note"]


def test_kalshi_signal_ignores_wide_kalshi_spread(ledger, http, world):
    world.set_kalshi(0.70, 0.90)
    ex = make(ledger, http, world)
    ex.cycle()
    assert ex.store.rows("k_signal") == []


def test_shift_chance_moves_with_the_start_price():
    same = explore.shift_chance(0.6, 90_000, 90_000, 1e-4, 600)
    assert same == pytest.approx(0.6)
    # A higher Polymarket start price (harder to finish above) lowers the chance of Up.
    assert explore.shift_chance(0.6, 90_000, 90_050, 1e-4, 600) < 0.6


def test_own15_uses_the_bot_rules(ledger, http, world):
    ex = make(ledger, http, world)
    ex.spot.price = 90_400.0   # well above the start price: Up very likely
    ex.cycle()
    (r,) = ex.store.rows("own15")
    assert r["side"] == "Up" and r["price"] == 0.57 and r["fee_usd"] > 0


def test_two_sided_resting_orders(ledger, http, world):
    ex = make(ledger, http, world)
    ex.cycle()
    legs = {r["side"]: r for r in ex.store.rows("mm2")}
    assert legs["Up"]["state"] == legs["Down"]["state"] == "waiting"
    assert (legs["Up"]["price"], legs["Down"]["price"]) == (0.55, 0.43)  # Up bid; Down bid = 1 - Up ask
    # The Up ask drops below our 55c Up bid: filled (no fee).
    world.now += 2
    world.set_pm("5m", 0.52, 0.54)
    ex.cycle()
    legs = {r["side"]: r for r in ex.store.rows("mm2")}
    assert legs["Up"]["state"] == "filled" and legs["Up"]["fee_usd"] == 0
    # Down now waits at min(its bid 46c, 99c - 55c = 44c).
    assert legs["Down"]["state"] == "waiting" and legs["Down"]["price"] == 0.44
    # Under 60 s left: the waiting side is gone.
    world.now = T0 + 300 - 50
    ex.cycle()
    legs = {r["side"]: r for r in ex.store.rows("mm2", f"5m:{T0}")}
    assert legs["Down"]["state"] == "gone"
    row = next(r for r in explore.table_rows(ledger, ex) if r["key"] == "mm2")
    assert row["open"] == 1 and "both sides in 0" in row["note"]


def test_stale_quotes_are_not_used(ledger, http, world, transport):
    slug = clock.event_slug(T0, "15m")
    transport.on("GET", f"{GATEWAY}/v1/markets/cpc-{slug}/bbo", _bbo(0.55, 0.57), headers={"age": "20"})
    world.set_kalshi(0.79, 0.81)
    ex = make(ledger, http, world)
    ex.spot.price = 90_400.0
    ex.cycle()
    assert ex.store.rows("k_signal") == [] and ex.store.rows("own15") == []


def test_kalshi_down_doesnt_stop_the_rest(ledger, http, world, transport):
    transport.on("GET", f"{explore.KALSHI}/markets", {"error": "x"}, status=503)
    ex = make(ledger, http, world)
    ex.spot.price = 90_400.0
    ex.cycle()
    assert ex.store.rows("own15") and ex.status["kalshi_error"]
    assert len(explore.table_rows(ledger, ex)) == 5


def test_thread_survives_errors(ledger, http, world):
    ex = make(ledger, http, world)
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("bad")

    ex.cycle = boom
    stop = threading.Event()
    t = threading.Thread(target=ex.run_forever, args=(stop,), daemon=True)
    old = explore.LOOP_SECONDS
    explore.LOOP_SECONDS = 0.01
    try:
        t.start()
        time.sleep(0.6)
    finally:
        stop.set()
        t.join(2)
        explore.LOOP_SECONDS = old
    assert len(calls) >= 2 and "bad" in ex.status["error"]


def test_off_switch(tmp_path):
    (tmp_path / "config.env").write_text("PMUS_EXPLORE=off\n")
    assert explore.enabled(tmp_path, environ={}) is False
    (tmp_path / "config.env").write_text("")
    assert explore.enabled(tmp_path, environ={}) is True


def test_status_page_includes_explore_rows(ledger):
    from pmus import status_server

    class Bot:
        explorer = None

    rows = status_server._explore_rows(Bot(), ledger)
    assert [r["idea"] for r in rows] == ["23", "24", "25", "26", "27"]
