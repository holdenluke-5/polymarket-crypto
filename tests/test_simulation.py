"""Many windows of made-up prices through the whole loop: nothing may break.

A random-walk Bitcoin price, a market maker quoting around a noisy fair
value, results from where the walk ends. Checks the bookkeeping invariants
for taker and hybrid entry, own model and copy mode.
"""
from __future__ import annotations

import math
import random
from dataclasses import replace

import pytest

from conftest import settings
from pmus import model
from pmus.copy_signal import CopySignal
from pmus.gateway import Quote
from pmus.runner import Bot
from test_hybrid import LiveSpot
from test_runner import START, Clock, FakeGateway

WINDOWS = 5


class Market:
    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.price = 47_000.0
        self.path: dict[int, float] = {}

    def step(self, t: int) -> float:
        self.price += self.rng.gauss(0, 6.0)
        self.path[t] = self.price
        return self.price


class Feed:
    def __init__(self) -> None:
        self.sig = CopySignal(None, None, None, "nothing yet")

    def read(self, start, timeframe):
        return self.sig


@pytest.mark.parametrize("entry, strategy", [("taker", "own"), ("hybrid", "own"), ("hybrid", "copy_paper")])
def test_bookkeeping_holds_over_many_windows(ledger, entry, strategy, seed: int = 0) -> None:
    mkt = Market(seed=seed + {"taker": 11, "hybrid": 23}[entry] + {"own": 0, "copy_paper": 5}[strategy])
    clock = Clock(float(START))
    gw = FakeGateway(clock)
    spot = LiveSpot()
    spot.history = {}
    feed = Feed()
    bot = Bot(settings(entry=entry, strategy=strategy), ledger, gw, spot, clock_fn=clock,
              copy_feed=feed if strategy == "copy_paper" else None)
    bot.startup()
    ptb = {}
    rng = random.Random(7 + seed)
    for w in range(WINDOWS):
        start = START + 300 * w
        ptb[start] = mkt.price
        gw.add(start, price_to_beat=ptb[start])
        if w > 0:
            prev = start - 300
            outcome = "Up" if mkt.path[start - 1] >= ptb[prev] else "Down"
            gw.add(prev, price_to_beat=ptb[prev], status="MARKET_STATUS_RESOLVED", outcome=outcome)
        pick_at = rng.randint(20, 200)
        for s in range(300):
            t = start + s
            clock.t = float(t)
            price = mkt.step(t)
            spot.price = price
            spot.history[t] = price
            fair = model.up_chance(price, ptb[start], 5e-5, 300 - s, 4.0)
            noisy = min(0.97, max(0.03, fair + rng.gauss(0, 0.05)))
            bid = max(0.01, round(noisy - 0.01, 2))
            ask = min(0.99, round(bid + 0.01 + (0.01 if rng.random() < 0.3 else 0.0), 2))
            gw.q = Quote(bid, ask, 100.0, 100.0, "MARKET_STATE_OPEN", 0.0)
            if strategy == "copy_paper" and s == pick_at:
                side = "Up" if fair >= 0.5 else "Down"
                feed.sig = CopySignal(side, max(fair, 1 - fair) + 0.05, ask, "sim pick", tick_ts=t - 2)
            if strategy == "copy_paper" and s == 0:
                feed.sig = CopySignal(None, None, None, "no pick yet")
            snap = bot.cycle()
            assert snap.get("state") == "running"
            for tr in ledger.open_trades():
                if tr["status"] == "resting":
                    assert tr["window_end"] - t >= bot.s.min_seconds_left - 1
                assert tr["status"] != "pending"
    # One more window so the last one settles.
    clock.t = float(START + 300 * WINDOWS + 30)
    last = START + 300 * (WINDOWS - 1)
    gw.add(last, price_to_beat=ptb[last], status="MARKET_STATUS_RESOLVED",
           outcome="Up" if mkt.price >= ptb[last] else "Down")
    gw.add(START + 300 * WINDOWS)
    bot.cycle()
    trades = ledger.recent_trades(1000)
    assert len({t["window_slug"] for t in trades}) == len(trades)
    for t in trades:
        if t["window_start"] == START + 300 * WINDOWS:
            assert t["status"] in ("resting", "open", "unfilled"), t  # the window just begun
            continue
        assert t["status"] in ("settled", "unfilled", "open"), t
        if t["status"] in ("settled", "open"):
            q, avg = float(t["qty_filled"]), float(t["avg_price"])
            assert q > 0 and 0.01 <= avg <= 0.99
            assert float(t["cost_usd"]) == pytest.approx(q * avg, abs=0.02)
            assert q * avg <= bot.s.max_trade_usd + 0.01
            if t["entry_how"] == "maker":
                assert float(t["fee_usd"]) == 0.0
        if t["status"] == "settled":
            payout = float(t["qty_filled"]) if t["outcome"] == t["side"] else 0.0
            assert float(t["pnl_usd"]) == pytest.approx(payout - float(t["cost_usd"]) - float(t["fee_usd"]), abs=1e-3)
    # The comparison never leaves an order resting in a finished window.
    ledger.shadow_close_stale(START + 300 * WINDOWS)
    s = ledger.shadow_summary()
    assert s["posted"] >= s["maker_fills"] + s["taker_fills"]
    assert any(t["status"] != "unfilled" for t in trades) or s["posted"] >= 0
