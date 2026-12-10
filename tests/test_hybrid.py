"""Live prices in the loop, copy-mode staleness, the pre-send re-check,
resting orders (simulated and real), and the new status panels."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import TEST_KEY_ID, TEST_SECRET, settings
from pmus import auth, config, exchange, hybrid, runner
from pmus.copy_signal import CopySignal
from pmus.exchange import Balance
from pmus.executor import LiveExecutor, SafetyStop
from pmus.gateway import Quote
from pmus.http import HttpError
from pmus.ledger import Ledger
from pmus.runner import Bot
from pmus.spot import SpotReading
from pmus.status_server import down_fills, fee_tiers, price_bands, readiness, status_payload
from test_copy import FakeFeed
from test_runner import START, Clock, FakeGateway

WSLUG = "btc-updown-5m-2026-12-08-0715z"


class LiveSpot:
    """An instant feed (like spot.LiveSpotFeed): each read() may take the next scripted price."""

    instant = True

    def __init__(self, price=47_060.0, sigma=5e-5, history=None, script=None, calls=None, age=None) -> None:
        self.price, self._sigma, self.errors = price, sigma, {}
        self.age = age  # seconds since the newest price arrived (None: not reported)
        self.problem = None
        self.history = history or {}
        self.script = list(script or [])
        self.calls = calls if calls is not None else []

    def read(self) -> SpotReading:
        self.calls.append("spot")
        if self.script:
            self.price = self.script.pop(0)
        ages = {} if self.age is None else {"a": self.age, "b": self.age + 1.0}
        if self.problem:
            return SpotReading(None, {}, None, 0.0, self.problem)
        return SpotReading(self.price, {"a": self.price, "b": self.price}, 0.0, 0.0, None,
                           how={"a": "stream", "b": "rest"}, ages=ages)

    def sigma(self):
        return self._sigma

    def price_at(self, ts):
        best = None
        for t, p in sorted(self.history.items()):
            if t <= ts:
                best = p
        return best


class OrderedGateway(FakeGateway):
    def __init__(self, clock, calls) -> None:
        super().__init__(clock)
        self.calls = calls

    def quote(self, slug):
        self.calls.append("quote")
        return super().quote(slug)


def _chance_by_spot(monkeypatch, table: dict[float, float]) -> None:
    """Make the model's chance of Up a simple function of Bitcoin's price."""
    monkeypatch.setattr(runner.model, "up_chance", lambda spot, ptb, sigma, tau, basis=0.0: table[round(spot)])


def q(bid, ask, state="MARKET_STATE_OPEN") -> Quote:
    return Quote(bid, ask, 100.0, 100.0, state, 0.0)


# ------------------------------------------------- live prices in the loop

def test_live_prices_are_read_after_the_quote_and_again_just_before_sending(ledger) -> None:
    clock, calls = Clock(START + 100), []
    gw = OrderedGateway(clock, calls)
    gw.add(START)
    bot = Bot(settings(), ledger, gw, LiveSpot(calls=calls), clock_fn=clock)
    snap = bot.cycle()
    assert snap["action"] == "buy", snap["reason"]
    assert calls == ["quote", "spot", "spot"]  # decision after the quote, then the re-check
    assert bot.poll_period() == 1.0
    from test_runner import FakeSpot
    assert Bot(settings(), ledger, gw, FakeSpot(), clock_fn=clock).poll_period() == 2.0


def test_a_move_against_the_trade_while_deciding_cancels_it(ledger, monkeypatch) -> None:
    _chance_by_spot(monkeypatch, {47_060: 0.70, 47_000: 0.55})
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    bot = Bot(settings(), ledger, gw, LiveSpot(script=[47_060.0, 47_000.0]), clock_fn=clock)
    snap = bot.cycle()
    assert snap["action"] == "skip" and "moved against Up while deciding" in snap["reason"]
    assert ledger.trade_for_window(WSLUG) is None


def test_a_smaller_slip_lowers_the_limit_instead(ledger, monkeypatch) -> None:
    # 70% at 60c: limit 62c. Just before sending it's 67.5%: still clears 4c at
    # 60c, but not a cent higher, so the order goes out at 60c.
    _chance_by_spot(monkeypatch, {47_060: 0.70, 47_050: 0.675})
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    bot = Bot(settings(), ledger, gw, LiveSpot(script=[47_060.0, 47_050.0]), clock_fn=clock)
    snap = bot.cycle()
    assert snap["action"] == "buy" and snap["limit"] == pytest.approx(0.60) and "limit lowered" in snap["reason"]
    t = ledger.trade_for_window(WSLUG)
    assert t["limit_price"] == pytest.approx(0.60) and t["chance"] == pytest.approx(0.675)


def test_copy_mode_takes_off_what_bitcoins_move_since_the_paper_reading_cost(ledger, monkeypatch) -> None:
    # The practice bot said Up 70% five seconds ago, when Bitcoin was higher:
    # by the bot's model Up lost 10 points since, so 60% is left: no edge at 60c.
    _chance_by_spot(monkeypatch, {47_100: 0.80, 47_060: 0.70})
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    spot_feed = LiveSpot(history={START + 90: 47_100.0})
    up = CopySignal("Up", 0.70, 0.60, "practice bot bought Up at 60c", tick_ts=START + 95)
    bot = Bot(settings(strategy="copy_paper"), ledger, gw, spot_feed, clock_fn=clock, copy_feed=FakeFeed(up))
    snap = bot.cycle()
    assert snap["action"] == "skip" and snap["chances"] == {"Up": pytest.approx(0.60)}
    # A move in the side's favour isn't added: Down keeps the practice bot's 70%.
    down = CopySignal("Down", 0.70, 0.60, "practice bot bought Down at 60c", tick_ts=START + 95)
    gw.q = replace(gw.q, yes_bid=0.40, yes_ask=0.42)
    bot2 = Bot(settings(strategy="copy_paper"), Ledger(ledger.path.parent / "b.db"), gw, spot_feed,
               clock_fn=clock, copy_feed=FakeFeed(down))
    snap = bot2.cycle()
    assert snap["action"] == "buy" and snap["chance"] == pytest.approx(0.70), snap["reason"]
    # No record of Bitcoin back then: an old reading isn't trusted (fails closed)...
    gw.q = replace(gw.q, yes_bid=0.58, yes_ask=0.60)
    for tick in (START + 50, START + 92):
        old = CopySignal("Up", 0.80, 0.60, "x", tick_ts=tick)
        bot3 = Bot(settings(strategy="copy_paper"), Ledger(ledger.path.parent / f"c{tick}.db"), gw,
                   LiveSpot(history={START + 99: 47_060.0}), clock_fn=clock, copy_feed=FakeFeed(old))
        snap = bot3.cycle()
        assert snap["chances"] == {} and "can't tell how far Bitcoin has moved" in snap["reason"]
    # ...but one taken a moment ago is, and so is one in milliseconds.
    for tick in (START + 99.5, (START + 99.5) * 1000):
        fresh = CopySignal("Up", 0.80, 0.60, "x", tick_ts=tick)
        bot4 = Bot(settings(strategy="copy_paper"), Ledger(ledger.path.parent / f"d{int(tick)}.db"), gw,
                   LiveSpot(history={}), clock_fn=clock, copy_feed=FakeFeed(fresh))
        assert bot4.cycle()["chances"] == {"Up": pytest.approx(0.80)}
    # Without live prices (PMUS_PRICE_STREAMS=off) there's no history: as before, no correction.
    from test_runner import FakeSpot
    bot5 = Bot(settings(strategy="copy_paper"), Ledger(ledger.path.parent / "e.db"), gw, FakeSpot(),
               clock_fn=clock, copy_feed=FakeFeed(CopySignal("Up", 0.80, 0.60, "x", tick_ts=START + 50)))
    assert bot5.cycle()["chances"] == {"Up": pytest.approx(0.80)}
    # Down not allowed: copying a Down pick is refused, resting or not.
    bot6 = Bot(settings(strategy="copy_paper", allow_down=False, entry="hybrid"), Ledger(ledger.path.parent / "f.db"),
               gw, LiveSpot(), clock_fn=clock, copy_feed=FakeFeed(CopySignal("Down", 0.80, 0.60, "x", tick_ts=START + 99.5)))
    snap = bot6.cycle()
    assert snap["action"] == "skip" and "PMUS_ALLOW_DOWN=false" in snap["reason"]


def test_paper_tick_time_falls_back_to_its_age() -> None:
    from pmus.copy_signal import interpret
    from test_copy import _paper

    sig = interpret(_paper(side="Up", chance_up=0.8), START, "5m", now=START + 100.0)
    assert sig.tick_ts == pytest.approx(START + 97.0)  # tick_age_s 3.0
    sig = interpret(_paper(side="Up", chance_up=0.8, tick_ts=START + 90.0), START, "5m", now=START + 100.0)
    assert sig.tick_ts == pytest.approx(START + 90.0)


# ------------------------------------------------- the simulated comparison

def _step(sh, tau, quote, chances, wslug=WSLUG):
    return sh.step(wslug=wslug, start=START, tau=tau, quote=quote, chances=chances, fee_rate=0.11, tick=0.01,
                   min_qty=0.01)


def test_shadow_posts_moves_up_fills_when_the_ask_trades_below_and_settles(ledger) -> None:
    sh = hybrid.HybridShadow(settings(), ledger, Clock(START + 100))
    assert "posted Up at 58¢" in _step(sh, 200, q(0.58, 0.60), {"Up": 0.70, "Down": 0.30})
    assert "moving up to 59¢" in _step(sh, 190, q(0.59, 0.61), {"Up": 0.70, "Down": 0.30})
    assert "resting" in _step(sh, 185, q(0.59, 0.61), {"Up": 0.70, "Down": 0.30})
    assert "filled Up at 59¢" in _step(sh, 180, q(0.57, 0.58), {"Up": 0.70, "Down": 0.30})
    row = ledger.shadow_for_window(WSLUG)
    assert (row["state"], row["how"], row["fill_price"], row["fee_usd"], row["moves"]) == ("filled", "maker", 0.59, 0.0, 1)
    ledger.record_outcome(WSLUG, START, "Up", 1.0, 1.0)
    assert ledger.shadow_settle(START + 400) == 1
    s = ledger.shadow_summary()
    assert s["maker_fills"] == 1 and s["pnl_usd"] == pytest.approx(5 - 5 * 0.59)
    assert s["pnl_per_contract"] == pytest.approx(0.41) and s["maker_won"] == 1.0


def test_shadow_buys_at_the_ask_late_only_if_the_edge_after_the_fee_clears(ledger) -> None:
    sh = hybrid.HybridShadow(settings(), ledger, Clock(START + 100))
    _step(sh, 200, q(0.58, 0.60), {"Up": 0.70})
    # 85 s left, unfilled: 70% - 60c - 2.6c fee = 7.4c, over 4c.
    assert "at the ask 60¢" in _step(sh, 85, q(0.58, 0.60), {"Up": 0.70})
    row = ledger.shadow_for_window(WSLUG)
    assert (row["state"], row["fill_price"], row["fee_usd"]) == ("taker", 0.60, 0.13)
    other = "btc-updown-5m-2026-12-08-0720z"
    _step(sh, 200, q(0.58, 0.60), {"Up": 0.65}, wslug=other)
    assert "not filled" in _step(sh, 85, q(0.58, 0.60), {"Up": 0.65}, wslug=other)  # 2.4c after the fee
    assert ledger.shadow_for_window(other)["state"] == "unfilled"


def test_shadow_cancels_when_the_edge_goes_and_posts_again_later(ledger) -> None:
    sh = hybrid.HybridShadow(settings(), ledger, Clock(START + 100))
    _step(sh, 200, q(0.58, 0.60), {"Up": 0.70})
    assert "cancelled" in _step(sh, 180, q(0.58, 0.60), {"Up": 0.60})
    assert ledger.shadow_for_window(WSLUG) is None
    assert "posted" in _step(sh, 170, q(0.58, 0.60), {"Up": 0.70})
    assert "no resting order this window" in _step(sh, 85, q(0.58, 0.60), {"Up": 0.70}, wslug="w2")
    ledger.shadow_close_stale(START + 300)
    assert ledger.shadow_for_window(WSLUG)["state"] == "unfilled"


def test_pure_rules() -> None:
    s = settings()
    post, _ = hybrid.choose_post({"Up": 0.70, "Down": 0.30}, q(0.58, 0.60), 200, s)
    assert (post.side, post.price) == ("Up", 0.58) and post.edge == pytest.approx(0.12)
    # Down's bid is 1 - Yes ask.
    post, _ = hybrid.choose_post({"Up": 0.30, "Down": 0.70}, q(0.38, 0.40), 200, s)
    assert (post.side, post.price) == ("Down", 0.60)
    assert hybrid.choose_post({"Up": 0.70}, q(0.58, 0.60), 90, s)[0] is None
    assert "outside" in hybrid.choose_post({"Up": 0.50}, q(0.40, 0.45), 200, s)[1]
    assert hybrid.sim_fill("Down", 0.60, q(0.41, 0.43)) and not hybrid.sim_fill("Down", 0.60, q(0.40, 0.42))
    assert hybrid.keep_or_move("Up", 0.58, 0.70, q(0.58, 0.60, "MARKET_STATE_HALTED"), 200, s)[0] == "cancel"
    assert hybrid.size_for(settings(shares=10, max_trade_usd=5), 0.58, 0.01) == 8


# ------------------------------------------------- hybrid entry, dry run

def _hybrid_bot(ledger, clock, **over):
    gw = FakeGateway(clock)
    gw.add(START)
    return Bot(settings(entry="hybrid", **over), ledger, gw, LiveSpot(), clock_fn=clock), gw


def test_hybrid_dry_run_rests_at_the_bid_and_fills_without_a_fee(ledger) -> None:
    clock = Clock(START + 100)
    bot, gw = _hybrid_bot(ledger, clock)
    snap = bot.cycle()
    assert snap["action"] == "post", snap["reason"]
    t = ledger.trade_for_window(WSLUG)
    assert t["status"] == "resting" and t["limit_price"] == 0.58 and t["order_id"].startswith("sim-")
    clock.t += 1
    assert bot.cycle()["action"] == "resting"
    clock.t += 1
    gw.q = replace(gw.q, yes_bid=0.56, yes_ask=0.57)  # the ask traded below 58c
    bot.cycle()
    t = ledger.trade_for_window(WSLUG)
    assert (t["status"], t["qty_filled"], t["avg_price"], t["fee_usd"], t["entry_how"]) == ("open", 5, 0.58, 0.0, "maker")
    gw.add(START, status="MARKET_STATUS_RESOLVED", outcome="Up")
    clock.t = START + 330
    bot.settle_due()
    assert ledger.trade_for_window(WSLUG)["pnl_usd"] == pytest.approx(5 - 2.9)


def test_hybrid_dry_run_buys_at_the_ask_when_resting_time_is_up(ledger) -> None:
    clock = Clock(START + 100)
    bot, gw = _hybrid_bot(ledger, clock)
    bot.cycle()
    clock.t = START + 215  # 85 s left
    bot.cycle()
    t = ledger.trade_for_window(WSLUG)
    assert (t["status"], t["qty_filled"], t["avg_price"], t["fee_usd"], t["entry_how"]) == ("open", 5, 0.60, 0.13, "taker")
    assert t["order_id"] is None


def test_hybrid_never_starts_late_and_reposts_after_a_pause(ledger, monkeypatch) -> None:
    clock = Clock(START + 215)
    bot, gw = _hybrid_bot(ledger, clock)
    assert "no resting order this window" in bot.cycle()["reason"]
    assert ledger.trade_for_window(WSLUG) is None
    # Early in the next window: rest, lose the edge, wait, rest again.
    table = {47_060: 0.70}
    _chance_by_spot(monkeypatch, table)
    start2 = START + 300
    gw.add(start2)
    clock.t = start2 + 100
    w2 = "btc-updown-5m-2026-12-08-0720z"
    assert bot.cycle()["action"] == "post"
    table[47_060] = 0.60
    clock.t += 1
    assert "cancelled the resting Up buy" in bot.cycle()["reason"]
    assert ledger.trade_for_window(w2)["status"] == "resting" and ledger.trade_for_window(w2)["order_id"] is None
    table[47_060] = 0.70
    clock.t += 1
    assert "waiting a moment" in bot.cycle()["reason"]
    clock.t += 3
    assert bot.cycle()["action"] == "post"


# ------------------------------------------------- hybrid entry, real orders

class HybridExchange:
    """A fake Polymarket US account for resting orders and the taker remainder."""

    last_server_time = None

    def __init__(self) -> None:
        self.posts: list[tuple] = []
        self.cancels: list[str] = []
        self.cancel_alls: list = []
        self.iocs: list[tuple] = []
        self.orders: dict[str, dict] = {}
        self.net = 0.0
        self.cost = 0.0
        self.post_error: Exception | None = None
        self.ioc_price = 0.60

    def balance(self):
        return Balance(500.0, 480.0, "USD")

    def cancel_all(self, slugs=None):
        self.cancel_alls.append(slugs)
        for o in self.orders.values():
            if o["state"] in ("ORDER_STATE_NEW", "ORDER_STATE_PARTIALLY_FILLED"):
                o["state"] = "ORDER_STATE_CANCELED"
        return []

    def _post(self, side, slug, price, qty, expires_at):
        self.posts.append((slug, side, price, qty, expires_at))
        if self.post_error:
            raise self.post_error
        oid = f"r{len(self.posts)}"
        self.orders[oid] = {"state": "ORDER_STATE_NEW", "cumQuantity": "0"}
        return {"id": oid}

    def post_buy_yes(self, slug, price, qty, expires_at, tick=0.01):
        return self._post("Up", slug, price, qty, expires_at)

    def post_buy_no(self, slug, price, qty, expires_at, tick=0.01):
        return self._post("Down", slug, price, qty, expires_at)

    def fill(self, oid, qty, price) -> None:
        o = self.orders[oid]
        o["cumQuantity"] = str(float(o["cumQuantity"]) + qty)
        o["state"] = "ORDER_STATE_PARTIALLY_FILLED"
        self.net += qty
        self.cost += qty * price

    def order(self, oid):
        return self.orders[oid]

    def cancel_order(self, oid, slug):
        self.cancels.append(oid)
        if self.orders[oid]["state"] in ("ORDER_STATE_NEW", "ORDER_STATE_PARTIALLY_FILLED"):
            self.orders[oid]["state"] = "ORDER_STATE_CANCELED"

    def position(self, slug):
        return {"netPositionDecimal": str(self.net), "cost": {"value": str(round(self.cost, 6)), "currency": "USD"}}

    def net_position(self, slug):
        return self.net

    def create_buy_yes_ioc(self, slug, yes_price, qty, tick=0.01):
        self.iocs.append((slug, "Up", yes_price, qty))
        self.net += qty
        self.cost += qty * self.ioc_price
        self.orders["ioc"] = {"state": "ORDER_STATE_FILLED", "cumQuantity": str(qty),
                              "avgPx": {"value": str(self.ioc_price)},
                              "commissionNotionalTotalCollected": {"value": "0.05"}}
        return {"id": "ioc"}


def _live_hybrid(ledger, clock, ex, **over):
    gw = FakeGateway(clock)
    gw.add(START)
    ledger.set("armed", True)
    s = settings(mode="live", key_id="k", secret_key="s", entry="hybrid", shares=2, max_trade_usd=2, **over)
    bot = Bot(s, ledger, gw, LiveSpot(), exchange=ex, live_executor=LiveExecutor(ex, sleep=lambda x: None),
              live_venue=hybrid.LiveVenue(ex, sleep=lambda x: None, poll_limit=2), clock_fn=clock)
    bot.startup()
    assert bot.effective_mode() == "live"
    return bot, gw


def test_real_resting_order_partial_fill_then_the_rest_at_the_ask(ledger) -> None:
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    assert bot.cycle()["action"] == "post"
    assert ex.posts == [("cpc-1796714100", "Up", 0.58, 2.0, START + 300 - 60)]
    ex.fill("r1", 1, 0.58)
    clock.t += 1
    assert bot.cycle()["action"] == "resting"
    t = ledger.trade_for_window(WSLUG)
    assert (t["status"], t["qty_filled"], t["avg_price"], t["fee_usd"]) == ("resting", 1.0, 0.58, 0.0)
    clock.t = START + 215  # time's up: cancel, buy the other contract at the ask
    bot.cycle()
    assert ex.cancels == ["r1"] and ex.iocs and ex.iocs[0][3] == 1.0
    t = ledger.trade_for_window(WSLUG)
    assert (t["status"], t["qty_filled"], t["entry_how"]) == ("open", 2.0, "maker+taker")
    assert t["cost_usd"] == pytest.approx(1.18) and t["fee_usd"] == pytest.approx(0.05)
    assert t["avg_price"] == pytest.approx(0.59)


def test_real_resting_order_full_fill_has_no_fee_and_is_checked_against_the_account(ledger) -> None:
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    bot.cycle()
    ex.fill("r1", 2, 0.58)
    ex.orders["r1"]["state"] = "ORDER_STATE_FILLED"
    clock.t += 1
    bot.cycle()
    t = ledger.trade_for_window(WSLUG)
    assert (t["status"], t["qty_filled"], t["avg_price"], t["fee_usd"], t["entry_how"]) == ("open", 2.0, 0.58, 0.0, "maker")
    # The account holding more expensive contracts than the order's price stops everything.
    ledger2 = Ledger(ledger.path.parent / "x.db")
    ex2 = HybridExchange()
    bot2, _ = _live_hybrid(ledger2, Clock(START + 100), ex2)
    bot2.cycle()
    ex2.fill("r1", 2, 0.70)
    bot2.cycle()
    assert ledger2.trade_for_window(WSLUG)["status"] == "uncertain" and "until you resume" in bot2.risk.halted()


def test_refused_resting_orders_free_the_window_and_three_in_a_row_mean_taker(ledger) -> None:
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    ex.post_error = HttpError("POST /v1/orders: HTTP 400 would cross", 400)
    for _ in range(3):
        snap = bot.cycle()
        assert "refused" in snap["reason"] and ledger.trade_for_window(WSLUG) is None
        clock.t += 1
    assert bot._maker_off and "refused 3 resting orders" in bot._maker_off
    snap = bot.cycle()
    assert snap["action"] == "buy" and ex.iocs  # back to buying at the ask
    assert bot.risk.halted() is None


def test_an_unconfirmed_resting_order_stops_trading_and_the_market_keeps_being_swept(ledger) -> None:
    # A post that timed out may still land on the book after the bot cancelled
    # the market: no second post, a halt, and the market is cancelled again
    # every few seconds until the window ends.
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    ex.post_error = HttpError("timed out")
    snap = bot.cycle()
    assert "not confirmed" in snap["reason"] and ex.cancel_alls[-1] == ["cpc-1796714100"]
    t = ledger.trade_for_window(WSLUG)
    assert t["status"] == "uncertain" and "until you resume" in bot.risk.halted()
    sweeps = len(ex.cancel_alls)
    for _ in range(12):
        clock.t += 1
        bot.cycle()
    assert len(ex.posts) == 1 and len(ex.cancel_alls) >= sweeps + 2
    clock.t = START + 310
    n = len(ex.cancel_alls)
    bot.cycle()
    assert len(ex.cancel_alls) == n  # window over: sweeping stops


def test_disarming_cancels_a_real_resting_order_at_once(ledger) -> None:
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    bot.cycle()
    ledger.set("armed", False)
    clock.t += 1
    snap = bot.cycle()
    assert "disarmed" in snap["reason"] and ex.cancels == ["r1"]
    assert ledger.trade_for_window(WSLUG)["status"] == "unfilled" and not ex.iocs


def test_a_restart_cancels_and_closes_out_resting_orders(ledger) -> None:
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    bot.cycle()
    ex.fill("r1", 1, 0.58)
    bot2, _ = _live_hybrid(ledger, clock, ex)  # same database: a restart
    t = ledger.trade_for_window(WSLUG)
    assert (t["status"], t["qty_filled"]) == ("open", 1.0) and ex.cancels == ["r1"]


def test_stopping_the_bot_leaves_no_resting_order(ledger) -> None:
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    bot.stop_requested = False

    def one_cycle_then_stop(seconds):
        bot.stop_requested = True

    bot.run(sleep=one_cycle_then_stop, started=True)
    assert ex.cancels == ["r1"] and ledger.trade_for_window(WSLUG)["status"] == "unfilled"


def test_resting_stake_counts_against_the_daily_limit(ledger) -> None:
    from pmus.risk import Risk

    tid = ledger.begin_trade(window_slug="w", market_slug="m", window_start=START, window_end=START + 300,
                             mode="dry_run", side="Up", book_side="BID", limit_price=0.6, yes_price=0.6,
                             qty_requested=10, idempotency_key="k")
    ledger.update_trade(tid, status="resting")
    r = Risk(settings(daily_loss_limit_usd=8, max_trade_usd=10), ledger, clock_fn=lambda: START + 100)
    assert not r.entry("dry_run", 0.5, 0.01).ok   # 6.00 resting + 2.50 + fee > 8
    assert r.entry("dry_run", 0.2, 0.01).ok


# ------------------------------------------------- exchange calls

def _ex(http) -> exchange.Exchange:
    return exchange.Exchange(http, auth.Signer(TEST_KEY_ID, TEST_SECRET))


def test_resting_order_payloads_and_single_cancel(http, transport) -> None:
    transport.on("POST", exchange.API + "/v1/orders", {"id": "r9"})
    ex = _ex(http)
    assert ex.post_buy_yes("cpc-x", 0.58, 2, START + 240)["id"] == "r9"
    body = json.loads(transport.calls[-1]["body"])
    assert body == {"marketSlug": "cpc-x", "intent": "ORDER_INTENT_BUY_LONG", "type": "ORDER_TYPE_LIMIT",
                    "price": {"value": "0.58", "currency": "USD"}, "quantity": 2.0,
                    "tif": "TIME_IN_FORCE_GOOD_TILL_DATE", "goodTillTime": "2026-12-08T07:19:00Z",
                    "participateDontInitiate": True, "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC"}
    ex.post_buy_no("cpc-x", 0.60, 2, START + 240)
    body = json.loads(transport.calls[-1]["body"])
    assert body["intent"] == "ORDER_INTENT_BUY_SHORT" and body["price"]["value"] == "0.40"  # Yes terms
    transport.on("POST", exchange.API + "/v1/order/r9/cancel", {})
    ex.cancel_order("r9", "cpc-x")
    assert transport.calls[-1]["url"].endswith("/v1/order/r9/cancel")
    assert json.loads(transport.calls[-1]["body"]) == {"marketSlug": "cpc-x"}


def test_a_rejected_resting_order_is_a_refusal(http, transport) -> None:
    transport.on("POST", exchange.API + "/v1/orders",
                 {"id": "", "executions": [{"type": "EXECUTION_TYPE_REJECTED",
                                            "orderRejectReason": "ORD_REJECT_REASON_PRICE_OUT_OF_BOUNDS"}]})
    venue = hybrid.LiveVenue(_ex(http), sleep=lambda s: None)
    from test_trading import MARKET
    with pytest.raises(hybrid.Refused):
        venue.post("Up", 0.58, 2, MARKET, START + 240)


def test_live_taker_checks_only_its_own_part_of_the_position() -> None:
    from test_trading import MARKET, FakeExchange, _decision
    # 2 already held for $1.16; this order adds 5 for $2.99: 59.8c each, under the 60c limit.
    ex = FakeExchange(net=7, cost=4.15)
    f = LiveExecutor(ex, sleep=lambda s: None, poll_limit=3).buy(_decision(), MARKET, 5, "k", prior_qty=2,
                                                                 prior_cost=1.16)
    assert f.filled == 5 and f.avg_price == pytest.approx(0.59)  # the order's own average, believable
    with pytest.raises(SafetyStop):
        LiveExecutor(FakeExchange(net=7, cost=4.40), sleep=lambda s: None, poll_limit=3).buy(
            _decision(), MARKET, 5, "k", prior_qty=2, prior_cost=1.16)


# ------------------------------------------------- settings and the status page

def test_new_settings_have_safe_defaults(tmp_path: Path) -> None:
    s, errors = config.load(home=tmp_path, environ={})
    assert errors == [] and s.entry == "taker" and s.price_streams and s.poll_seconds == 1.0
    assert (s.maker_take_seconds, s.maker_edge_min) == (90.0, 0.04)
    s, errors = config.load(home=tmp_path, environ={"PMUS_ENTRY": "yolo", "PMUS_PRICE_STREAMS": "off",
                                                     "PMUS_MAKER_TAKE_SECONDS": "30"})
    assert s.entry == "taker" and not s.price_streams and s.maker_take_seconds == 60.0 and len(errors) == 2
    assert "PMUS_ENTRY=taker" in config.DEFAULT_CONFIG and "PMUS_PRICE_STREAMS=on" in config.DEFAULT_CONFIG


def _filled(ledger, n, *, side="Up", price=0.46, qty=2, fee=0.05, pnl=None, outcome=None, how="taker", start=START):
    for i in range(n):
        tid = ledger.begin_trade(window_slug=f"t{start}-{side}-{price}-{i}", market_slug="m", window_start=start,
                                 window_end=start + 300, mode="live", side=side, book_side="BID",
                                 limit_price=price, yes_price=price, qty_requested=qty, idempotency_key="k",
                                 opened_ts=start + i)
        fields = dict(status="open", qty_filled=qty, avg_price=price, cost_usd=qty * price, fee_usd=fee,
                      entry_how=how)
        if pnl is not None:
            fields.update(status="settled", pnl_usd=pnl, outcome=outcome, settled_ts=start + 300 + i)
        ledger.update_trade(tid, **fields)


def test_fee_tiers_down_fills_bands_and_readiness(ledger) -> None:
    s = settings(shares=2)
    _filled(ledger, 2, price=0.46, fee=0.05, pnl=-0.97, outcome="Down")         # app rate (0.11)
    _filled(ledger, 1, price=0.46, fee=0.03, pnl=1.05, outcome="Up", start=START + 300)  # API rate (0.0695)
    _filled(ledger, 1, price=0.58, fee=0.0, how="maker", start=START + 600)
    tiers = fee_tiers(ledger, s)
    assert (tiers["app"], tiers["api"], tiers["maker"]) == (2, 1, 1)
    assert down_fills(ledger)["count"] == 0
    _filled(ledger, 1, side="Down", price=0.62, start=START + 900)
    assert down_fills(ledger)["count"] == 1 and down_fills(ledger)["first_price"] == 0.62
    bands = price_bands(ledger, "live")
    assert bands[0]["n"] == 3 and bands[0]["won"] == pytest.approx(1 / 3, abs=1e-4)
    r = readiness(ledger, s)
    assert not r["ready"] and r["trades"] == 3 and "not yet" in r["verdict"]
    assert [c["ok"] for c in r["checks"]] == [False, False, False, False]


def test_status_payload_has_the_new_panels(ledger) -> None:
    clock = Clock(START + 100)
    bot, gw = _hybrid_bot(ledger, clock)
    bot.startup()
    bot.cycle()
    p = status_payload(bot, ledger, bot.s)
    assert p["hybrid"]["entry"] == "hybrid" and p["hybrid"]["shadow"]["posted"] == 1
    assert p["readiness"]["verdict"].startswith("not yet") and p["down_fills"]["count"] == 0
    assert p["snapshot"]["spot_how"] == {"a": "stream", "b": "rest"}
    assert json.dumps(p, default=str)


def test_copy_mode_rests_only_the_copied_side_and_cancels_when_the_pick_goes(ledger) -> None:
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    gw.q = replace(gw.q, yes_bid=0.38, yes_ask=0.40)   # Down's bid is 60c
    feed = FakeFeed(CopySignal("Down", 0.70, 0.62, "practice bot bought Down at 62c", tick_ts=START + 99))
    bot = Bot(settings(strategy="copy_paper", entry="hybrid"), ledger, gw, LiveSpot(), clock_fn=clock,
              copy_feed=feed)
    snap = bot.cycle()
    assert snap["action"] == "post" and snap["side"] == "Down" and snap["price"] == pytest.approx(0.60)
    feed.sig = CopySignal(None, None, None, "the practice bot's prices are stale or degraded")
    clock.t += 1
    snap = bot.cycle()
    assert "cancelled the resting Down buy" in snap["reason"] and "no chance" in snap["reason"]
    assert ledger.shadow_for_window(WSLUG) is None  # the comparison let go too


def test_a_resting_order_the_exchange_did_not_keep_is_a_refusal(ledger) -> None:
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    original = ex._post

    def post_then_reject(*args):
        out = original(*args)
        ex.orders[out["id"]]["state"] = "ORDER_STATE_REJECTED"  # would have crossed
        return out

    ex._post = post_then_reject
    snap = bot.cycle()
    assert "didn't keep the resting order (rejected)" in snap["reason"]
    assert ledger.trade_for_window(WSLUG) is None and bot._maker_refusals == 1



# ------------------------------------------------- the review's findings, fixed

def test_decisions_need_a_new_enough_bitcoin_price(ledger) -> None:
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    bot = Bot(settings(), ledger, gw, LiveSpot(age=2.6), clock_fn=clock)
    assert "newest Bitcoin price is 2.6s old" in bot.cycle()["reason"]
    bot.spot.age = 0.3
    assert bot.cycle()["action"] == "buy"


class Boom(Exception):
    pass


def test_an_interrupted_buy_of_the_rest_is_never_sent_twice(ledger) -> None:
    # Any error while buying the rest at the ask: stop, mark it, never resend.
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    bot.cycle()
    original = ex.create_buy_yes_ioc

    def flaky(*args, **kw):
        original(*args, **kw)  # it reached the exchange...
        raise Boom("IncompleteRead")  # ...but the reply was garbled

    ex.create_buy_yes_ioc = flaky
    clock.t = START + 215
    snap = bot.cycle()
    assert "stopped for safety" in snap["reason"] and len(ex.iocs) == 1
    t = ledger.trade_for_window(WSLUG)
    assert t["status"] == "uncertain" and "until you resume" in bot.risk.halted()
    for _ in range(5):
        clock.t += 1
        bot.cycle()
    assert len(ex.iocs) == 1 and ex.cancel_alls  # never resent; the market was swept


def test_ctrl_c_while_buying_the_rest_is_flagged_at_the_next_start(ledger) -> None:
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    bot.cycle()
    original = ex.create_buy_yes_ioc

    def interrupted(*args, **kw):
        original(*args, **kw)
        raise KeyboardInterrupt

    ex.create_buy_yes_ioc = interrupted
    clock.t = START + 215
    with pytest.raises(KeyboardInterrupt):
        bot.cycle()
    assert ledger.trade_for_window(WSLUG)["status"] == "pending"
    bot.shutdown()
    assert ledger.trade_for_window(WSLUG)["status"] == "pending" and ex.cancel_alls[-1] == ["cpc-1796714100"]
    bot2, _ = _live_hybrid(ledger, clock, ex)  # restart
    assert ledger.trade_for_window(WSLUG)["status"] == "uncertain" and "until you resume" in bot2.risk.halted()


@pytest.mark.parametrize("trouble", ["price", "quote", "market", "disarm"])
def test_a_resting_order_comes_off_the_book_when_the_bot_cant_look_after_it(ledger, trouble) -> None:
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    assert bot.cycle()["action"] == "post"
    clock.t += 1
    if trouble == "price":
        bot.spot.problem = "exchange prices disagree by $80.00"
    elif trouble == "quote":
        gw.q = None
        gw.quote = lambda slug: None
    elif trouble == "market":
        def down(start, refresh=False):
            raise HttpError("gateway down")
        gw.market = down
    else:
        ledger.set("armed", False)
        bot.spot.problem = "exchange prices disagree by $80.00"  # and the data is bad too
    if trouble == "market":
        with pytest.raises(HttpError):
            bot.cycle()
    else:
        bot.cycle()
    assert ex.cancels == ["r1"]
    t = ledger.trade_for_window(WSLUG)
    if trouble == "disarm":
        assert t["status"] == "unfilled"
    else:
        assert t["status"] == "resting" and t["order_id"] is None  # may rest again once data is back


def test_a_safety_stop_while_resting_takes_the_market_off_the_book(ledger) -> None:
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    bot.cycle()
    ex.fill("r1", 1, 0.58)
    ex.position = lambda slug: (_ for _ in ()).throw(HttpError("positions unavailable"))
    clock.t += 1
    snap = bot.cycle()
    assert "stopped for safety" in snap["reason"] and ex.cancel_alls[-1] == ["cpc-1796714100"]
    assert ledger.trade_for_window(WSLUG)["status"] == "uncertain"
    assert ex.orders["r1"]["state"] == "ORDER_STATE_CANCELED"


def test_more_contracts_held_than_the_trade_asked_for_stops_everything(ledger) -> None:
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    bot.cycle()
    ex.fill("r1", 1, 0.58)
    ex.net, ex.cost = 3.0, 1.74  # an unknown order filled too
    clock.t += 1
    bot.cycle()
    t = ledger.trade_for_window(WSLUG)
    assert t["status"] == "uncertain" and "more than this trade's 2" in t["note"]


def test_ctrl_c_while_moving_a_resting_order_leaves_nothing_unknown(ledger) -> None:
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    bot.cycle()
    original = ex._post

    def interrupted(*args):
        original(*args)
        raise KeyboardInterrupt

    ex._post = interrupted
    gw.q = replace(gw.q, yes_bid=0.59, yes_ask=0.61)  # outbid: move up to 59c
    clock.t += 1
    with pytest.raises(KeyboardInterrupt):
        bot.cycle()
    assert ledger.trade_for_window(WSLUG)["status"] == "pending"
    bot.shutdown()
    assert ex.orders["r2"]["state"] == "ORDER_STATE_CANCELED"  # swept off the book at stop
    bot2, _ = _live_hybrid(ledger, clock, ex)
    assert ledger.trade_for_window(WSLUG)["status"] == "uncertain"


def test_one_broken_resting_row_doesnt_stop_every_cycle(ledger) -> None:
    clock = Clock(START + 400)
    gw = FakeGateway(clock)
    gw.add(START + 300)
    tid = ledger.begin_trade(window_slug="old", market_slug="m-old", window_start=START, window_end=START + 300,
                             mode="dry_run", side="Up", book_side="BID", limit_price=0.58, yes_price=0.58,
                             qty_requested=5, idempotency_key="k")
    ledger.update_trade(tid, status="resting", order_id="sim-404")
    bot = Bot(settings(), ledger, gw, LiveSpot(), clock_fn=clock)

    def broken(oid, slug):
        raise Boom("corrupt row")

    bot.sim_venue.cancel = broken
    snap = bot.cycle()
    assert snap["action"] == "buy"  # the new window still trades
    assert ledger.trade_for_window("old")["status"] == "failed"


def test_a_fresh_but_set_aside_exchange_doesnt_make_old_prices_look_new(ledger) -> None:
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)

    class Mixed(LiveSpot):
        def read(self):
            p = self.price
            return SpotReading(p, {"a": p, "b": p, "c": p, "d": p + 80}, 0.0, 0.0, None, set_aside=("d",),
                               ages={"a": 2.8, "b": 2.8, "c": 2.8, "d": 0.1}, how={"a": "rest", "b": "rest", "c": "rest"})

    bot = Bot(settings(), ledger, gw, Mixed(), clock_fn=clock)
    assert "newest Bitcoin price is 2.8s old" in bot.cycle()["reason"]


def test_a_resting_order_that_cant_be_recorded_is_cancelled_and_stops_trading(ledger) -> None:
    import sqlite3

    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    original = bot._set_blob

    def failing(tid, **fields):
        if "max_price" in fields:
            raise sqlite3.OperationalError("database is locked")
        return original(tid, **fields)

    bot._set_blob = failing
    snap = bot.cycle()
    assert "stopped for safety" in snap["reason"] and ex.cancels == ["r1"]
    assert ledger.trade_for_window(WSLUG)["status"] == "uncertain" and bot.risk.halted()


def test_a_placement_left_unfinished_is_caught_on_the_next_cycle(ledger) -> None:
    clock = Clock(START + 400)
    gw = FakeGateway(clock)
    gw.add(START + 300)
    ex = HybridExchange()
    ledger.set("armed", True)
    bot = Bot(settings(mode="live", key_id="k", secret_key="s"), ledger, gw, LiveSpot(), exchange=ex,
              live_executor=LiveExecutor(ex, sleep=lambda x: None), clock_fn=clock)
    bot.startup()
    ledger.begin_trade(window_slug="btc-updown-5m-2026-12-08-0720z", market_slug="cpc-1796714400",
                       window_start=START + 300, window_end=START + 600, mode="live", side="Up", book_side="BID",
                       limit_price=0.6, yes_price=0.6, qty_requested=2, idempotency_key="k")
    clock.t += 1
    snap = bot.cycle()
    assert ledger.trade_for_window("btc-updown-5m-2026-12-08-0720z")["status"] == "uncertain"
    assert "never finished being recorded" in bot.risk.halted() and ex.cancel_alls[-1] == ["cpc-1796714400"]


def test_after_a_failed_buy_at_the_ask_the_owners_own_orders_are_left_alone(ledger) -> None:
    # An immediate-or-cancel order can't rest, so there's nothing to keep sweeping.
    clock, ex = Clock(START + 100), HybridExchange()
    bot, gw = _live_hybrid(ledger, clock, ex)
    bot.cycle()
    original = ex.create_buy_yes_ioc

    def flaky(*args, **kw):
        original(*args, **kw)
        raise Boom("IncompleteRead")

    ex.create_buy_yes_ioc = flaky
    clock.t = START + 215
    bot.cycle()
    n = len(ex.cancel_alls)
    for _ in range(12):
        clock.t += 1
        bot.cycle()
    assert len(ex.cancel_alls) == n
