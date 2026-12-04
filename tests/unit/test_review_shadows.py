"""2026-11-23 review follow-ups: new shadow candidates, the limit-order (maker)
shadow, the 15-minute shadow snapshot and their strategies-table rows."""
from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio

import db as _db
from polymarket_bot import learning, paper
from polymarket_bot.paper import BookTop, PaperSnapshot
from polymarket_bot.shadow import followups, ledger, maker, runner
from polymarket_bot.shadow.fees import net_pnl_per_share
from polymarket_exec.ops.dashboard import simple_view

SLUG = "btc-updown-5m-1700000000"


@pytest_asyncio.fixture
async def test_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(_db, "DB_PATH", tmp_path / "t.db")
    await _db.init_db()
    return _db


@pytest.fixture
def identity_fit():
    """A fitted blend that returns the raw model (a=1, b=0)."""
    fit = learning.Fit(
        a_model=1.0, b_market=0.0, active=True, reason="test", fitted_at=0,
        windows=100, holdout_windows=20, brier_model=0.2, brier_market=0.2,
        brier_learned=0.19,
    )
    old = learning._current
    learning._set_current(fit)
    yield fit
    learning._set_current(old)


def _snapshot(**overrides: object) -> PaperSnapshot:
    base = dict(
        created_at="2026-11-23T00:00:00+00:00",
        window_slug=SLUG,
        market_question="Bitcoin Up or Down?",
        remaining_seconds=200,
        spot_price=61000.0,
        reference_price=60990.0,
        sigma_per_second=2.5e-5,
        market_up_price=0.70,
        market_down_price=0.31,
        fair_up_prob=0.78,
        edge=0.0,
        signal_side=None,
        confidence=0.0,
        notional_usd=0.0,
        reason="",
        feed_source="spot=chainlink_ws",
        up_best_bid=0.69,
        up_best_ask=0.70,
        down_best_bid=0.30,
        down_best_ask=0.31,
        quote_source="clob",
    )
    base.update(overrides)
    return PaperSnapshot(**base)  # type: ignore[arg-type]


# --- fixed-spec candidates --------------------------------------------------

class TestFollowupSignals:
    def test_band_takes_a_75_percent_chance(self, identity_fit) -> None:
        view = runner.build_view(_snapshot(fair_up_prob=0.76))
        sig = followups.learned_band_v1(view, followups.RULES_2026_11_23)
        assert sig is not None and sig.side == "Up"
        assert 0.70 <= sig.fair_prob < 0.85

    def test_band_skips_a_sure_thing(self, identity_fit) -> None:
        view = runner.build_view(_snapshot(
            fair_up_prob=0.97, up_best_bid=0.89, up_best_ask=0.90,
            down_best_bid=0.10, down_best_ask=0.11,
        ))
        assert followups.learned_band_v1(view, followups.RULES_2026_11_23) is None
        # ...which the bot's own rules would take (edge 7c, fee ~0.6c).
        assert followups._signal_at(view, followups.RULES_2026_11_23, "x", 0.97) is not None

    def test_strict_needs_4_cents_after_fees(self, identity_fit) -> None:
        # At a 70c ask the fee is ~1.5c a share.
        small = runner.build_view(_snapshot(fair_up_prob=0.75))  # 5c raw, ~3.5c net
        big = runner.build_view(_snapshot(fair_up_prob=0.77))  # 7c raw, ~5.5c net
        assert followups.learned_strict_v1(small, followups.RULES_2026_11_23) is None
        assert followups._signal_at(small, followups.RULES_2026_11_23, "x", 0.75) is not None
        assert followups.learned_strict_v1(big, followups.RULES_2026_11_23) is not None

    def test_learned_candidates_wait_for_a_fit(self) -> None:
        old = learning._current
        learning._set_current(None)
        try:
            view = runner.build_view(_snapshot())
            assert followups.learned_band_v1(view, followups.RULES_2026_11_23) is None
            assert followups.m15_learned_v1(view, followups.RULES_2026_11_23) is None
            assert followups.m15_raw_v1(view, followups.RULES_2026_11_23) is not None
        finally:
            learning._set_current(old)

    def test_frozen_spec_matches_the_11_23_settings(self) -> None:
        r = followups.RULES_2026_11_23
        assert (r.entry_edge_min, r.entry_edge_max) == (0.02, 0.50)
        assert (r.min_entry_price, r.max_entry_price) == (0.50, 0.95)
        assert r.entry_min_remaining_seconds == 60 and r.fee_rate == 0.07

    def test_models_for_routes_15m_candidates(self) -> None:
        main5 = runner.models_for("5m", main=True)
        main15 = runner.models_for("15m", main=True)
        extra = runner.models_for("15m", main=False)
        assert "m15_learned_v1" not in main5 and "learned_band_v1" in main5
        assert {"m15_learned_v1", "m15_raw_v1"} <= set(main15)
        assert set(extra) == {"m15_learned_v1", "m15_raw_v1"}


# --- limit-order (maker) shadow --------------------------------------------

def _q(**kw: object) -> maker.Quotes:
    base = dict(remaining_seconds=200, up_bid=0.69, up_ask=0.70, down_bid=0.30, down_ask=0.31)
    base.update(kw)
    return maker.Quotes(**base)  # type: ignore[arg-type]


class TestMakerDecide:
    def test_posts_at_the_bid_of_the_better_side(self) -> None:
        assert maker.decide(_q(), None, 0.75) == ("post", "Up", 0.69, 0.75)

    def test_needs_two_cents_at_the_bid(self) -> None:
        assert maker.decide(_q(), None, 0.70) is None

    def test_no_post_late_or_without_a_chance(self) -> None:
        assert maker.decide(_q(remaining_seconds=120), None, 0.80) is None
        assert maker.decide(_q(), None, None) is None

    def test_price_range(self) -> None:
        assert maker.decide(_q(up_bid=0.97, up_ask=0.98), None, 0.999) is None

    def test_touching_the_price_is_not_a_fill(self) -> None:
        order = maker.Order("Up", 0.69, 0.75)
        assert maker.decide(_q(up_ask=0.69, up_bid=0.68), order, 0.75) is None

    def test_trading_through_is_a_fill(self) -> None:
        order = maker.Order("Up", 0.69, 0.75)
        assert maker.decide(_q(up_ask=0.68, up_bid=0.67), order, 0.75) == ("fill",)

    def test_fill_checked_before_expiry(self) -> None:
        order = maker.Order("Up", 0.69, 0.75)
        assert maker.decide(_q(remaining_seconds=30, up_ask=0.60), order, None) == ("fill",)

    def test_expires_near_the_end(self) -> None:
        order = maker.Order("Up", 0.69, 0.75)
        assert maker.decide(_q(remaining_seconds=60), order, 0.75)[0] == "expire"

    def test_cancels_when_the_model_turns(self) -> None:
        order = maker.Order("Up", 0.69, 0.75)
        assert maker.decide(_q(), order, 0.60)[0] == "cancel"
        assert maker.decide(_q(), order, None) is None  # no model view: keep resting


class TestMakerStep:
    @pytest.mark.asyncio
    async def test_post_fill_settle_without_fee(self, test_db, identity_fit) -> None:
        assert await maker.step(_snapshot(fair_up_prob=0.75)) == "post"
        assert await maker.step(_snapshot(fair_up_prob=0.75)) is None  # resting
        filled = _snapshot(fair_up_prob=0.75, up_best_bid=0.66, up_best_ask=0.67)
        assert await maker.step(filled) == "fill"
        assert await maker.step(filled) is None  # one order a window
        assert await maker.order_counts() == {"filled": 1}
        await ledger.settle_open_shadow(
            window_slug=SLUG, outcome_side="Up", settlement_price=1.0,
            resolved_at="2026-11-23T00:05:00+00:00",
        )
        async with _db.connect() as conn:
            async with conn.execute(
                "SELECT entry_price, realized_pnl_usd FROM model_shadow_positions "
                "WHERE model_id = 'maker_learned_v1'"
            ) as cur:
                row = await cur.fetchone()
        assert row["entry_price"] == pytest.approx(0.69)
        # No taker fee on a maker fill: 5 shares x (1 - 0.69).
        assert row["realized_pnl_usd"] == pytest.approx(5 * 0.31)
        assert row["realized_pnl_usd"] > 5 * net_pnl_per_share(0.69, True)

    @pytest.mark.asyncio
    async def test_orders_on_past_windows_expire(self, test_db, identity_fit) -> None:
        assert await maker.step(_snapshot(fair_up_prob=0.75)) == "post"
        await maker.step(_snapshot(window_slug="btc-updown-5m-1700000300", fair_up_prob=0.5))
        counts = await maker.order_counts()
        assert counts.get("expired") == 1

    @pytest.mark.asyncio
    async def test_taker_rows_still_pay_the_fee(self, test_db) -> None:
        await ledger.record_shadow_signal(
            created_at="t", window_slug=SLUG, model_id="pricing_v0", side="Up",
            entry_price=0.69, fair_prob=0.75, edge=0.06, confidence=0.6, reason="r",
            notional_usd=3.45, shares=5.0, quote_source="clob", feed_source="f",
        )
        await ledger.settle_open_shadow(
            window_slug=SLUG, outcome_side="Up", settlement_price=1.0, resolved_at="t",
        )
        async with _db.connect() as conn:
            async with conn.execute(
                "SELECT realized_pnl_usd FROM model_shadow_positions"
            ) as cur:
                row = await cur.fetchone()
        assert row["realized_pnl_usd"] == pytest.approx(5 * net_pnl_per_share(0.69, True))


# --- 15-minute shadow snapshot ---------------------------------------------

class TestFifteenMinuteSnapshot:
    @pytest.mark.asyncio
    async def test_builds_from_base_spot_and_own_book(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = 1_795_481_200  # 7:46:40 ET -> 15m window started at :45
        start = now - now % 900
        calls = {"market": 0}

        async def fake_market(client, ts, *, asset, timeframe):
            calls["market"] += 1
            assert (asset, timeframe) == ("btc", "15m")
            return {
                "slug": f"btc-updown-15m-{start}", "window_start_ts": start,
                "clobTokenIds": '["u15", "d15"]', "outcomes": '["Up", "Down"]',
            }

        async def fake_book(client, token_id):
            return BookTop(0.52, 0.53, 10, 10) if token_id == "u15" else BookTop(0.46, 0.48, 10, 10)

        async def fake_ref(client, slug, start_ts):
            assert slug.startswith("btc-updown-15m-")
            return 60990.0

        monkeypatch.setattr(paper, "_now", lambda: now)
        monkeypatch.setattr(paper, "_fetch_current_market", fake_market)
        monkeypatch.setattr(paper, "_book_top", fake_book)
        monkeypatch.setattr(paper, "_get_window_reference", fake_ref)
        paper._m15_market_cache.clear()
        base = _snapshot()
        snap = await paper.build_15m_shadow_snapshot(None, base)  # type: ignore[arg-type]
        assert snap is not None
        assert snap.window_slug == f"btc-updown-15m-{start}"
        assert snap.remaining_seconds == start + 900 - now
        assert snap.up_best_ask == 0.53 and snap.down_best_ask == 0.48
        assert snap.spot_price == base.spot_price
        assert 0.5 < snap.fair_up_prob < 1.0
        # Discovery is cached for the window's life.
        await paper.build_15m_shadow_snapshot(None, base)  # type: ignore[arg-type]
        assert calls["market"] == 1

    @pytest.mark.asyncio
    async def test_neighbour_window_is_not_shadow_traded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Discovery that falls back to the next window returns None and is
        not retried on every tick."""
        now = 1_795_481_200
        start = now - now % 900
        calls = {"n": 0}

        async def fake_market(client, ts, *, asset, timeframe):
            calls["n"] += 1
            return {"slug": f"btc-updown-15m-{start + 900}", "window_start_ts": start + 900}

        monkeypatch.setattr(paper, "_now", lambda: now)
        monkeypatch.setattr(paper, "_fetch_current_market", fake_market)
        paper._m15_market_cache.clear()
        paper._m15_miss_at.clear()
        assert await paper.build_15m_shadow_snapshot(None, _snapshot()) is None  # type: ignore[arg-type]
        assert await paper.build_15m_shadow_snapshot(None, _snapshot()) is None  # type: ignore[arg-type]
        assert calls["n"] == 1

    @pytest.mark.asyncio
    async def test_skipped_when_the_feed_is_degraded(self) -> None:
        snap = await paper.build_15m_shadow_snapshot(
            None, _snapshot(feed_degraded=True)  # type: ignore[arg-type]
        )
        assert snap is None

    def test_timeframe_from_slug(self) -> None:
        assert paper._timeframe_from_slug("btc-updown-15m-1795481100") == "15m"
        assert paper._timeframe_from_slug(SLUG) == "5m"
        assert paper._timeframe_from_slug("nonsense") is None


# --- screen rows and messages ----------------------------------------------

class TestScreen:
    def test_new_rows_and_maker_fill_rate(self) -> None:
        raw = {
            "shadows": [{"model_id": "maker_learned_v1", "trades": 2, "wins": 1,
                         "avg_price": 0.6, "pnl_usd": 1.0, "pnl_sq": 1.0,
                         "first_at": "2026-11-24T00:00:00+00:00"}],
            "maker_orders": [
                {"model_id": "maker_learned_v1", "state": "filled", "n": 2},
                {"model_id": "maker_learned_v1", "state": "expired", "n": 6},
                {"model_id": "maker_learned_v1", "state": "posted", "n": 1},
            ],
        }
        rows = {r["id"]: r for r in simple_view._strategies(raw)}
        for sid in ("learned_band_v1", "learned_strict_v1", "m15_learned_v1",
                    "m15_raw_v1", "maker_learned_v1"):
            assert sid in rows
        mk = rows["maker_learned_v1"]
        assert (mk["orders_posted"], mk["orders_filled"]) == (8, 2)
        assert mk["fill_rate"] == pytest.approx(0.25)
        assert "orders_posted" not in rows["pricing_v0"]

    def test_bankroll_block_names_the_limit(self) -> None:
        text = simple_view.block_reason_plain(
            "daily bankroll cap: 998.83 + 4.26 USD exceeds 300.00 USD"
        )
        assert "$300" in text and "$998.83" in text and "midnight UTC" in text
