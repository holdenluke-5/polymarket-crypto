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
