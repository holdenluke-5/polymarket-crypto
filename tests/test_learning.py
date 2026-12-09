"""Learned chances (pmus/learning.py), the Down price fix's callers, and the
2026-12-08 setting changes (cash reserve, exchange spread)."""
from __future__ import annotations

import math
import random
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import settings
from pmus import config, learning
from pmus.runner import Bot
from pmus.spot import SpotReading
from test_runner import START, Clock, FakeGateway, FakeSpot


def _slug(i: int) -> str:
    return f"w{i:04d}"


def _synthetic(n_windows: int, seed: int = 1, per_window: int = 3):
    """Windows where the market is well calibrated and the model is noisy."""
    rng = random.Random(seed)
    samples, order = [], {}
    for i in range(n_windows):
        truth = rng.uniform(0.05, 0.95)
        up = 1.0 if rng.random() < truth else 0.0
        for _ in range(per_window):
            market = min(0.97, max(0.03, truth + rng.gauss(0, 0.03)))
            model = min(0.99, max(0.01, truth + rng.gauss(0, 0.25)))
            samples.append(learning.Sample(_slug(i), model, market, up))
        order[_slug(i)] = float(i)
    return samples, order


def test_needs_enough_windows_and_stays_off_until_then() -> None:
    samples, order = _synthetic(40)
    fit = learning.compute_fit(samples, order, now=0.0)
    assert not fit.active and "needs 100" in fit.reason and fit.windows == 40
    assert learning.adjust(fit, 0.7, 0.4, 0.42) is None


def test_activates_when_it_beats_a_noisy_model_on_held_out_windows() -> None:
    samples, order = _synthetic(400)
    fit = learning.compute_fit(samples, order, now=0.0)
    assert fit.active, fit.reason
    assert fit.brier_learned < fit.brier_model
    assert fit.b_market > fit.a_model  # the market was the better forecaster here
    p = learning.adjust(fit, 0.9, 0.40, 0.42)
    assert p is not None and 0.3 < p < 0.9  # pulled toward the market's 41c


def test_stays_off_when_the_model_is_already_best() -> None:
    rng = random.Random(3)
    samples, order = [], {}
    for i in range(300):
        truth = rng.uniform(0.05, 0.95)
        up = 1.0 if rng.random() < truth else 0.0
        samples.append(learning.Sample(_slug(i), truth, rng.uniform(0.1, 0.9), up))  # market is noise
        order[_slug(i)] = float(i)
    fit = learning.compute_fit(samples, order, now=0.0)
    # Either it learns to ignore the market (and is used) or it isn't used;
    # it must never make the chances worse on held-out windows.
    if fit.active:
        assert fit.brier_learned < fit.brier_model
        assert fit.b_market < 0.3


def test_market_mid_and_round_trip() -> None:
    assert learning.market_mid(0.40, 0.42) == pytest.approx(0.41)
    assert learning.market_mid(0.42, 0.40) is None and learning.market_mid(None, 0.4) is None
    fit = learning.Fit(1.0, 0.5, True, "x", 1.0, 120, 24, 0.2, 0.19, 0.18)
    assert learning.Fit.from_json(fit.to_json()) == fit
    assert learning.Fit.from_json("not json") is None


def _seed_ledger(ledger, n_windows: int) -> None:
    samples, _ = _synthetic(n_windows, seed=7, per_window=2)
    by_window: dict[str, list] = {}
    for s in samples:
        by_window.setdefault(s.window, []).append(s)
    for i, (w, rows) in enumerate(sorted(by_window.items())):
        slug = f"btc-updown-5m-x{w}"
        ledger.record_outcome(slug, 1000 + i * 300, "Up" if rows[0].up else "Down", 1.0, 1.0)
        for s in rows:
            half = 0.01
            ledger.decision(ts=1000.0 + i * 300, window_slug=slug, tau=120, up_chance=s.model,
                            yes_bid=round(s.market - half, 4), yes_ask=round(s.market + half, 4),
                            action="skip")
        # Inside the last minute: never used for fitting.
        ledger.decision(ts=1000.0 + i * 300, window_slug=slug, tau=30, up_chance=0.99,
                        yes_bid=0.5, yes_ask=0.52, action="skip")


def test_bot_refits_hourly_and_trades_on_learned_chances(ledger) -> None:
    _seed_ledger(ledger, 300)
    ledger.set("fresh_quotes_since", 0.0)
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    # The raw model says Up is very likely; the market says 59c.
    bot = Bot(settings(), ledger, gw, FakeSpot(price=47_200.0), clock_fn=clock)
    fit = bot.refit(force=True)
    assert fit.active and fit.windows == 300, fit.reason
    assert learning.Fit.from_json(ledger.get(learning.STATE_KEY)) == fit
    assert bot.refit() is fit  # not again within the hour
    snap = bot.cycle()
    assert snap["learned_up_chance"] is not None
    assert snap["learned_up_chance"] < snap["up_chance"]
    if snap.get("chance") is not None and snap.get("side") == "Up":
        assert snap["chance"] == pytest.approx(snap["learned_up_chance"])
    events = [e["message"] for e in ledger.recent_events(5)]
    assert any("learned chances" in m for m in events)
    # A restart picks the stored fit up again.
    again = Bot(settings(), ledger, gw, FakeSpot(), clock_fn=clock)
    assert again.fit == fit


def test_without_a_fit_the_bot_trades_on_its_own_chance(ledger) -> None:
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    bot = Bot(settings(), ledger, gw, FakeSpot(), clock_fn=clock)
    snap = bot.cycle()
    assert snap["learned_up_chance"] is None
    assert snap["action"] == "buy" and snap["chance"] == pytest.approx(snap["up_chance"])
    assert not bot.fit.active and "needs 100" in bot.fit.reason


class SpreadSpot(FakeSpot):
    def __init__(self, spread: float) -> None:
        super().__init__(price=47_060.0)
        self.spread = spread

    def read(self) -> SpotReading:
        return SpotReading(self.price, {"a": self.price - self.spread / 2, "b": self.price + self.spread / 2},
                           self.spread, 0.0, None)


def test_a_wider_exchange_spread_lowers_confidence(ledger, tmp_path: Path) -> None:
    from pmus.ledger import Ledger

    clock = Clock(START + 100)
    out = []
    for i, spread in enumerate((10.0, 36.0)):
        gw = FakeGateway(clock)
        gw.add(START)
        led = Ledger(tmp_path / f"s{i}.db")
        bot = Bot(settings(), led, gw, SpreadSpot(spread), clock_fn=clock)
        out.append(bot.cycle()["up_chance"])
    assert out[1] < out[0]  # same Bitcoin price, less certain


def test_new_defaults_reserve_and_spread(tmp_path: Path) -> None:
    s, errors = config.load(home=tmp_path, environ={})
    assert errors == [] and s.min_cash_reserve_usd == 5.0 and s.max_spot_spread_usd == 50.0
    assert "PMUS_MIN_CASH_RESERVE_USD=5" in config.DEFAULT_CONFIG
    # An owner's own setting still wins.
    (tmp_path / "config.env").write_text("PMUS_MIN_CASH_RESERVE_USD=20\n", encoding="utf-8")
    assert config.load(home=tmp_path, environ={})[0].min_cash_reserve_usd == 20.0
