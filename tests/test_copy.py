"""Copy mode: the real-money bot follows the practice bot's picks."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from conftest import settings
from pmus import config, copy_signal
from pmus.copy_signal import CopySignal, interpret
from pmus.runner import Bot
from test_runner import START, Clock, FakeGateway, FakeSpot


def _paper(start=START, side="Down", chance_up=0.30, **market_over):
    market = {"start_ts": start, "timeframe": "5m", "fresh": True, "degraded": False,
              "tick_age_s": 3.0, "chance_up": chance_up, "chance_up_raw": 0.32}
    market.update(market_over)
    return {
        "bot": {"state": "running"},
        "market": market,
        "positions": [{"window_slug": f"btc-updown-5m-{start}", "start_ts": start,
                       "side": side, "entry_price": 0.62}] if side else [],
    }


def test_interpret_takes_the_pick_and_its_chance() -> None:
    sig = interpret(_paper(), START, "5m")
    assert sig.side == "Down" and sig.chance == pytest.approx(0.70) and sig.paper_price == 0.62
    up = interpret(_paper(side="Up", chance_up=0.8), START, "5m")
    assert up.side == "Up" and up.chance == pytest.approx(0.8)


@pytest.mark.parametrize("body, words", [
    (_paper(side=None), "hasn't picked"),
    (_paper(start=START - 300), "different window"),
    (_paper(degraded=True), "stale or degraded"),
    (_paper(tick_age_s=60.0), "60s old"),
    (_paper(chance_up=None, chance_up_raw=None), "no chance"),
    ({**_paper(), "bot": {"state": "stopped"}}, "stopped"),
    ("nonsense", "readable"),
])
def test_interpret_refuses_when_unsure(body, words) -> None:
    sig = interpret(body, START, "5m")
    assert sig.side is None and words in sig.reason


def test_interpret_needs_the_same_timeframe() -> None:
    assert interpret(_paper(), START, "15m").side is None


class FakeFeed:
    def __init__(self, sig: CopySignal) -> None:
        self.sig = sig
        self.calls = 0

    def read(self, start, timeframe):
        self.calls += 1
        return self.sig


def _bot(ledger, sig, **over):
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    return Bot(settings(strategy="copy_paper", **over), ledger, gw, FakeSpot(price=47_000.0),
               clock_fn=clock, copy_feed=FakeFeed(sig)), gw


def test_copies_the_side_when_the_us_price_leaves_the_edge(ledger) -> None:
    # The practice bot says Down 70%. Down on Polymarket US costs 1 - 0.40 = 60c:
    # edge 70 - 60 - fee (0.11 x 0.6 x 0.4 = 2.6c) = 7.4c, over 4c.
    bot, gw = _bot(ledger, CopySignal("Down", 0.70, 0.62, "practice bot bought Down at 62c"))
    gw.q = replace(gw.q, yes_bid=0.40, yes_ask=0.42)
    snap = bot.cycle()
    assert snap["action"] == "buy" and snap["side"] == "Down", snap["reason"]
    assert snap["chance"] == pytest.approx(0.70)
    assert "copying the practice bot" in snap["reason"]
    t = ledger.trade_for_window("btc-updown-5m-2026-12-08-0715z")
    assert t["side"] == "Down" and t["chance"] == pytest.approx(0.70)


def test_no_trade_when_the_us_price_is_too_high_for_the_copied_side(ledger) -> None:
    bot, gw = _bot(ledger, CopySignal("Up", 0.62, 0.55, "practice bot bought Up at 55c"))
    snap = bot.cycle()  # Up costs 60c here: 62 - 60 - fee < 4c
    assert snap["action"] == "skip" and "under" in snap["reason"]
    assert ledger.trade_for_window("btc-updown-5m-2026-12-08-0715z") is None


def test_never_takes_the_other_side(ledger) -> None:
    # The model alone would buy Up (47,060 vs 47,000 at 60c); the practice bot
    # picked Down with too little edge on US: no trade at all.
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    bot = Bot(settings(strategy="copy_paper"), ledger, gw, FakeSpot(), clock_fn=clock,
              copy_feed=FakeFeed(CopySignal("Down", 0.43, 0.40, "x")))
    snap = bot.cycle()
    assert snap["action"] == "skip" and snap.get("side") in (None, "Down")


def test_no_pick_means_no_trade_unless_fallback_own(ledger, tmp_path: Path) -> None:
    from pmus.ledger import Ledger

    none = CopySignal(None, None, None, "the practice bot hasn't picked this window")
    bot, _ = _bot(ledger, none)
    snap = bot.cycle()
    assert snap["action"] == "skip" and "copy mode: the practice bot hasn't picked" in snap["reason"]
    assert snap["up_chance"] is not None  # its own chance is still logged (calibration, learning)
    clock = Clock(START + 100)
    gw = FakeGateway(clock)
    gw.add(START)
    own = Bot(settings(strategy="copy_paper", copy_fallback="own"), Ledger(tmp_path / "o.db"), gw,
              FakeSpot(), clock_fn=clock, copy_feed=FakeFeed(none))
    assert own.cycle()["action"] == "buy"


def test_paper_feed_handles_an_unreachable_bot() -> None:
    class Down:
        def get_json(self, url):
            from pmus.http import HttpError
            raise HttpError("connection refused")

    sig = copy_signal.PaperFeed(http=Down()).read(START, "5m")
    assert sig.side is None and not sig.available and "couldn't reach" in sig.reason


def test_config_defaults_to_copy_and_checks_values(tmp_path: Path) -> None:
    s, errors = config.load(home=tmp_path, environ={})
    assert errors == [] and s.strategy == "copy_terry" and s.copy_fallback == "skip"
    assert s.paper_url == "http://127.0.0.1:7860/api/simple"
    s, errors = config.load(home=tmp_path, environ={"PMUS_STRATEGY": "yolo",
                                                    "PMUS_PAPER_URL": "http://evil.example/api"})
    assert s.strategy == "copy_terry" and s.paper_url.startswith("http://127.0.0.1")
    assert len(errors) == 2
    assert "PMUS_STRATEGY=copy_terry" in config.DEFAULT_CONFIG
    s, errors = config.load(home=tmp_path, environ={"PMUS_STRATEGY": "copy_paper"})
    assert s.strategy == "copy_paper" and errors == []


def test_background_reader_serves_the_newest_reply_and_ages_it() -> None:
    from pmus.copy_signal import BackgroundPaperFeed

    class Slow:
        def __init__(self):
            self.body, self.fail = _paper(side="Up", chance_up=0.8), False
        def get_json(self, url):
            if self.fail:
                from pmus.http import HttpError
                raise HttpError("timed out")
            return self.body

    now = [START + 100.0]
    http = Slow()
    f = BackgroundPaperFeed(http, clock_fn=lambda: now[0], start=False)
    assert "waiting" in f.read(START, "5m").reason
    f.poll_once()
    sig = f.read(START, "5m")
    assert sig.side == "Up" and sig.chance == pytest.approx(0.8)
    http.fail = True
    now[0] += 10
    f.poll_once()                       # a failed read keeps the last good reply...
    assert f.read(START, "5m").side == "Up"
    now[0] += 8                         # ...its age added: 3 + 18 = 21 s > 20 s limit
    assert "s old" in f.read(START, "5m").reason or "hasn't answered" in f.read(START, "5m").reason
