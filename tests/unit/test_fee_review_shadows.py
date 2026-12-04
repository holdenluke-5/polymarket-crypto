"""2026-12-04 fee review: the Polymarket US fee rate, the hybrid limit-order
shadow (H1) and the bot's one-trade-a-window twin (O1)."""
from __future__ import annotations

import importlib
from pathlib import Path

import pytest
import pytest_asyncio

import db as _db
from polymarket_bot import learning, runtime_knobs
from polymarket_bot.paper import PaperSnapshot
from polymarket_bot.shadow import fees, followups, ledger, maker, runner
from polymarket_bot.shadow.fees import net_pnl_per_share, taker_fee_per_share
from polymarket_exec.ops.dashboard import simple_view

SLUG = "btc-updown-5m-1700000000"


@pytest_asyncio.fixture
async def test_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(_db, "DB_PATH", tmp_path / "t.db")
    await _db.init_db()
    return _db


def _fit(active: bool = True) -> learning.Fit:
    return learning.Fit(
        a_model=1.0, b_market=0.0, active=active, reason="test", fitted_at=0,
        windows=100, holdout_windows=20, brier_model=0.2, brier_market=0.2,
        brier_learned=0.19,
    )


@pytest.fixture
def identity_fit():
    """A fitted blend that returns the raw model (a=1, b=0)."""
    old = learning._current
    learning._set_current(_fit())
    yield
    learning._set_current(old)


def _snapshot(**overrides: object) -> PaperSnapshot:
    base = dict(
        created_at="2026-12-04T00:00:00+00:00",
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


def _q(**kw: object) -> maker.Quotes:
    base = dict(remaining_seconds=80, up_bid=0.69, up_ask=0.70, down_bid=0.30, down_ask=0.31)
    base.update(kw)
    return maker.Quotes(**base)  # type: ignore[arg-type]


# --- the fee rate ------------------------------------------------------------

class TestFeeRate:
    def test_default_is_polymarket_us(self) -> None:
        assert fees.DEFAULT_TAKER_FEE_RATE == 0.06
        assert taker_fee_per_share(0.5) == pytest.approx(0.015)
        assert fees.breakeven_winrate(0.625) == pytest.approx(0.625 + 0.06 * 0.625 * 0.375)

    def test_env_override_and_bad_values(self, monkeypatch: pytest.MonkeyPatch) -> None:
        try:
            monkeypatch.setenv("TAKER_FEE_RATE", "0.05")
            assert importlib.reload(fees).DEFAULT_TAKER_FEE_RATE == 0.05
            monkeypatch.setenv("TAKER_FEE_RATE", "nonsense")
            assert importlib.reload(fees).DEFAULT_TAKER_FEE_RATE == 0.06
            monkeypatch.setenv("TAKER_FEE_RATE", "0.9")
            assert importlib.reload(fees).DEFAULT_TAKER_FEE_RATE == 0.06
        finally:
            monkeypatch.delenv("TAKER_FEE_RATE", raising=False)
            importlib.reload(fees)

    def test_frozen_shadows_keep_their_entry_check(self) -> None:
        assert followups.RULES_2026_11_23.fee_rate == 0.07

    def test_who_pays_the_fee(self) -> None:
        assert fees.pays_taker_fee("pricing_v0", "anything")
        assert not fees.pays_taker_fee("maker_learned_v1", "taker: x")
        assert not fees.pays_taker_fee("hybrid_learned_v1", "maker: bought at the bid")
        assert fees.pays_taker_fee("hybrid_learned_v1", "taker: bought at the ask")
        assert fees.pays_taker_fee("hybrid_learned_v1", None)


# --- hybrid decision (pure) --------------------------------------------------

class TestHybridDecide:
    order = maker.Order("Up", 0.69, 0.75)

    def test_posts_like_the_maker(self) -> None:
        q = _q(remaining_seconds=200)
        assert maker.decide(q, None, 0.75, maker.HYBRID) == maker.decide(q, None, 0.75)

    def test_switches_to_the_ask_late_when_worth_it(self) -> None:
        # 80c chance, 70c ask, fee 1.26c -> 8.7c after the fee.
        assert maker.decide(_q(), self.order, 0.80, maker.HYBRID) == ("take", 0.70, 0.80)

    def test_keeps_resting_when_the_ask_edge_is_thin(self) -> None:
        # 72.5c chance: 2.5c at the ask before the fee, ~1.2c after it.
        assert maker.decide(_q(), self.order, 0.725, maker.HYBRID) is None

    def test_not_before_90_seconds(self) -> None:
        assert maker.decide(_q(remaining_seconds=91), self.order, 0.80, maker.HYBRID) is None
        assert maker.decide(_q(remaining_seconds=90), self.order, 0.80, maker.HYBRID)[0] == "take"

    def test_maker_only_never_takes(self) -> None:
        assert maker.decide(_q(), self.order, 0.80) is None

    def test_fill_and_expiry_still_come_first(self) -> None:
        assert maker.decide(_q(up_ask=0.68), self.order, 0.80, maker.HYBRID) == ("fill",)
        assert maker.decide(_q(remaining_seconds=60), self.order, 0.80, maker.HYBRID)[0] == "expire"

    def test_no_take_without_a_chance_or_outside_the_price_range(self) -> None:
        assert maker.decide(_q(), self.order, None, maker.HYBRID) is None
        hi = maker.Order("Up", 0.94, 0.999)
        assert maker.decide(_q(up_bid=0.95, up_ask=0.96), hi, 0.999, maker.HYBRID) is None


# --- hybrid through the database ---------------------------------------------

async def _pnl(model_id: str) -> tuple[float, float]:
    async with _db.connect() as conn:
        async with conn.execute(
            "SELECT entry_price, realized_pnl_usd FROM model_shadow_positions WHERE model_id = ?",
            (model_id,),
        ) as cur:
            row = await cur.fetchone()
    return float(row["entry_price"]), float(row["realized_pnl_usd"])


async def _settle_up() -> None:
    await ledger.settle_open_shadow(
        window_slug=SLUG, outcome_side="Up", settlement_price=1.0,
        resolved_at="2026-12-04T00:05:00+00:00",
    )


class TestHybridStep:
    @pytest.mark.asyncio
    async def test_taker_switch_pays_the_fee(self, test_db, identity_fit) -> None:
        assert await maker.step(_snapshot(fair_up_prob=0.80), maker.HYBRID) == "post"
        late = _snapshot(fair_up_prob=0.80, remaining_seconds=85)
        assert await maker.step(late, maker.HYBRID) == "take"
        assert await maker.step(late, maker.HYBRID) is None  # one order a window
        assert await maker.order_counts(maker.HYBRID_MODEL_ID) == {"taker": 1}
        await _settle_up()
        entry, pnl = await _pnl(maker.HYBRID_MODEL_ID)
        assert entry == pytest.approx(0.70)
        assert pnl == pytest.approx(5 * net_pnl_per_share(0.70, True))

    @pytest.mark.asyncio
    async def test_maker_fill_pays_no_fee(self, test_db, identity_fit) -> None:
        assert await maker.step(_snapshot(fair_up_prob=0.80), maker.HYBRID) == "post"
        filled = _snapshot(fair_up_prob=0.80, up_best_bid=0.66, up_best_ask=0.67)
        assert await maker.step(filled, maker.HYBRID) == "fill"
        await _settle_up()
        entry, pnl = await _pnl(maker.HYBRID_MODEL_ID)
        assert entry == pytest.approx(0.69)
        assert pnl == pytest.approx(5 * 0.31)

    @pytest.mark.asyncio
    async def test_step_all_runs_both_separately(self, test_db, identity_fit) -> None:
        out = await maker.step_all(_snapshot(fair_up_prob=0.80))
        assert out == {"maker_learned_v1": "post", "hybrid_learned_v1": "post"}
        late = _snapshot(fair_up_prob=0.80, remaining_seconds=85)
        out = await maker.step_all(late)
        assert out == {"maker_learned_v1": None, "hybrid_learned_v1": "take"}
        assert await maker.order_counts() == {"posted": 1}  # K1 still resting
        assert await maker.order_counts(maker.HYBRID_MODEL_ID) == {"taker": 1}

    @pytest.mark.asyncio
    async def test_settlement_uses_the_rate_in_force(self, test_db) -> None:
        await ledger.record_shadow_signal(
            created_at="t", window_slug=SLUG, model_id="pricing_v0", side="Up",
            entry_price=0.5, fair_prob=0.6, edge=0.1, confidence=0.6, reason="r",
            notional_usd=2.5, shares=5.0, quote_source="clob", feed_source="f",
        )
        await _settle_up()
        _entry, pnl = await _pnl("pricing_v0")
        assert pnl == pytest.approx(5 * (0.5 - 0.06 * 0.25))


# --- one trade a window ------------------------------------------------------

class TestOnePerWindow:
    def test_registered_on_live_rules(self) -> None:
        assert "bot_one_per_window_v1" in runner.LIVE_RULE_MODELS
        assert "bot_one_per_window_v1" in runner.models_for("5m", main=True)
        assert "bot_one_per_window_v1" not in runner.models_for("15m", main=False)

    def test_uses_learned_chance_only_when_the_bot_does(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Raw model says 72% (2c at a 70c ask: no trade at a 3c minimum);
        # a fitted blend that leans on the model says more.
        rules = followups.RULES_2026_11_23.__class__(
            **{**followups.RULES_2026_11_23.__dict__, "entry_edge_min": 0.03,
               "fee_rate": 0.0}
        )
        view = runner.build_view(_snapshot(fair_up_prob=0.72))
        old = learning._current
        try:
            learning._set_current(learning.Fit(
                a_model=2.0, b_market=0.0, active=True, reason="t", fitted_at=0,
                windows=100, holdout_windows=20, brier_model=0.2, brier_market=0.2,
                brier_learned=0.19,
            ))
            monkeypatch.setitem(runtime_knobs._cache, "paper_learning", True)
            assert followups.bot_one_per_window_v1(view, rules) is not None
            monkeypatch.setitem(runtime_knobs._cache, "paper_learning", False)
            assert followups.bot_one_per_window_v1(view, rules) is None
            # Learning on, but the fit hasn't passed its holdout: raw, like the bot.
            monkeypatch.setitem(runtime_knobs._cache, "paper_learning", True)
            fit = learning._current
            learning._set_current(learning.Fit(**{**fit.__dict__, "active": False}))
            assert followups.bot_one_per_window_v1(view, rules) is None
        finally:
            learning._set_current(old)


# --- screen ------------------------------------------------------------------

class TestScreen:
    def test_new_rows_and_hybrid_counts(self) -> None:
        raw = {
            "shadows": [],
            "maker_orders": [
                {"model_id": "hybrid_learned_v1", "state": "filled", "n": 2},
                {"model_id": "hybrid_learned_v1", "state": "taker", "n": 3},
                {"model_id": "hybrid_learned_v1", "state": "expired", "n": 5},
            ],
        }
        rows = {r["id"]: r for r in simple_view._strategies(raw)}
        assert "bot_one_per_window_v1" in rows
        h = rows["hybrid_learned_v1"]
        assert (h["orders_posted"], h["orders_filled"], h["orders_taker"]) == (10, 2, 3)
        assert h["fill_rate"] == pytest.approx(0.2)
        assert len(simple_view.STRATEGIES) == 18
        assert simple_view.TAKER_FEE_RATE == 0.06
