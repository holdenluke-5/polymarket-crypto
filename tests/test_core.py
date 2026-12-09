"""Window math, config limits, fees, gateway parsing, spot feed and the model."""
from __future__ import annotations

import math

import pytest

from conftest import settings
from pmus import clock, config, fees, gateway, model, spot

START = 1796714100  # 2026-12-08 07:15:00 UTC

# Shapes captured from gateway.polymarket.us on 2026-12-08 (trimmed).
EVENT_OPEN = {"event": {"slug": "btc-updown-5m-2026-12-08-0715z", "markets": [{
    "slug": "cpc-btc-updown-5m-2026-12-08-0715z", "status": "MARKET_STATUS_OPEN",
    "feeCoefficient": 0.11, "orderPriceMinTickSize": 0.01, "minimumTradeQty": 0.01,
    "marketSides": [{"description": "Yes", "long": True}, {"description": "No", "long": False}],
    "assetPriceTerms": {"indexSymbol": "BRTI", "priceToBeat": {"currency": "USD", "value": "47469.66"},
                        "settlementPrice": None},
}]}}
EVENT_RESOLVED = {"event": {"slug": "btc-updown-5m-2026-12-08-0600z", "markets": [{
    "slug": "cpc-btc-updown-5m-2026-12-08-0600z", "status": "MARKET_STATUS_RESOLVED",
    "marketSides": [{"description": "Yes", "long": True, "price": "0"},
                    {"description": "No", "long": False, "price": "1"}],
    "assetPriceTerms": {"priceToBeat": {"value": "47529.57"}, "settlementPrice": {"value": "47524.68"}},
}]}}
BBO = {"marketData": {"marketSlug": "cpc-btc-updown-5m-2026-12-08-0715z",
                      "bestBid": {"value": "0.1800", "currency": "USD"},
                      "bestAsk": {"value": "0.1900", "currency": "USD"},
                      "shortQuote": {"value": "0.82", "currency": "USD"},
                      "bidShares": "91000", "askShares": "160000", "state": "MARKET_STATE_OPEN"}}


def test_window_slugs_match_the_exchange() -> None:
    assert clock.window_start(START + 299, 300) == START
    assert clock.event_slug(START, "5m") == "btc-updown-5m-2026-12-08-0715z"
    assert clock.event_slug(START, "15m") == "btc-updown-15m-2026-12-08-0715z"
    assert clock.next_utc_midnight(START) == 1796774400.0
    assert clock.utc_day(START) == "2026-12-08"


def test_config_defaults_are_safe_and_ceilings_hold(home) -> None:
    s, problems = config.load(home, environ={})
    assert s.mode == "dry_run" and not s.live and not s.has_keys and problems == []
    assert (s.shares, s.max_trade_usd, s.daily_loss_limit_usd, s.edge_min) == (5, 5, 15, 0.04)
    (home / "config.env").write_text("PMUS_SHARES=5000\nPMUS_DAILY_LOSS_LIMIT_USD=abc\nPMUS_MODE=yolo\n")
    s, problems = config.load(home, environ={})
    assert s.shares == 50 and s.daily_loss_limit_usd == 15 and s.mode == "dry_run"
    assert len(problems) == 3


def test_secrets_are_read_only_in_live_mode_and_never_shown(home) -> None:
    (home / "secrets.env").write_text("PMUS_KEY_ID=abc\nPMUS_SECRET_KEY=c2VjcmV0\n")
    s, _ = config.load(home, environ={})
    assert not s.has_keys  # dry run: secrets not even read
    s, _ = config.load(home, environ={"PMUS_MODE": "live"})
    assert s.has_keys and "c2VjcmV0" not in repr(s) and "abc" not in repr(s)
    assert "secret_key" not in s.public_dict() and s.public_dict()["has_keys"] is True


def test_fee_is_bankers_rounded_to_the_cent() -> None:
    assert fees.taker_fee_usd(5, 0.60, 0.0695) == 0.08      # 0.0834
    assert fees.taker_fee_usd(10, 0.50, 0.0695) == 0.17     # 0.17375
    assert fees.taker_fee_usd(1, 0.50, 0.10) == 0.02        # 0.025 -> half to even
    assert fees.taker_fee_usd(3, 0.50, 0.10) == 0.08        # 0.075 -> 0.08
    assert fees.fee_per_share(5, 0.6, 0.0695) == pytest.approx(0.016)


def test_parse_event_and_bbo() -> None:
    m = gateway.parse_event(EVENT_OPEN, START, 300)
    assert m.slug == "cpc-btc-updown-5m-2026-12-08-0715z" and m.open and m.outcome is None
    assert m.price_to_beat == pytest.approx(47469.66) and m.end_ts == START + 300
    assert m.tick == 0.01 and m.min_qty == 0.01 and m.index_symbol == "BRTI"
    r = gateway.parse_event(EVENT_RESOLVED, START, 300)
    assert r.outcome == "Down" and r.settle_price == pytest.approx(47524.68)
    q = gateway.parse_bbo(BBO, 5.0)
    assert (q.up_ask, q.down_ask, q.yes_bid) == (0.19, 0.82, 0.18) and q.open
    assert gateway.parse_event({"event": {"markets": []}}, START, 300) is None


def test_gateway_caches_a_market_once_its_price_to_beat_is_known(http, transport) -> None:
    url = f"{gateway.GATEWAY}/v1/events/slug/btc-updown-5m-2026-12-08-0715z"
    transport.on("GET", url, EVENT_OPEN)
    gw = gateway.Gateway(http, "5m", 300, clock_fn=lambda: START + 30)
    assert gw.market(START).price_to_beat == pytest.approx(47469.66)
    gw.market(START)
    assert sum(c["url"].split("?")[0] == url for c in transport.calls) == 1
    gw.market(START, refresh=True)
    assert sum(c["url"].split("?")[0] == url for c in transport.calls) == 2
    # Every request names the bot.
    assert transport.calls[0]["headers"]["User-Agent"].startswith("pmus-bot/")


def test_spot_needs_two_agreeing_exchanges() -> None:
    assert spot.combine({"a": 100.0, "b": 102.0, "c": 101.0}, 30, 0).price == 101.0
    assert "only 1" in spot.combine({"a": 100.0}, 30, 0).problem
    assert "disagree" in spot.combine({"a": 100.0, "b": 200.0}, 30, 0).problem


def test_spot_sets_aside_one_stale_exchange() -> None:
    # Seen live 2026-12-08: Gemini's last trade stuck $25-85 away from the rest.
    r = spot.combine({"coinbase": 47130.9, "kraken": 47129.8, "bitstamp": 47120.7,
                      "gemini": 47215.0}, 30, 0)
    assert r.problem is None and r.set_aside == ("gemini",)
    assert r.price == pytest.approx(47129.8)
    assert r.spread == pytest.approx(47130.9 - 47120.7)
    # Two against two, far apart: no majority, no price.
    r = spot.combine({"a": 100.0, "b": 101.0, "c": 200.0, "d": 201.0}, 30, 0)
    assert r.price is None and "disagree" in r.problem
    # Outliers on both sides leave only half: no price.
    r = spot.combine({"a": 50.0, "b": 100.0, "c": 101.0, "d": 150.0}, 30, 0)
    assert r.price is None
    # The rest must still agree among themselves.
    r = spot.combine({"a": 100.0, "b": 120.0, "c": 125.0, "d": 140.0}, 30, 0)
    assert r.price is None and "disagree by $40.00" in r.problem


def test_spot_uses_the_book_midpoint_and_falls_back_to_the_last_trade() -> None:
    assert spot._gemini({"bid": "100.0", "ask": "100.2", "last": "90"}) == pytest.approx(100.1)
    # A crossed or very wide book falls back to the last trade.
    assert spot._gemini({"bid": "101", "ask": "100", "last": "90"}) == 90
    assert spot._gemini({"bid": "100", "ask": "101", "last": "90"}) == 90
    assert spot._gemini({"last": "90"}) == 90
    assert spot._kraken({"result": {"X": {"a": ["100.2", "1", "1"], "b": ["100.0", "1", "1"],
                                          "c": ["90", "0.1"]}}}) == pytest.approx(100.1)
    assert spot._kraken({"result": {"X": {"c": ["90", "0.1"]}}}) == 90
    assert spot._kraken({"error": ["EService:Unavailable"]}) is None
    assert spot._coinbase({"bid": "100", "ask": "100.02", "price": "90"}) == pytest.approx(100.01)
    assert spot._bitstamp({"bid": "x", "ask": "100", "last": "99"}) == 99


def test_spot_feed_parses_each_exchange(http, transport) -> None:
    transport.on("GET", spot.SOURCES["coinbase"][0], {"price": "47450.10"})
    transport.on("GET", spot.SOURCES["kraken"][0], {"error": [], "result": {"XXBTZUSD": {"c": ["47452.0", "0.1"]}}})
    transport.on("GET", spot.SOURCES["bitstamp"][0], {"last": "47449"})
    transport.on("GET", spot.SOURCES["gemini"][0], {"last": "47451.5"})
    feed = spot.SpotFeed(http, 30)
    r = feed.read()
    assert r.problem is None and r.price == pytest.approx((47450.10 + 47451.5) / 2)
    assert set(r.sources) == {"coinbase", "kraken", "bitstamp", "gemini"}
    rows = [[START - 60 * i, 0, 0, 0, 47000 * (1 + 0.0004 * ((-1) ** i)), 1] for i in range(61)]
    transport.on("GET", spot.CANDLES_URL, rows)
    sigma = feed.sigma()
    assert 2e-5 <= sigma <= 5e-4
    feed.close()


def test_spot_feed_reports_a_dead_exchange(http, transport) -> None:
    transport.on("GET", spot.SOURCES["coinbase"][0], {"price": "47450"})
    transport.on("GET", spot.SOURCES["kraken"][0], {"error": ["EService:Unavailable"]})
    feed = spot.SpotFeed(http, 30)
    r = feed.read()
    assert r.problem and "only 1" in r.problem and "kraken" in feed.errors
    feed.close()


def test_model_behaves_sensibly() -> None:
    sigma = 6e-5
    at_par = model.up_chance(47_000, 47_000, sigma, 200, 0.0)
    assert at_par == pytest.approx(0.5)
    above = model.up_chance(47_050, 47_000, sigma, 200, 0.0)
    mirror = 47_000 ** 2 / 47_050  # the same distance below, in log terms
    assert above > 0.5 and model.up_chance(mirror, 47_000, sigma, 200, 0.0) == pytest.approx(1 - above)
    # Less time left -> more sure; more basis noise -> less sure.
    assert model.up_chance(47_050, 47_000, sigma, 90, 0.0) > above
    assert model.up_chance(47_050, 47_000, sigma, 200, 20.0) < above
    # The final one-minute average: variance is sigma^2 * (tau - 40) above a minute.
    assert model.settle_variance(1.0, 100) == pytest.approx(40 + 20)
    assert model.settle_variance(1.0, 60) == pytest.approx(20)
    assert model.settle_variance(1.0, 30) == pytest.approx(30 ** 3 / (3 * 3600))
    assert 0.005 <= model.up_chance(60_000, 47_000, sigma, 200) <= 0.995
    assert model.up_chance(0, 47_000, sigma, 200) == 0.5


def test_model_matches_a_hand_calculation() -> None:
    sigma, tau, spot_px, ptb, basis = 5e-5, 160, 47_100.0, 47_000.0, 4.0
    var = sigma ** 2 * (tau - 40) + (basis / spot_px) ** 2
    z = math.log(spot_px / ptb) / math.sqrt(var)
    expect = 0.5 * (1 + math.erf(z / math.sqrt(2)))
    assert model.up_chance(spot_px, ptb, sigma, tau, basis) == pytest.approx(min(0.995, expect))


def test_settings_helper_overrides() -> None:
    s = settings(shares=7)
    assert s.shares == 7 and s.mode == "dry_run"


def test_a_market_without_prices_is_a_skip_not_an_error(http, transport) -> None:
    url = f"{gateway.GATEWAY}/v1/markets/cpc-btc-updown-5m-2026-12-09-0120z/bbo"
    transport.on("GET", url, {"code": 5, "message": "not found"}, status=404)
    gw = gateway.Gateway(http, "5m", 300, clock_fn=lambda: START)
    assert gw.quote("cpc-btc-updown-5m-2026-12-09-0120z") is None
    transport.on("GET", url, {"message": "boom"}, status=500)
    with pytest.raises(Exception):
        gw.quote("cpc-btc-updown-5m-2026-12-09-0120z")


def test_slug_start_round_trips() -> None:
    assert clock.slug_start(clock.event_slug(START, "5m")) == START
    assert clock.slug_start(clock.event_slug(START, "15m")) == START
    assert clock.slug_start("btc-updown-5m-junk") is None



def test_quotes_bypass_the_cdn_cache_and_old_answers_are_back_dated(http, transport) -> None:
    url = f"{gateway.GATEWAY}/v1/markets/cpc-btc-updown-5m-2026-12-08-0715z/bbo"
    transport.on("GET", url, BBO, headers={"age": "21", "cf-cache-status": "HIT"})
    gw = gateway.Gateway(http, "5m", 300, clock_fn=lambda: START + 100.0)
    q = gw.quote("cpc-btc-updown-5m-2026-12-08-0715z")
    assert "?fresh=" in transport.calls[-1]["url"]
    assert q.read_at == pytest.approx(START + 79.0)  # 21 s old: the runner refuses it
    transport.on("GET", url, BBO)
    assert gw.quote("cpc-btc-updown-5m-2026-12-08-0715z").read_at == pytest.approx(START + 100.0)
