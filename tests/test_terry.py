"""terrycalls.com monitor: parsing, storing, scoring (no network)."""
from __future__ import annotations

import pytest

from pmus import terry

WINDOWS = {"windows": [
    {"slug": "cpc-btc-updown-5m-2026-12-10-0530z", "h": "5m", "ts": 1000, "result": "down", "first": "down",
     "first_p": 0.80, "first_ask": 0.78, "first_left": 175, "first_right": True, "last": "down", "last_p": 0.8,
     "last_right": True, "lock": "down", "lock_p": 0.965, "lock_right": True},
    {"slug": "cpc-btc-updown-5m-2026-12-10-0525z", "h": "5m", "ts": 1100, "result": "down", "first": "up",
     "first_p": 0.78, "first_ask": 0.77, "first_left": 210, "first_right": False, "last": "down",
     "last_p": 0.85, "last_right": True, "lock": None},
    {"slug": "unsettled", "h": "5m", "ts": 1200, "result": None, "first": "up"},
]}
RECORD = {"version": "terry-us-v30.2-tick", "version_started_at": 900, "trades": 93, "wins": 81, "pnl": 114.89,
          "worst": -49.84, "edge": {"win_rate": 0.871, "breakeven": 0.8409, "low": 0.7879, "high": 0.9246,
                                    "avg_win": 6.54, "avg_loss": -34.59}}


class Http:
    def __init__(self, fail=False):
        self.fail, self.urls = fail, []

    def get_json(self, url):
        self.urls.append(url)
        if self.fail:
            from pmus.http import HttpError
            raise HttpError("blocked", 403)
        return WINDOWS if "/windows" in url else RECORD


def test_parse_and_score(ledger) -> None:
    m = terry.TerryMonitor(ledger, Http(), clock_fn=lambda: 950.0)
    m.maybe_poll()
    m.maybe_poll()  # within 10 minutes: no second read
    assert len(m.http.urls) == 2 and m.error is None
    s = terry.summary(ledger)
    d = s["desks"]["5m"]
    assert d["windows"] == 2 and d["first_right"] == 0.5 and d["first_p"] == pytest.approx(0.79)
    assert d["first_ask"] == pytest.approx(0.775) and d["lock_n"] == 1 and d["lock_right"] == 1.0
    assert s["record"]["trades"] == 93 and s["record"]["breakeven"] == pytest.approx(0.8409)


def test_compares_with_the_bots_own_trades(ledger) -> None:
    from test_hybrid import _filled
    terry.TerryMonitor(ledger, Http(), clock_fn=lambda: 950.0).maybe_poll()
    _filled(ledger, 1, side="Down", price=0.78, fee=0.03, pnl=0.41, outcome="Down")
    with ledger._db() as db:
        db.execute("UPDATE trades SET market_slug = 'cpc-btc-updown-5m-2026-12-10-0530z'")
    v = terry.summary(ledger)["vs_bot"]
    assert v["windows"] == 1 and v["agree"] == 1 and v["bot_won_when_agree"] == 1.0


def test_a_failed_read_is_reported_not_raised(ledger) -> None:
    m = terry.TerryMonitor(ledger, Http(fail=True), clock_fn=lambda: 950.0)
    m.maybe_poll()
    assert "blocked" in m.error and terry.summary(ledger, m.error)["desks"] == {}


def test_copy_terry_simulation(ledger) -> None:
    from conftest import settings
    from pmus.gateway import Quote

    class LiveHttp:
        def __init__(self):
            self.n = 0
        def get_json(self, url):
            self.n += 1
            return {"live_lean": [{"h": "15m", "slug": "x", "first": "up"},
                                  {"h": "5m", "slug": "cpc-m1", "first": "down", "last": "down"}]}

    now = [1000.0]
    live = terry.TerryLive(LiveHttp(), clock_fn=lambda: now[0])
    s = settings(shares=2, max_trade_usd=2)
    q = Quote(0.30, 0.32, 100, 100, "MARKET_STATE_OPEN", 0.0)     # Down costs 70c
    terry.sim_step(ledger, live, s, market_slug="cpc-m1", wslug="w1", quote=q, tau=200, fee_rate=0.0695, now=now[0])
    live.maybe_poll()
    assert live.call == {"slug": "cpc-m1", "side": "Down", "last": "Down", "seen_at": 1000.0}
    live.maybe_poll()
    assert live.http.n == 1                                         # call in: no more reads
    terry.sim_step(ledger, live, s, market_slug="cpc-m1", wslug="w1", quote=q, tau=190, fee_rate=0.0695, now=1001)
    r = ledger.terry_sim("cpc-m1")
    assert (r["side"], r["price"], r["qty"], r["fee_usd"], r["bought"]) == ("Down", 0.70, 2.0, 0.03, 1)
    ledger.record_outcome("w1", 0, "Down", 1, 1)
    assert ledger.terry_sim_settle() == 1
    out = terry.sim_summary(ledger)
    assert out["n"] == 1 and out["pnl_usd"] == pytest.approx(0.57) and out["won"] == 1.0
    # A call outside the bot's 50-95c range is counted, not bought.
    live.call = {"slug": "cpc-m2", "side": "Up", "seen_at": 1100.0}
    terry.sim_step(ledger, live, s, market_slug="cpc-m2", wslug="w2", quote=Quote(0.96, 0.97, 1, 1, "MARKET_STATE_OPEN", 0.0),
                   tau=150, fee_rate=0.0695, now=1101)
    assert ledger.terry_sim("cpc-m2")["bought"] == 0 and terry.sim_summary(ledger)["outside_range"] == 1


def test_real_bot_copies_terrys_first_call(ledger) -> None:
    from dataclasses import replace
    from conftest import settings
    from pmus.runner import Bot
    from test_hybrid import LiveSpot
    from test_runner import START, Clock, FakeGateway

    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    bot = Bot(settings(strategy="copy_terry", terry_need_move=False), ledger, gw, LiveSpot(), clock_fn=clock)
    assert bot.copy_feed is None and bot.terry_live.every == 5.0
    snap = bot.cycle()
    assert snap["action"] == "skip" and "no call yet" in snap["reason"]
    assert bot.terry_live.want_slug == "cpc-1796714100"
    bot.terry_live.call = {"slug": "cpc-1796714100", "side": "Down", "seen_at": START + 100}
    gw.q = replace(gw.q, yes_bid=0.30, yes_ask=0.32)          # Down costs 70c
    clock.t += 1
    snap = bot.cycle()
    assert snap["action"] == "buy" and "Terry" in snap["reason"]
    t = ledger.trade_for_window("btc-updown-5m-2026-12-08-0715z")
    assert (t["side"], t["status"], t["avg_price"], t["limit_price"]) == ("Down", "open", 0.70, 0.72)
    assert ledger.terry_sim("cpc-1796714100")["price"] == 0.70      # the simulation saw the same price


def _move_bot(ledger, moves):
    """A copy-Terry bot whose 30-second Bitcoin move is taken from ``moves`` (one per cycle)."""
    from dataclasses import replace
    from conftest import settings
    from pmus.runner import Bot
    from test_hybrid import LiveSpot
    from test_runner import START, Clock, FakeGateway

    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    spot = LiveSpot()
    seq = list(moves)

    def price_at(ts):
        if not seq or seq[0] is None:
            return None
        return 47_000.0 + (seq[0] if ts >= clock.t - 1 else 0.0)
    spot.price_at = price_at
    bot = Bot(settings(strategy="copy_terry"), ledger, gw, spot, clock_fn=clock)
    bot.terry_live.call = {"slug": "cpc-1796714100", "side": "Down", "seen_at": START + 100}
    gw.q = replace(gw.q, yes_bid=0.30, yes_ask=0.32)          # Down costs 70c

    def cycle():
        snap = bot.cycle()
        clock.t += 1
        if seq:
            seq.pop(0)
        return snap
    return cycle


def test_idea_22_buys_terrys_call_when_bitcoin_moved_his_way(ledger) -> None:
    snap = _move_bot(ledger, [-40.0])()                        # Down call, Bitcoin fell $40
    assert snap["action"] == "buy" and "moving his way" in snap["reason"]
    assert ledger.trade_for_window("btc-updown-5m-2026-12-08-0715z")["side"] == "Down"


def test_idea_22_skips_the_window_when_bitcoin_moved_against_him(ledger) -> None:
    cycle = _move_bot(ledger, [25.0, -60.0])                  # rose $25 against Down, then fell
    snap = cycle()
    assert snap["action"] == "skip" and "against his Down call" in snap["reason"]
    snap = cycle()                                            # judged once per window, like the simulation
    assert snap["action"] == "skip" and "against his Down call" in snap["reason"]
    assert ledger.trade_for_window("btc-updown-5m-2026-12-08-0715z") is None


def test_idea_22_fails_closed_without_price_history(ledger) -> None:
    snap = _move_bot(ledger, [None])()
    assert snap["action"] == "skip" and "no 30-second Bitcoin price history" in snap["reason"]


def test_idea_22_setting_defaults_on_and_can_be_turned_off() -> None:
    from pmus.config import load
    s, errors = load(environ={})
    assert s.terry_need_move is True
    s, errors = load(environ={"PMUS_TERRY_NEED_MOVE": "off"})
    assert s.terry_need_move is False


def test_copy_terry_skips_prices_outside_the_range(ledger) -> None:
    from conftest import settings
    from pmus.gateway import Quote
    s = settings(strategy="copy_terry")
    call = {"slug": "m", "side": "Up", "seen_at": 0.0}
    d = terry.decision(call, "m", Quote(0.96, 0.97, 1, 1, "MARKET_STATE_OPEN", 0.0), 200, s, 10.0)
    assert d.action == "skip" and "outside" in d.reason
    d = terry.decision(call, "m", Quote(0.80, 0.81, 1, 1, "MARKET_STATE_OPEN", 0.0), 200, s, 100.0)
    assert d.action == "skip" and "too long ago" in d.reason


def test_own_chance_skip_rules_are_scored_on_the_same_calls(ledger) -> None:
    for i, (own, outcome) in enumerate([(0.95, "Up"), (0.84, "Up"), (0.70, "Down")]):
        ledger.terry_sim_insert(market_slug=f"m{i}", window_slug=f"w{i}", side="Up", seen_at=0, ts=i, tau=200,
                                price=0.80, qty=2.0, fee_usd=0.02, bought=1, own_chance=own)
        ledger.record_outcome(f"w{i}", 0, outcome, 1, 1)
    ledger.terry_sim_settle()
    s = terry.sim_summary(ledger)
    assert s["n"] == 3
    f2, f4 = s["filters"]
    assert (f2["edge"], f2["n"], f2["won"]) == (0.02, 2, 1.0)       # 0.95 and 0.84 clear 80c + 1c + 2c
    assert (f4["edge"], f4["n"]) == (0.04, 1)                       # only 0.95


def test_late_calls_only(ledger) -> None:
    """Idea 14: with PMUS_TERRY_LATE_ONLY, copy only calls first seen with 2 min or less left."""
    from dataclasses import replace
    from conftest import settings
    from pmus.runner import Bot
    from test_hybrid import LiveSpot
    from test_runner import START, Clock, FakeGateway

    # Early call (seen with 200 s left): skipped for the whole window.
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    bot = Bot(settings(strategy="copy_terry", terry_need_move=False, terry_late_only=True), ledger, gw,
              LiveSpot(), clock_fn=clock)
    bot.terry_live.call = {"slug": "cpc-1796714100", "side": "Down", "seen_at": START + 100}
    gw.q = replace(gw.q, yes_bid=0.30, yes_ask=0.32)
    snap = bot.cycle()
    assert snap["action"] == "skip" and "late calls only" in snap["reason"]
    clock.t = START + 150          # later in the window it is still the same early call
    snap = bot.cycle()
    assert snap["action"] == "skip" and "came with 200s left" in snap["reason"]
    assert ledger.trade_for_window("btc-updown-5m-2026-12-08-0715z") is None


def test_late_call_is_copied(ledger) -> None:
    from dataclasses import replace
    from conftest import settings
    from pmus.runner import Bot
    from test_hybrid import LiveSpot
    from test_runner import START, Clock, FakeGateway

    clock = Clock(START + 190)     # 110 s left
    gw = FakeGateway(clock)
    gw.add(START)
    bot = Bot(settings(strategy="copy_terry", terry_need_move=False, terry_late_only=True), ledger, gw,
              LiveSpot(), clock_fn=clock)
    bot.terry_live.call = {"slug": "cpc-1796714100", "side": "Down", "seen_at": START + 190}
    gw.q = replace(gw.q, yes_bid=0.30, yes_ask=0.32)
    snap = bot.cycle()
    assert snap["action"] == "buy", snap["reason"]
    t = ledger.trade_for_window("btc-updown-5m-2026-12-08-0715z")
    assert (t["side"], t["avg_price"]) == ("Down", 0.70)


def test_late_only_setting() -> None:
    from pmus.config import load

    s, _ = load(environ={})
    assert s.terry_late_only is False
    s, errors = load(environ={"PMUS_TERRY_LATE_ONLY": "on"})
    assert s.terry_late_only is True and not errors


def test_fast_reads_only_in_the_late_zone(ledger) -> None:
    from conftest import settings
    from pmus.runner import Bot
    from test_hybrid import LiveSpot
    from test_runner import START, Clock, FakeGateway

    clock = Clock(START + 100)          # 200 s left: normal reads
    gw = FakeGateway(clock)
    gw.add(START)
    bot = Bot(settings(strategy="copy_terry", terry_need_move=False, terry_late_only=True,
                       terry_poll_seconds=0.1), ledger, gw, LiveSpot(), clock_fn=clock)
    bot.cycle()
    assert bot.terry_live.fast_every is None and bot.terry_live.current_every() == 5.0
    clock.t = START + 200               # 100 s left: fast
    bot.cycle()
    assert bot.terry_live.current_every() == pytest.approx(0.1)
    clock.t = START + 250               # 50 s left: too late to trade, back to normal
    bot.cycle()
    assert bot.terry_live.fast_every is None


def test_new_call_wakes_the_bot_and_errors_slow_reads() -> None:
    from pmus.http import HttpError

    class Http:
        def __init__(self):
            self.fail = False

        def get_json(self, url):
            if self.fail:
                raise HttpError("HTTP 429", 429)
            return {"live_lean": [{"h": "5m", "slug": "cpc-x", "first": "down"}]}

    t = [1000.0]
    http = Http()
    live = terry.TerryLive(http=http, clock_fn=lambda: t[0], every=5.0)
    woke = []
    live.on_call = lambda: woke.append(1)
    live.fast_every = 0.1
    live.want_slug = "cpc-y"
    live.maybe_poll()
    assert live.call["side"] == "Down" and woke == [1]
    live.want_slug = "cpc-z"
    t[0] += 0.1
    live.maybe_poll()                    # same call: no second wake
    assert woke == [1]
    http.fail = True
    t[0] += 0.1
    live.maybe_poll()
    assert live.error and live.current_every() == terry.BACKOFF_EVERY_SECONDS
    t[0] += terry.BACKOFF_SECONDS + 1
    assert live.current_every() == pytest.approx(0.1)


def test_terry_poll_setting_limits() -> None:
    from pmus.config import load

    s, errors = load(environ={"PMUS_TERRY_POLL_SECONDS": "0.1"})
    assert s.terry_poll_seconds == 0.1 and not errors
    s, errors = load(environ={"PMUS_TERRY_POLL_SECONDS": "0.01"})
    assert errors and s.terry_poll_seconds >= 0.1


def test_wake_ends_the_pause() -> None:
    import threading
    import time as _t
    ev = threading.Event()
    t0 = _t.monotonic()
    threading.Timer(0.05, ev.set).start()
    ev.wait(2.0)
    assert _t.monotonic() - t0 < 1.0
