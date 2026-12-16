"""The bot loop end to end with fake market data, plus the status page."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import replace

import pytest

from conftest import settings
from pmus.executor import SafetyStop
from pmus.gateway import Market, Quote
from pmus.runner import Bot
from pmus.spot import SpotReading
from pmus.status_server import serve, status_payload

START = 1796714100


class FakeGateway:
    def __init__(self, clock=None) -> None:
        self.markets: dict[int, Market] = {}
        self.clock = clock
        self.q = Quote(0.58, 0.60, 100.0, 100.0, "MARKET_STATE_OPEN", 0.0)

    def add(self, start: int, **over) -> Market:
        m = Market(f"btc-updown-5m-{start}", f"cpc-{start}", "MARKET_STATUS_OPEN", start, start + 300,
                   47_000.0, None, None, 0.11, 0.01, 0.01, "BRTI")
        m = replace(m, **over)
        self.markets[start] = m
        return m

    def market(self, start: int, refresh: bool = False):
        return self.markets.get(start)

    def quote(self, slug: str):
        # Read "now", like the real gateway.
        return replace(self.q, read_at=self.clock() if self.clock else self.q.read_at)


class FakeSpot:
    def __init__(self, price: float = 47_060.0, sigma: float | None = 5e-5) -> None:
        self.price, self._sigma, self.errors = price, sigma, {}

    def read(self) -> SpotReading:
        return SpotReading(self.price, {"a": self.price, "b": self.price}, 0.0, 0.0, None)

    def sigma(self):
        return self._sigma


class Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeLive:
    def __init__(self, fill=None, error=None) -> None:
        from pmus.executor import Fill

        self.fill = fill or Fill(5.0, 0.59, 0.08, "o1", "ORDER_STATE_FILLED")
        self.error = error
        self.calls = 0

    def buy(self, decision, market, shares, key):
        self.calls += 1
        if self.error:
            raise self.error
        return self.fill


class FakeExchange:
    last_server_time = None

    def cancel_all(self, slugs=None):
        return []

    def balance(self):
        from pmus.exchange import Balance

        return Balance(500.0, 480.0, "USD")


def test_dry_run_trades_once_per_window_and_settles(ledger) -> None:
    clock = Clock(START + 100)
    gw, sp = FakeGateway(clock), FakeSpot()
    gw.add(START)
    bot = Bot(settings(), ledger, gw, sp, clock_fn=clock)
    bot.startup()
    snap = bot.cycle()
    assert snap["action"] == "buy" and snap["side"] == "Up", snap["reason"]
    t = ledger.trade_for_window("btc-updown-5m-2026-12-08-0715z")
    assert t["status"] == "open" and t["mode"] == "dry_run" and t["qty_filled"] == 5
    # Until a live fill shows the API rate, fees are planned at the market's 0.11.
    assert t["cost_usd"] == pytest.approx(3.0) and t["fee_usd"] == 0.13
    assert "already traded" in bot.cycle()["reason"]
    # Window ends; the result comes in a little later.
    clock.t = START + 330
    gw.add(START, status="MARKET_STATUS_RESOLVED", outcome="Up")
    bot.settle_due()
    t = ledger.trade_for_window("btc-updown-5m-2026-12-08-0715z")
    assert t["status"] == "settled" and t["pnl_usd"] == pytest.approx(5 - 3.0 - 0.13)
    payload = status_payload(bot, ledger, bot.s)
    assert payload["paper_balance"] == pytest.approx(500 + 1.87)
    assert json.dumps(payload, default=str)


def test_skips_with_a_reason_when_data_is_missing(ledger) -> None:
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    bot = Bot(settings(), ledger, gw, FakeSpot(), clock_fn=clock)
    assert "isn't listed" in bot.cycle()["reason"]
    gw.add(START, price_to_beat=None)
    assert "price to beat" in bot.cycle()["reason"]
    gw.add(START)
    bot.spot = FakeSpot(sigma=None)
    assert "volatility" in bot.cycle()["reason"]
    clock.t = START + 250
    assert "left" in bot.cycle()["reason"]
    assert ledger.trade_for_window("btc-updown-5m-2026-12-08-0715z") is None


def test_live_needs_mode_keys_arming_before_start_and_a_good_startup(ledger) -> None:
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    live = FakeLive()
    s = settings(mode="live", key_id="k", secret_key="s")
    bot = Bot(s, ledger, gw, FakeSpot(), exchange=FakeExchange(), live_executor=live, clock_fn=clock)
    bot.startup()
    assert bot.effective_mode() == "dry_run" and "isn't armed" in bot.mode_text()
    ledger.set("armed", True)  # armed after the start: still not live until a restart
    assert bot.effective_mode() == "dry_run" and "restart" in bot.mode_text()
    bot2 = Bot(s, ledger, gw, FakeSpot(), exchange=FakeExchange(), live_executor=live, clock_fn=clock)
    bot2.startup()
    assert bot2.effective_mode() == "live"
    snap = bot2.cycle()
    assert snap["action"] == "buy" and live.calls == 1
    t = ledger.trade_for_window("btc-updown-5m-2026-12-08-0715z")
    assert t["mode"] == "live" and t["avg_price"] == 0.59 and t["order_id"] == "o1"
    # Disarming takes effect immediately.
    ledger.set("armed", False)
    assert bot2.effective_mode() == "dry_run"
    # Dry-run settings never go live, whatever the ledger says.
    ledger.set("armed", True)
    bot3 = Bot(settings(), ledger, gw, FakeSpot(), exchange=FakeExchange(), live_executor=live, clock_fn=clock)
    bot3.startup()
    assert bot3.effective_mode() == "dry_run"


@pytest.mark.parametrize("entry", ["taker", "hybrid"])
@pytest.mark.parametrize("live_mode", [True, False])
def test_main_strategy_off_opens_nothing_but_keeps_the_balance_fresh(ledger, entry, live_mode) -> None:
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    live = FakeLive()
    ledger.set("armed", True)
    s = settings(mode="live" if live_mode else "dry_run", key_id="k", secret_key="s", entry=entry,
                 main_trades=False)
    bot = Bot(s, ledger, gw, FakeSpot(), exchange=FakeExchange(), live_executor=live, clock_fn=clock)
    bot.startup()
    assert bot.effective_mode() == ("live" if live_mode else "dry_run")   # strategy 24 relies on this
    assert "main strategy is off" in bot.mode_text()
    clock.t += 70
    snap = bot.cycle()
    assert snap["action"] == "skip" and "main strategy is off" in snap["reason"]
    assert live.calls == 0 and ledger.trade_for_window("btc-updown-5m-2026-12-08-0715z") is None
    if live_mode:
        assert bot.balance["read_at"] == clock.t   # strategy 24's buying-power check reads this


def test_main_strategy_off_keeps_the_account_floor(ledger) -> None:
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    ledger.set("armed", True)
    s = settings(mode="live", key_id="k", secret_key="s", main_trades=False, stop_below_usd=600.0)
    bot = Bot(s, ledger, gw, FakeSpot(), exchange=FakeExchange(), live_executor=FakeLive(), clock_fn=clock)
    bot.startup()
    bot.cycle()
    assert "floor" in bot.risk.halted()


def test_a_safety_stop_halts_trading_until_resumed(ledger) -> None:
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    ledger.set("armed", True)
    live = FakeLive(error=SafetyStop("wrong side"))
    bot = Bot(settings(mode="live", key_id="k", secret_key="s"), ledger, gw, FakeSpot(),
              exchange=FakeExchange(), live_executor=live, clock_fn=clock)
    bot.startup()
    bot.cycle()
    t = ledger.trade_for_window("btc-updown-5m-2026-12-08-0715z")
    assert t["status"] == "uncertain" and "wrong side" in t["note"]
    assert "until you resume" in bot.risk.halted()
    clock.t = START + 400
    gw.add(START + 300)
    snap = bot.cycle()
    assert snap["action"] == "skip" and "halted" in snap["reason"] and live.calls == 1


def test_a_live_order_interrupted_by_a_crash_is_flagged_at_startup(ledger) -> None:
    ledger.begin_trade(window_slug="w", market_slug="m", window_start=START, window_end=START + 300,
                       mode="live", side="Up", book_side="BID", limit_price=0.6, yes_price=0.6,
                       qty_requested=5, idempotency_key="k")
    bot = Bot(settings(), ledger, FakeGateway(), FakeSpot(), clock_fn=Clock(START))
    bot.startup()
    assert ledger.trade_for_window("w")["status"] == "uncertain" and bot.risk.halted()


def test_status_page_serves_json_and_guards_its_buttons(ledger) -> None:
    bot = Bot(settings(), ledger, FakeGateway(), FakeSpot(), clock_fn=Clock(START + 100))
    stopped = []
    server = serve(lambda: status_payload(bot, ledger, bot.s),
                   {"/api/stop": lambda: stopped.append(1) or "ok"}, 0, "5m")
    port = server.server_address[1]
    try:
        page = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
        assert "Polymarket US bot" in page and "__TOKEN__" not in page
        token = page.split('const TOKEN = "', 1)[1].split('"', 1)[0]
        data = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status").read())
        assert data["settings"]["mode"] == "dry_run" and "secret_key" not in data["settings"]
        bad = urllib.request.Request(f"http://127.0.0.1:{port}/api/stop", method="POST",
                                     headers={"X-Token": "nope"})
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(bad)
        assert stopped == []
        ok = urllib.request.Request(f"http://127.0.0.1:{port}/api/stop", method="POST",
                                    headers={"X-Token": token})
        assert json.loads(urllib.request.urlopen(ok).read())["message"] == "ok" and stopped == [1]
    finally:
        server.shutdown()


def test_the_top_of_the_page_says_which_strategies_are_real(ledger) -> None:
    from types import SimpleNamespace

    from pmus.status_server import PAGE, strategies

    clock = Clock(START + 100)
    ledger.set("armed", True)
    s = settings(mode="live", key_id="k", secret_key="s", timeframe="15m")
    bot = Bot(s, ledger, FakeGateway(clock), FakeSpot(), exchange=FakeExchange(), live_executor=FakeLive(),
              clock_fn=clock)

    def states(st=s):
        return [r["state"] for r in strategies(bot, st)]

    assert states() == ["dry_run", "off"]              # not live before the startup check
    bot.startup()
    bot.xpair = SimpleNamespace(mode=lambda: "dry_run")
    assert states() == ["real", "dry_run"]
    assert states(replace(s, main_trades=False)) == ["off", "dry_run"]
    bot.xpair = SimpleNamespace(mode=lambda: "live")
    assert states() == ["real", "real"]
    ledger.set("armed", False)                         # disarming shows at once
    assert states()[0] == "dry_run"
    main = strategies(bot, s)[0]
    assert "own model" in main["name"] and "15m" in main["name"]
    late = replace(s, strategy="copy_terry", terry_late_only=True, terry_need_move=False)
    assert "Terry's calls (late calls only)" in strategies(bot, late)[0]["name"]
    bot.xpair = None                                   # it should be on, but didn't start
    assert "not started" in strategies(bot, s)[1]["name"]
    assert status_payload(bot, ledger, s)["strategies"] and PAGE.index('id="strats"') < PAGE.index('id="banner"')


def test_prices_that_go_stale_mid_cycle_are_not_traded(ledger) -> None:
    clock = Clock(START + 100)
    gw = FakeGateway()  # its quotes carry read_at=0: long stale
    gw.add(START)
    bot = Bot(settings(), ledger, gw, FakeSpot(), clock_fn=clock)
    assert "stale" in bot.cycle()["reason"]
    assert ledger.trade_for_window("btc-updown-5m-2026-12-08-0715z") is None


def test_calibration_scores_the_bot_against_the_market(ledger) -> None:
    # Two settled windows: Up won the first, Down the second.
    for slug, outcome in (("btc-updown-5m-2026-12-08-0715z", "Up"), ("btc-updown-5m-2026-12-08-0720z", "Down")):
        ledger.record_outcome(slug, 0, outcome, 1.0, 1.0)
    rows = [  # (window, bot chance of Up, yes bid, yes ask)
        ("btc-updown-5m-2026-12-08-0715z", 0.80, 0.55, 0.57),
        ("btc-updown-5m-2026-12-08-0715z", 0.70, 0.58, 0.60),
        ("btc-updown-5m-2026-12-08-0720z", 0.30, 0.40, 0.42),
    ]
    for slug, p, bid, ask in rows:
        ledger.decision(ts=1.0, window_slug=slug, tau=120, up_chance=p, yes_bid=bid, yes_ask=ask, action="skip")
    ledger.decision(ts=1.0, window_slug="btc-updown-5m-2026-12-08-0715z", tau=30, up_chance=0.99,
                    yes_bid=0.5, yes_ask=0.5, action="skip")  # inside the last minute: not scored
    k = ledger.calibration()
    assert k["checks"] == 3 and k["windows"] == 2
    assert k["brier_model"] == pytest.approx(((0.2 ** 2) + (0.3 ** 2) + (0.3 ** 2)) / 3, abs=1e-4)
    assert k["brier_market"] == pytest.approx(((0.44 ** 2) + (0.41 ** 2) + (0.41 ** 2)) / 3, abs=1e-4)
    used = [b for b in k["bands"] if b["n"]]
    assert [(b["low"], b["n"], b["up_rate"]) for b in used] == [(0.2, 1, 0.0), (0.6, 1, 1.0), (0.8, 1, 1.0)]


def test_the_loop_records_results_of_watched_windows(ledger) -> None:
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    gw.q = replace(gw.q, yes_bid=0.50, yes_ask=0.52)  # no edge: it just watches
    bot = Bot(settings(), ledger, gw, FakeSpot(price=47_000.0), clock_fn=clock)
    snap = bot.cycle()
    assert snap["action"] == "skip" and snap.get("up_chance") is not None
    clock.t = START + 350
    gw.add(START, status="MARKET_STATUS_RESOLVED", outcome="Down")
    gw.add(START + 300)
    bot.cycle()
    k = ledger.calibration()
    assert k["windows"] == 1 and k["checks"] >= 1
    payload = status_payload(bot, ledger, bot.s)
    assert payload["calibration"]["windows"] == 1


def test_fees_are_planned_at_the_app_rate_until_a_fill_shows_the_api_rate(ledger) -> None:
    from pmus.executor import Fill

    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    bot = Bot(settings(), ledger, gw, FakeSpot(), clock_fn=clock)
    market = gw.add(START)
    assert market.fee_coef == pytest.approx(0.11)
    assert bot.fee_rate_for(market) == pytest.approx(0.11)
    # 2 Up at 46c charged $0.05 (the first real fill): more than the API rate's $0.03.
    note = bot._note_fee(Fill(2, 0.46, 0.05, "o", "ORDER_STATE_FILLED", route="v2"), market)
    assert "more than the API fee rate" in note and bot.fee_rate_for(market) == pytest.approx(0.11)
    # Charged the API rate: plan with 0.0695 from then on.
    note = bot._note_fee(Fill(2, 0.46, 0.03, "o", "ORDER_STATE_FILLED", route="v1",
                              raw={"commissionsBasisPoints": "695"}), market)
    assert note.startswith("charged the API fee rate") and "695 bps" in note
    assert bot.fee_rate_for(market) == pytest.approx(0.0695)
    # A fill too small to tell the rates apart changes nothing.
    assert bot._note_fee(Fill(2, 0.95, 0.01, "o", "ORDER_STATE_FILLED", route="v1"), market) == "v1 order"
    assert bot.fee_rate_for(market) == pytest.approx(0.0695)
