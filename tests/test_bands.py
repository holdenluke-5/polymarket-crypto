"""The simulated price-band rule ("only buy at 60-70c")."""
from __future__ import annotations

from dataclasses import replace

import pytest

from conftest import settings
from pmus import bands
from pmus.copy_signal import CopySignal
from pmus.gateway import Quote
from pmus.runner import Bot
from test_copy import FakeFeed
from test_hybrid import LiveSpot, _chance_by_spot, _filled
from test_runner import START, Clock, FakeGateway

W = "btc-updown-5m-2026-12-08-0715z"


def q(bid, ask):
    return Quote(bid, ask, 100.0, 100.0, "MARKET_STATE_OPEN", 0.0)


def _step(ledger, tau, quote, chances, wslug=W, s=None):
    bands.step(ledger, s or settings(), wslug=wslug, start=START, tau=tau, quote=quote, chances=chances,
               fee_rate=0.0695, tick=0.01, now=START + 300 - tau)


def test_buys_only_inside_the_band_once_per_window(ledger) -> None:
    _step(ledger, 200, q(0.53, 0.55), {"Up": 0.70, "Down": 0.30})   # 55c: outside 60-70
    assert ledger.band_trade(W, "60-70") is None
    _step(ledger, 190, q(0.63, 0.65), {"Up": 0.80, "Down": 0.20})   # 65c, edge clears
    t = ledger.band_trade(W, "60-70")
    assert (t["side"], t["price"], t["qty"]) == ("Up", 0.65, 5.0) and t["fee_usd"] == 0.08
    _step(ledger, 180, q(0.66, 0.68), {"Up": 0.90, "Down": 0.10})   # already has one
    assert ledger.band_trade(W, "60-70")["price"] == 0.65
    _step(ledger, 50, q(0.63, 0.65), {"Up": 0.80}, wslug="late")    # under 60 s left
    assert ledger.band_trade("late", "60-70") is None


def test_copy_mode_side_only_and_no_pick_means_nothing(ledger) -> None:
    _step(ledger, 200, q(0.33, 0.35), {"Down": 0.80})               # Down costs 67c
    assert ledger.band_trade(W, "60-70")["side"] == "Down"
    _step(ledger, 200, q(0.33, 0.35), {}, wslug="none")
    assert ledger.band_trade("none", "60-70") is None


def test_settles_and_judges_by_the_same_bar_as_readiness(ledger) -> None:
    for i in range(95):
        w = f"w{i}"
        _step(ledger, 200, q(0.63, 0.65), {"Up": 0.80}, wslug=w)
        ledger.record_outcome(w, START, "Up" if i % 5 else "Down", 1, 1)  # wins 80%
    assert ledger.band_settle() == 190  # the 60-70 rule and the own rule
    s = bands.summary(ledger, 0.0)[0]
    assert s["sim"]["n"] == 95 and s["sim"]["won"] == pytest.approx(0.80, abs=1e-3)
    assert s["sim"]["break_even"] == pytest.approx(0.666, abs=1e-3)
    assert s["sim"]["z"] > 2 and s["sim"]["ready"] and s["verdict"].startswith("ready")


def test_real_trades_in_the_band_count_only_after_the_update(ledger) -> None:
    _filled(ledger, 2, price=0.65, fee=0.03, pnl=0.67, outcome="Up", start=START)
    _filled(ledger, 1, price=0.55, fee=0.03, pnl=0.87, outcome="Up", start=START + 1000)
    _filled(ledger, 1, price=0.62, fee=0.03, pnl=-1.27, outcome="Down", start=START + 2000)
    s = bands.summary(ledger, START + 500)[0]
    assert s["real_since_update"]["n"] == 1 and s["real_since_update"]["pnl_usd"] == -1.27
    assert not s["sim"]["ready"] and s["verdict"].startswith("not yet")


def test_the_loop_runs_it_and_the_page_shows_it(ledger, monkeypatch) -> None:
    from pmus.status_server import status_payload
    _chance_by_spot(monkeypatch, {47_060: 0.80})
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    gw.q = replace(gw.q, yes_bid=0.63, yes_ask=0.65)
    bot = Bot(settings(), ledger, gw, LiveSpot(), clock_fn=clock)
    bot.startup()
    bot.cycle()
    assert ledger.band_trade(W, "60-70")["price"] == 0.65
    p = status_payload(bot, ledger, bot.s)
    assert p["bands"][0]["rule"] == "60-70" and p["bands"][0]["sim"]["open"] == 1


def test_a_smaller_edge_isnt_enough_yet(ledger) -> None:
    # 75% won where 66.6% is needed, over 95 trades: z about 1.8, not 2 yet.
    for i in range(95):
        w = f"v{i}"
        _step(ledger, 200, q(0.63, 0.65), {"Up": 0.80}, wslug=w)
        ledger.record_outcome(w, START, "Up" if i % 4 else "Down", 1, 1)
    ledger.band_settle()
    s = bands.summary(ledger, 0.0)[0]
    assert 1.5 < s["sim"]["z"] < 2 and not s["sim"]["ready"]



def test_own_rule_buys_at_normal_prices_and_ignores_real_trades(ledger) -> None:
    _step(ledger, 200, q(0.53, 0.55), {"Up": 0.75, "Down": 0.25})   # 55c: outside 60-70, inside 50-95
    assert ledger.band_trade(W, "60-70") is None
    t = ledger.band_trade(W, "own")
    assert (t["side"], t["price"]) == ("Up", 0.55)
    ledger.record_outcome(W, START, "Up", 1, 1)
    ledger.band_settle()
    own = next(r for r in bands.summary(ledger, 0.0) if r["rule"] == "own")
    assert own["sim"]["n"] == 1 and own["sim"]["pnl_usd"] > 0
    assert own["compare_real"] is False and own["real_since_update"]["n"] == 0
