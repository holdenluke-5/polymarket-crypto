"""Simulated 50% stop-loss on real trades."""
from __future__ import annotations

import pytest

from conftest import settings
from pmus import stopsim
from pmus.gateway import Quote
from test_hybrid import _filled

def q(bid, ask):
    return Quote(bid, ask, 100.0, 100.0, "MARKET_STATE_OPEN", 0.0)


def _trade(ledger, side, price, pnl, outcome, start):
    _filled(ledger, 1, side=side, price=price, fee=0.03, pnl=None, start=start)
    t = ledger.recent_trades(1)[0]
    return t, (lambda: ledger.update_trade(t["id"], status="settled", pnl_usd=pnl, outcome=outcome, settled_ts=start + 300))


def test_marks_the_first_bid_at_half_and_compares_after_settling(ledger) -> None:
    up, settle_up = _trade(ledger, "Up", 0.60, -1.23, "Down", 1000)
    stopsim.step(ledger, up, q(0.35, 0.36), 200, 1100)      # 35c > 30c: no stop
    assert ledger.stop_sim(up["id"]) is None
    stopsim.step(ledger, up, q(0.29, 0.31), 150, 1150)      # 29c <= 30c: sold here
    stopsim.step(ledger, up, q(0.10, 0.12), 100, 1200)      # only the first counts
    assert ledger.stop_sim(up["id"])["bid"] == 0.29
    down, settle_down = _trade(ledger, "Down", 0.60, 0.77, "Down", 2000)
    stopsim.step(ledger, down, q(0.70, 0.71), 150, 2100)    # Down bid = 1 - 0.71 = 29c: stopped
    settle_up(); settle_down()
    s = stopsim.summary(ledger, 0.0, 0.0695)
    assert (s["trades"], s["stopped"], s["won_anyway"]) == (2, 2, 1)
    # Each stop: 2 x 0.29 - fee $0.03 - cost $1.20 - fee $0.03 = -0.68
    assert s["pnl_real"] == pytest.approx(-0.46) and s["pnl_with_stop"] == pytest.approx(-1.36)
    assert s["difference"] == pytest.approx(-0.90)


def test_ignores_dry_run_and_unopened_trades(ledger) -> None:
    stopsim.step(ledger, None, q(0.1, 0.2), 100, 0)
    stopsim.step(ledger, {"status": "open", "mode": "dry_run", "id": 9}, q(0.1, 0.2), 100, 0)
    assert ledger.stop_sims() == []


def test_halts_when_the_account_falls_to_the_floor(ledger) -> None:
    from pmus.exchange import Balance
    from pmus.runner import Bot
    from test_hybrid import HybridExchange, LiveSpot
    from test_runner import START, Clock, FakeGateway
    from pmus.executor import LiveExecutor

    class Poor(HybridExchange):
        cash = 16.0
        def balance(self):
            return Balance(self.cash, self.cash, "USD")

    ex, clock = Poor(), Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    ledger.set("armed", True)
    bot = Bot(settings(mode="live", key_id="k", secret_key="s", shares=2, max_trade_usd=2), ledger, gw, LiveSpot(),
              exchange=ex, live_executor=LiveExecutor(ex, sleep=lambda x: None), clock_fn=clock)
    bot.startup()
    assert bot.cycle()["action"] == "buy"          # $16: above the $15 floor
    ex.cash = 14.80                                 # after paying ~$1.20, plus the open trade at cost: $16
    clock.t += 61
    bot._last_balance_ts = 0
    assert bot.risk.halted() is None
    gw.add(START + 300)
    ex.cash = 13.0                                  # lost: worth $13 now
    clock.t = START + 400
    bot._last_balance_ts = 0
    ledger.update_trade(ledger.recent_trades(1)[0]["id"], status="settled", pnl_usd=-1.2, outcome="Down")
    snap = bot.cycle()
    assert "at or below $15.00" in snap["reason"] and "until you resume" in bot.risk.halted()
