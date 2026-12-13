"""More simulated strategies (sims.py) and the one table of every simulation."""
from __future__ import annotations

import pytest

from conftest import settings
from pmus import sims
from pmus.gateway import Quote

W, M = "btc-updown-5m-2026-12-12-0100z", "cpc-btc-updown-5m-2026-12-12-0100z"
START = 1797037200


def q(bid, ask):
    return Quote(bid, ask, 100.0, 100.0, "MARKET_STATE_OPEN", 0.0)


def step(ledger, tau, quote, **kw):
    sims.step(ledger, settings(), wslug=W, market_slug=M, start=START, tau=tau, quote=quote,
              fee_rate=0.0695, now=START + 300 - tau, **kw)


def rule(ledger, name):
    return next((r for r in ledger.sim_rows(W) if r["rule"] == name), None)


def copied(ledger, side="Up", price=0.78, tau=200):
    ledger.terry_sim_insert(market_slug=M, window_slug=W, side=side, seen_at=0, ts=START + 300 - tau, tau=tau,
                            price=price, qty=2.0, fee_usd=0.02, bought=1)


@pytest.fixture(autouse=True)
def _no_cache():
    sims._cache.update(at=-1e18, value=None)


def test_waiting_orders_fill_on_touch_and_fall_back_to_the_ask(ledger) -> None:
    copied(ledger)
    step(ledger, 200, q(0.76, 0.78))                       # posts 77c, 76c, 75c
    assert rule(ledger, "wait3")["price"] == 0.75 and rule(ledger, "wait3")["state"] == "waiting"
    step(ledger, 190, q(0.75, 0.77))                       # ask touches 77c: the 1c orders fill, no fee
    for name in ("wait1", "wait1_fb"):
        r = rule(ledger, name)
        assert (r["state"], r["how"], r["price"], r["fee_usd"]) == ("filled", "maker", 0.77, 0.0)
    step(ledger, 165, q(0.79, 0.81))                       # 35 s on: fallbacks buy at the ask with the fee
    r = rule(ledger, "wait3_fb")
    assert (r["state"], r["how"], r["price"]) == ("filled", "taker", 0.81) and r["fee_usd"] > 0
    assert rule(ledger, "wait3")["state"] == "waiting"     # no fallback: keeps waiting
    step(ledger, 55, q(0.90, 0.92))                        # under a minute left: gone
    assert rule(ledger, "wait3")["state"] == "gone"


def test_settling_scores_fills_only(ledger) -> None:
    copied(ledger)
    step(ledger, 200, q(0.76, 0.78))
    step(ledger, 190, q(0.73, 0.75))                       # all three fill
    ledger.record_outcome(W, START, "Up", 1, 1)
    ledger.sim_settle(window_start_before=START + 300)
    assert rule(ledger, "wait3")["pnl_usd"] == pytest.approx(2 * (1 - 0.75))
    live = {r["key"]: r for r in sims.live_rules(ledger)}
    assert live["wait3"]["n"] == 1 and live["wait3"]["note"] == "waiting order filled 1 of 1"


def test_late_favourite_and_terrys_latest_call(ledger) -> None:
    class Live:
        late = {"slug": M, "side": "Down", "seen_at": START + 300 - 80}
    step(ledger, 80, q(0.30, 0.32), terry_live=Live())     # Down costs 70c
    r = rule(ledger, "terry_last")
    assert (r["side"], r["price"]) == ("Down", 0.70)
    step(ledger, 50, q(0.93, 0.95))                        # not yet 45 s left
    assert rule(ledger, "late_fav") is None
    step(ledger, 40, q(0.99, 0.995))                       # favourite costs 99.5c: too dear
    assert rule(ledger, "late_fav") is None
    step(ledger, 30, q(0.93, 0.95))
    assert (rule(ledger, "late_fav")["side"], rule(ledger, "late_fav")["price"]) == ("Up", 0.95)


def test_fast_move_needs_a_big_move_and_an_edge(ledger) -> None:
    step(ledger, 200, q(0.50, 0.52), chances={"Up": 0.60, "Down": 0.40}, move_z=1.0)   # small move
    assert rule(ledger, "fast_move") is None
    step(ledger, 199, q(0.50, 0.52), chances={"Up": 0.53, "Down": 0.47}, move_z=3.0)   # no edge
    assert rule(ledger, "fast_move") is None
    step(ledger, 198, q(0.50, 0.52), chances={"Up": 0.60, "Down": 0.40}, move_z=3.0)
    assert (rule(ledger, "fast_move")["side"], rule(ledger, "fast_move")["price"]) == ("Up", 0.52)


def test_move_z_from_price_history() -> None:
    class Spot:
        def price_at(self, ts):
            return 100_100.0 if ts >= 1000 else 100_000.0
    z = sims.move_z(Spot(), 1e-4, 1000.0)
    assert z == pytest.approx(0.0009995 / (1e-4 * 10 ** 0.5), rel=1e-3)
    assert sims.move_z(object(), 1e-4, 1000.0) is None


def test_terry_filters_score_recorded_calls(ledger) -> None:
    cases = [("Down", 0.75, 100, "Down"), ("Up", 0.85, 200, "Down"), ("Down", 0.72, 200, "Down")]
    for i, (side, price, tau, outcome) in enumerate(cases):
        ledger.terry_sim_insert(market_slug=f"m{i}", window_slug=f"w{i}", side=side, seen_at=0, ts=i, tau=tau,
                                price=price, qty=2.0, fee_usd=0.02, bought=1)
        ledger.record_outcome(f"w{i}", 0, outcome, 1, 1)
    ledger.terry_sim_settle()
    f = {r["key"]: r for r in sims.terry_filters(ledger, settings(), 1e9)}
    assert (f["down_only"]["n"], f["down_only"]["won"]) == (2, 1.0)
    assert f["p70_80"]["n"] == 2 and f["late_call"]["n"] == 1
    assert f["calm"]["n"] == 0 and f["calm"]["note"] == "needs more price history"
    # Idea 20: the late call (75c) at 4 contracts, the others at 2.
    late_pnl = 4 * (1 - 0.75) - 0.05
    assert f["size_up"]["pnl_usd"] == pytest.approx(late_pnl + (-1.70 - 0.02) + (0.56 - 0.03), abs=0.02)


def test_the_loop_runs_them_in_the_last_minute_and_the_page_lists_every_simulation(ledger, monkeypatch) -> None:
    from dataclasses import replace

    from pmus.runner import Bot
    from pmus.status_server import status_payload
    from test_bands import LiveSpot, _chance_by_spot
    from test_runner import START as RSTART, Clock, FakeGateway

    _chance_by_spot(monkeypatch, {47_060: 0.80})
    clock = Clock(RSTART + 270)                            # 30 s left: the bot itself doesn't trade
    gw = FakeGateway(clock)
    gw.add(RSTART)
    gw.q = replace(gw.q, yes_bid=0.93, yes_ask=0.95)
    bot = Bot(settings(), ledger, gw, LiveSpot(), clock_fn=clock)
    bot.startup()
    snap = bot.cycle()
    assert "left in the window" in snap["reason"]
    rows = [r for r in ledger.sim_rule_rows("late_fav")]
    assert len(rows) == 1 and (rows[0]["side"], rows[0]["price"]) == ("Up", 0.95)
    assert ledger.trade_for_window(snap["window"]) is None          # nothing real was bought
    keys = {r["key"] for r in status_payload(bot, ledger, bot.s)["sims"]}
    assert {"real_terry", "terry_all", "wait3", "late_fav", "down_only", "size_up", "band_own", "stop_loss"} <= keys


def test_status_page_gets_the_window_chart_and_profit_points(ledger, monkeypatch) -> None:
    from dataclasses import replace

    from pmus.runner import Bot
    from pmus.status_server import status_payload
    from test_bands import LiveSpot, _chance_by_spot
    from test_runner import START as RSTART, Clock, FakeGateway

    _chance_by_spot(monkeypatch, {47_060: 0.80})
    clock = Clock(RSTART + 100)
    gw = FakeGateway(clock)
    gw.add(RSTART)
    gw.q = replace(gw.q, yes_bid=0.63, yes_ask=0.65)
    bot = Bot(settings(), ledger, gw, LiveSpot(), clock_fn=clock)
    bot.startup()
    bot.cycle()
    clock.t += 1
    bot.cycle()
    wc = status_payload(bot, ledger, bot.s)["window_chart"]
    assert wc["start"] == RSTART and wc["end"] == RSTART + 300 and len(wc["points"]) == 2
    t, spot, up, down = wc["points"][-1]
    assert spot is not None and up == 0.65
    assert status_payload(bot, ledger, bot.s)["profit"] == []


def test_idea_22_uses_the_recorded_move_and_estimates_older_calls(ledger) -> None:
    # A new call with the exact move recorded (Terry Down, Bitcoin fell $40: his way).
    ledger.terry_sim_insert(market_slug="m1", window_slug="w1", side="Down", seen_at=0, ts=1000, tau=200,
                            price=0.80, qty=2.0, fee_usd=0.02, bought=1, move30=40.0)
    # An older call without it: judged from the decision log (Bitcoin rose $25 while Terry said Down).
    ledger.terry_sim_insert(market_slug="m2", window_slug="w2", side="Down", seen_at=0, ts=2000, tau=200,
                            price=0.80, qty=2.0, fee_usd=0.02, bought=1)
    for ts, spot in ((1965, 47_000.0), (1995, 47_025.0)):
        ledger.decision(ts=ts, window_slug="w2", tau=200, spot=spot, price_to_beat=47_000.0, sigma=1e-4,
                            up_chance=0.5, yes_bid=0.2, yes_ask=0.21, action="skip", reason="x")
    for w in ("w1", "w2"):
        ledger.record_outcome(w, 0, "Down", 1, 1)
    ledger.terry_sim_settle()
    assert ledger.move30_estimates() == {"m2": -25.0}
    f = {r["key"]: r for r in sims.terry_filters(ledger, settings(), 1e9)}
    assert f["with_move"]["n"] == 1 and f["against_move"]["n"] == 1
    assert f["with_move"]["note"] == "1 older calls judged from the 15-second price log"


def test_btc_move_from_price_history() -> None:
    class Spot:
        def price_at(self, ts):
            return 47_030.0 if ts >= 1000 else 47_000.0
    assert sims.btc_move(Spot(), 1000.0, 30) == 30.0
    assert sims.btc_move(object(), 1000.0, 30) is None


def test_idea_22_short_spans_count_only_calls_with_that_span_recorded(ledger) -> None:
    ledger.terry_sim_insert(market_slug="m1", window_slug="w1", side="Up", seen_at=0, ts=1000, tau=200,
                            price=0.80, qty=2.0, fee_usd=0.02, bought=1, move5=3.0, move10=-2.0)
    ledger.terry_sim_insert(market_slug="m2", window_slug="w2", side="Up", seen_at=0, ts=2000, tau=200,
                            price=0.80, qty=2.0, fee_usd=0.02, bought=1)            # older call: no short spans
    for w in ("w1", "w2"):
        ledger.record_outcome(w, 0, "Up", 1, 1)
    ledger.terry_sim_settle()
    f = {r["key"]: r for r in sims.terry_filters(ledger, settings(), 1e9)}
    assert f["with_move5"]["n"] == 1 and f["with_move10"]["n"] == 0 and f["with_move25"]["n"] == 0


def test_the_real_bot_records_every_span_with_terrys_call(ledger) -> None:
    from test_terry import _move_bot
    _move_bot(ledger, [-40.0])()                               # Down call, Bitcoin fell $40 over every span
    r = ledger.terry_sim("cpc-1796714100")
    assert r["move30"] == 40.0 and all(r[f"move{k}"] == 40.0 for k in sims.MOVE_SHORT)


def test_idea_28_late_call_and_move(ledger) -> None:
    # m1: late (100 s left), moved his way over 5 s, against over 10 s, 30 s move his way.
    ledger.terry_sim_insert(market_slug="m1", window_slug="w1", side="Up", seen_at=0, ts=1000, tau=100,
                            price=0.80, qty=2.0, fee_usd=0.02, bought=1, move5=3.0, move10=-2.0, move30=5.0)
    # m2: early call (200 s left) with every move his way: never counted.
    ledger.terry_sim_insert(market_slug="m2", window_slug="w2", side="Up", seen_at=0, ts=2000, tau=200,
                            price=0.80, qty=2.0, fee_usd=0.02, bought=1, move5=3.0, move10=3.0, move30=3.0)
    for w in ("w1", "w2"):
        ledger.record_outcome(w, 0, "Up", 1, 1)
    ledger.terry_sim_settle()
    f = {r["key"]: r for r in sims.terry_filters(ledger, settings(), 1e9)}
    assert f["late_move5"]["n"] == 1 and f["late_move10"]["n"] == 0 and f["late_move30"]["n"] == 1
    assert f["late_move15"]["n"] == 0 and f["late_call"]["n"] == 1
    assert {f[f"late_move{k}"]["idea"] for k in (5, 10, 15, 20, 25, 30)} == {"28"}
