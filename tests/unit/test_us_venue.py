"""Read-only Polymarket US price log (polymarket_bot/us_venue.py) and the
daily check-in summary (polymarket_exec/ops/dashboard/checkin.py)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

import db as _db
from polymarket_bot import us_venue as us
from polymarket_exec.ops.dashboard import checkin

START = 1796714100  # 2026-12-08 07:15:00 UTC
SLUG = f"btc-updown-5m-{START}"


@pytest_asyncio.fixture
async def test_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(_db, "DB_PATH", tmp_path / "t.db")
    await _db.init_db()
    us._markets.clear()
    us._state.update(last_error=None, last_error_ts=None, last_quote_ts=None)
    return _db


def _event(status: str = "MARKET_STATUS_OPEN", ptb: str | None = "47469.66",
           settle: str | None = None, up_price: str | None = None) -> dict[str, Any]:
    sides = [{"description": "Yes", "long": True}, {"description": "No", "long": False}]
    if up_price is not None:
        sides[0]["price"], sides[1]["price"] = up_price, str(1 - float(up_price))
    return {"event": {"markets": [{
        "slug": "cpc-btc-updown-5m-2026-12-08-0715z",
        "status": status,
        "feeCoefficient": 0.11,
        "marketSides": sides,
        "assetPriceTerms": {
            "priceToBeat": None if ptb is None else {"value": ptb, "currency": "USD"},
            "settlementPrice": None if settle is None else {"value": settle, "currency": "USD"},
        },
    }]}}


BBO = {"marketData": {
    "state": "MARKET_STATE_OPEN",
    "bestBid": {"value": "0.1800", "currency": "USD"},
    "bestAsk": {"value": "0.1900", "currency": "USD"},
    "shortQuote": {"value": "0.82", "currency": "USD"},
    "bidDepth": 18, "askDepth": 81,
}}


class _Resp:
    def __init__(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
        self.status_code, self._body = status, body
        self.headers = headers or {}

    def json(self) -> Any:
        return self._body


class _Client:
    """Serves gateway paths from a dict; records every path asked for."""

    def __init__(self, routes: dict[str, tuple[int, Any]]) -> None:
        self.routes, self.calls = routes, []

    async def get(self, url: str) -> _Resp:
        path = url.removeprefix(us.GATEWAY)
        assert "fresh=" in path  # every request bypasses the CDN cache
        path = path.split("?", 1)[0]
        self.calls.append(path)
        route = self.routes.get(path, (404, None))
        return _Resp(*route)


def test_slugs_match_both_venues() -> None:
    assert us.window_start(START + 299) == START
    assert us.intl_slug(START) == SLUG
    assert us.us_event_slug(START) == "btc-updown-5m-2026-12-08-0715z"


def test_parse_bbo_maps_the_one_contract_to_up_and_down() -> None:
    q = us.parse_bbo(BBO)
    assert q == {"up_bid": 0.18, "up_ask": 0.19, "down_bid": 0.81, "down_ask": 0.82,
                 "bid_depth": 18.0, "ask_depth": 81.0}
    assert us.parse_bbo({"marketData": {"state": "MARKET_STATE_EXPIRED"}}) is None


def test_parse_event_reads_the_result_from_the_resolved_market() -> None:
    open_ = us.parse_event(_event())
    assert open_["outcome"] is None and open_["fee_coef"] == pytest.approx(0.11)
    assert open_["price_to_beat"] == pytest.approx(47469.66)
    down = us.parse_event(_event("MARKET_STATUS_RESOLVED", settle="47464.68", up_price="0"))
    assert down["outcome"] == "Down" and down["settle_price"] == pytest.approx(47464.68)
    # No side priced at 1 yet: fall back to settlement vs price to beat (ties go Up).
    tie = us.parse_event(_event("MARKET_STATUS_RESOLVED", settle="47469.66"))
    assert tie["outcome"] == "Up"
    assert us.parse_event({"event": {"markets": []}}) is None


@pytest.mark.asyncio
async def test_records_quotes_then_the_result(test_db) -> None:
    ev = f"/v1/events/slug/{us.us_event_slug(START)}"
    bbo = "/v1/markets/cpc-btc-updown-5m-2026-12-08-0715z/bbo"
    client = _Client({ev: (200, _event()), bbo: (200, BBO)})
    assert await us.record_quote(client, now=START + 20)
    assert await us.record_quote(client, now=START + 30)
    assert client.calls.count(ev) == 1  # the market is cached once its price to beat is known
    async with _db.connect() as db:
        async with db.execute("SELECT * FROM us_venue_quotes ORDER BY ts") as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        async with db.execute("SELECT * FROM us_venue_windows") as cur:
            win = dict(await cur.fetchone())
    assert len(rows) == 2 and rows[0]["window_slug"] == SLUG and rows[0]["up_ask"] == 0.19
    assert rows[0]["remaining_s"] == pytest.approx(280)
    assert win["outcome"] is None and win["fee_coef"] == pytest.approx(0.11)

    # Not due until a minute after the window ends.
    assert await us.resolve_due(client, now=START + 330) == 0
    client.routes[ev] = (200, _event("MARKET_STATUS_RESOLVED", settle="47464.68", up_price="0"))
    assert await us.resolve_due(client, now=START + 370) == 1
    async with _db.connect() as db:
        async with db.execute("SELECT outcome, settle_price FROM us_venue_windows") as cur:
            win = dict(await cur.fetchone())
    assert win == {"outcome": "Down", "settle_price": pytest.approx(47464.68)}


@pytest.mark.asyncio
async def test_gives_up_on_a_window_that_never_resolves_and_says_so(test_db) -> None:
    ev = f"/v1/events/slug/{us.us_event_slug(START)}"
    bbo = "/v1/markets/cpc-btc-updown-5m-2026-12-08-0715z/bbo"
    client = _Client({ev: (200, _event()), bbo: (200, BBO)})
    await us.record_quote(client, now=START + 20)
    assert await us.resolve_due(client, now=START + 400) == 0
    await us.resolve_due(client, now=START + 300 + us.RESOLVE_GIVE_UP_S + 5)
    async with _db.connect() as db:
        async with db.execute("SELECT outcome, resolved_at, attempts FROM us_venue_windows") as cur:
            win = dict(await cur.fetchone())
    assert win["outcome"] is None and win["resolved_at"] and win["attempts"] == 2
    assert "unresolved" in us._state["last_error"]
    # Not retried again.
    assert await us.resolve_due(client, now=START + 300 + us.RESOLVE_GIVE_UP_S + 60) == 0


@pytest.mark.asyncio
async def test_a_missing_market_is_reported_not_raised(test_db) -> None:
    assert not await us.record_quote(_Client({}), now=START + 20)
    assert "HTTP 404" in us._state["last_error"]


def test_compare_lines_bot_trades_up_with_us_prices_and_results() -> None:
    quotes = {SLUG: [(START + 100.0, 0.60, 0.42), (START + 200.0, 0.70, 0.32)],
              "other": [(START + 400.0, 0.5, 0.5)]}
    windows = {SLUG: {"outcome": "Up", "price_to_beat": 47469.66, "fee_coef": 0.11},
               "other": {"outcome": None}}
    trades = [
        # Bought Up at 58¢ here with a 70% chance; the US ask 5 s later was 60¢.
        {"window_slug": SLUG, "side": "Up", "opened_ts": START + 105.0, "entry_price": 0.58,
         "chance": 0.70, "intl_pnl": 1.9, "intl_won": True},
        # Up at 66¢ (chance 72%): US ask 70¢ leaves 2¢ minus the fee -> no trade there.
        {"window_slug": SLUG, "side": "Up", "opened_ts": START + 195.0, "entry_price": 0.66,
         "chance": 0.72, "intl_pnl": 1.6, "intl_won": True},
        # Too far from any US quote: not counted.
        {"window_slug": SLUG, "side": "Up", "opened_ts": START + 150.0, "entry_price": 0.6,
         "chance": 0.8, "intl_pnl": 1.0, "intl_won": True},
    ]
    out = us.compare(trades, quotes, windows, {SLUG: 47468.06}, edge_min=0.02, default_coef=0.06)
    fee = lambda p: 0.11 * p * (1 - p)  # noqa: E731
    assert out["checked"] == 2 and out["windows_logged"] == 2 and out["windows_resolved"] == 1
    assert out["same_trade_us_pnl_usd"] == pytest.approx(
        round(5 * (1 - 0.60 - fee(0.60)) + 5 * (1 - 0.70 - fee(0.70)), 2))
    assert out["intl_pnl_usd"] == pytest.approx(3.5)
    assert out["would_trade"] == 1 and out["would_trade_wins"] == 1
    assert out["us_price_higher"] == 2 and out["avg_price_gap"] == pytest.approx(0.03)
    assert out["outcome_compared"] == 2 and out["outcome_disagree"] == 0
    assert out["avg_ptb_gap_usd"] == pytest.approx(1.6)
    assert out["fee_coef"] == pytest.approx(0.11)


def test_disabled_by_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("US_VENUE_SHADOW", "off")
    assert not us.enabled()
    monkeypatch.delenv("US_VENUE_SHADOW")
    assert us.enabled()


# ------------------------------------------------------------------ check-in


def _simple(**over: Any) -> dict[str, Any]:
    base = {
        "bot": {"state": "running", "mode": "paper"},
        "wallet": {"cash_usd": 689.25, "equity_usd": 697.10, "initial_usd": 500, "pnl_pct": 0.394},
        "uptime": {"asleep_last_24h_s": 0, "sleeps_last_24h": 0, "loop_stalled": False},
        "rules": {"trade_shares": 10, "fee_rate": 0.06},
        "accuracy": {"won": 0.694, "price_paid": 0.625},
        "strategies": [
            {"id": "main", "name": "This bot", "verdict": "luck", "trades": 490, "windows": 260,
             "per_trade_usd": 0.27, "per_trade_range_usd": 0.4},
            {"id": "pricing_v0", "name": "Original rules", "verdict": "retired", "trades": 794},
            {"id": "learned_strict_v1", "name": "Strict", "verdict": "luck", "trades": 196},
        ],
        "strategy_band_z": 2.89,
        "candidate": {"name": "Strict", "verdict": "too_early", "trades": 3},
    }
    base.update(over)
    return base


def test_checkin_all_clear_reads_in_plain_english() -> None:
    out = checkin.summarize(_simple(), [], [1.2, -0.5, 2.0], now=1_800_000_000.0)
    assert out["ok"] and out["problems"] == []
    text = " ".join(out["lines"])
    assert "$697.10" in text and "+$190.33 since the switch to $500" in text
    assert "Last 24 hours: 3 trades, 2 won, +$2.70 after fees." in text
    assert "None of the 2 active strategies has beaten luck yet (strict band, z = 2.89)." in text
    assert "490 trades in 260 windows" in text and "3 of 50 trades" in text
    assert "break-even after fees is 63.9%" in text


def test_checkin_puts_problems_first() -> None:
    simple = _simple(
        bot={"state": "stopped", "mode": "paper"},
        uptime={"asleep_last_24h_s": 7200, "sleeps_last_24h": 2},
        wallet={"cash_usd": 150.0, "equity_usd": 150.0, "initial_usd": 500, "pnl_pct": -0.7},
    )
    blocks = ["today's spending limit is used up."] * 5 + ["the price moved away."]
    out = checkin.summarize(simple, blocks, [], now=1_800_000_000.0)
    assert not out["ok"] and out["blocked_24h"] == 6
    joined = " ".join(out["problems"])
    assert "stopped" in joined and "2.0 hours" in joined and "$150.00" in joined
    assert "6 trades were refused" in joined and "5 because today's spending limit is used up" in joined


def test_checkin_names_a_strategy_beyond_luck_and_reports_the_us_check() -> None:
    strategies = [{"id": "raw_wide_v1", "name": "No edge limit", "verdict": "ahead", "trades": 600,
                   "per_trade_usd": 0.3, "per_trade_range_usd": 0.2}]
    us_report = {"enabled": True, "windows_logged": 40, "windows_resolved": 38, "checked": 12,
                 "same_trade_us_pnl_usd": -1.5, "intl_pnl_usd": 3.0, "would_trade": 4,
                 "would_trade_us_pnl_usd": 0.8, "outcome_compared": 12, "outcome_disagree": 1,
                 "last_quote_ts": 1_800_000_000.0 - 5, "last_error": None}
    out = checkin.summarize(_simple(strategies=strategies, candidate=None), [], [],
                            now=1_800_000_000.0, us=us_report)
    text = " ".join(out["lines"])
    assert "No edge limit is ahead by more than luck: 600 trades" in text
    assert "made -$1.50 vs +$3.00 here" in text and "disagreed" in text and "1 of 12" in text
    stale = dict(us_report, last_quote_ts=1_800_000_000.0 - 3600, last_error="bbo: HTTP 500")
    out = checkin.summarize(_simple(), [], [], now=1_800_000_000.0, us=stale)
    assert any("stopped logging" in p and "HTTP 500" in p for p in out["problems"])


@pytest.mark.asyncio
async def test_checkin_queries_run_on_the_real_schema(test_db) -> None:
    assert await checkin.load_day(1_800_000_000.0) == []
    assert await checkin.load_blocks(1_800_000_000.0) == []
    report = await us.report(edge_min=0.02, default_coef=0.06)
    assert report["windows_logged"] == 0 and report["checked"] == 0


@pytest.mark.asyncio
async def test_report_matches_a_settled_bot_trade_from_the_ledger(test_db) -> None:
    from datetime import UTC, datetime

    iso = lambda t: datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds")  # noqa: E731
    async with _db.connect() as db:
        await db.execute(
            "INSERT INTO us_venue_windows(window_slug, us_slug, start_ts, price_to_beat, outcome, fee_coef) "
            "VALUES (?, 'x', ?, 47469.66, 'Up', 0.11)", (SLUG, START))
        await db.execute(
            "INSERT INTO us_venue_quotes(window_slug, created_at, ts, up_ask, down_ask) "
            "VALUES (?, 'x', ?, 0.60, 0.42)", (SLUG, START + 100.0))
        await db.execute(
            "INSERT INTO paper_positions(position_id, opened_at, window_slug, side, state, entry_price, "
            "notional_usd, shares, edge, exit_price) VALUES (1, ?, ?, 'Up', 'closed', 0.58, 5.8, 10, 0.12, 1.0)",
            (iso(START + 104), SLUG))
        # 10 shares at 58¢ with a 14.6¢ fee, settled at $1: +$4.054 after fees.
        await db.execute(
            "INSERT INTO paper_wallet_transactions(created_at, position_id, window_slug, transaction_type, "
            "amount_usd, cash_after_usd, fee_usd) VALUES (?, 1, ?, 'BUY', -5.8, 0, 0.146)",
            (iso(START + 104), SLUG))
        await db.execute(
            "INSERT INTO paper_wallet_transactions(created_at, position_id, window_slug, transaction_type, "
            "amount_usd, cash_after_usd, fee_usd) VALUES (?, 1, ?, 'SETTLEMENT', 10.0, 0, 0)",
            (iso(START + 360), SLUG))
        await db.commit()
    out = await us.report(edge_min=0.02, default_coef=0.06)
    assert out["checked"] == 1 and out["intl_pnl_usd"] == pytest.approx(round(4.054 / 2, 2))
    # Chance 70% (58¢ + 12¢ edge) vs 60¢ + fee 2.64¢ at the US price: still 7.4¢ -> trades.
    assert out["would_trade"] == 1 and out["outcome_disagree"] == 0 and out["outcome_compared"] == 1



@pytest.mark.asyncio
async def test_a_cached_quote_is_not_recorded(test_db) -> None:
    ev = f"/v1/events/slug/{us.us_event_slug(START)}"
    bbo = "/v1/markets/cpc-btc-updown-5m-2026-12-08-0715z/bbo"
    client = _Client({ev: (200, _event()), bbo: (200, BBO, {"age": "21"})})
    assert not await us.record_quote(client, now=START + 20)
    assert "21s old" in us._state["last_error"]
    async with _db.connect() as db:
        async with db.execute("SELECT COUNT(*) AS n FROM us_venue_quotes") as cur:
            assert (await cur.fetchone())["n"] == 0
