"""Shadow candidates from the 2026-11-23 review (paper only, fixed specs).

The review of 317 paper trades ("Fixing the Bitcoin Paper Trader") found the
bot loses most on coin-flip trades and on "sure things", makes money only when
its chance is 70–85%, pays fees on up to three trades per window that share
one outcome, and has never been tried on the 15-minute markets. Each idea is
pre-registered here as a FIXED spec — the settings the main bot used on
2026-11-23, plus one change — and is judged only on windows logged after it
starts. Nothing here trades; the strategies table compares them, fee-true.

* :func:`learned_band_v1`   — learned chances, only when the chance for the
  side bought is 70–85% (the one accuracy band that made money).
* :func:`learned_strict_v1` — learned chances with a 4¢ minimum edge after
  fees instead of 2¢; one trade per window (every shadow logs at most one).
* :func:`m15_learned_v1` / :func:`m15_raw_v1` — the bot's rules (learned /
  raw model) on the BTC **15-minute** windows, recorded from a second,
  shadow-only snapshot each tick (``paper._record_15m_shadow``). The learned
  blend was fitted on 5-minute windows; this row measures how well it carries.

The band edges and thresholds are hypotheses from ~3 days of data. Most such
slices die out of sample (docs/archive/FINDINGS.md §2), which is why they are
shadow rows and not settings.

Added 2026-12-04 (fee review: "make fewer trades, don't stack them"):

* :func:`bot_one_per_window_v1` — the main bot's LIVE Settings and the same
  chances it trades on (learned when it uses learning, else raw), but at most
  one trade per window (every shadow logs at most one). The bot may hold up to
  ``max_open_positions`` trades in one window, which share one outcome and
  each pay the fee; the gap between this row and "This bot" shows what the
  extra trades add after fees.
"""
from __future__ import annotations

from dataclasses import replace

from polymarket_bot import learning, runtime_knobs, strategy
from polymarket_bot.shadow.fees import FROZEN_FEE_GATE_RATE
from polymarket_bot.shadow.learned import _signal_at
from polymarket_bot.shadow.types import ShadowSignal, SnapshotView

# The main bot's Settings on 2026-11-23 (set 2026-11-18 8:06 PM MT), frozen so
# a later Settings change never moves these candidates.
RULES_2026_11_23 = strategy.StrategyParams(
    min_trade_usd=1.0,
    max_trade_usd=5.0,
    entry_edge_min=0.02,
    min_confidence=0.50,
    entry_min_remaining_seconds=60,
    max_entry_price=0.95,
    min_entry_price=0.50,
    entry_edge_max=0.50,
    fee_rate=FROZEN_FEE_GATE_RATE,  # frozen: the 0.07 in force on 2026-11-23
)

BAND_MIN, BAND_MAX = 0.70, 0.85
STRICT_EDGE_MIN = 0.04


def _learned_up(view: SnapshotView) -> float | None:
    return learning.adjust(view.fair_up, view.up_ask, view.down_ask, require_active=False)


def learned_band_v1(
    view: SnapshotView, params: strategy.StrategyParams
) -> ShadowSignal | None:
    """Learned chances, bot rules, only when the bought side's chance is 70–85%."""
    up = _learned_up(view)
    if up is None:
        return None
    sig = _signal_at(view, RULES_2026_11_23, "learned 70-85%", up)
    if sig is None or not (BAND_MIN <= sig.fair_prob < BAND_MAX):
        return None
    return sig


def learned_strict_v1(
    view: SnapshotView, params: strategy.StrategyParams
) -> ShadowSignal | None:
    """Learned chances, bot rules with a 4¢ minimum edge after fees."""
    up = _learned_up(view)
    if up is None:
        return None
    rules = replace(RULES_2026_11_23, entry_edge_min=STRICT_EDGE_MIN)
    return _signal_at(view, rules, "learned 4c+", up)


def m15_learned_v1(
    view: SnapshotView, params: strategy.StrategyParams
) -> ShadowSignal | None:
    """The bot's rules with learned chances, on a 15-minute window."""
    up = _learned_up(view)
    if up is None:
        return None
    return _signal_at(view, RULES_2026_11_23, "15m learned", up)


def m15_raw_v1(
    view: SnapshotView, params: strategy.StrategyParams
) -> ShadowSignal | None:
    """The bot's rules with the raw pricing model, on a 15-minute window."""
    return _signal_at(view, RULES_2026_11_23, "15m raw", view.fair_up)


def bot_one_per_window_v1(
    view: SnapshotView, params: strategy.StrategyParams
) -> ShadowSignal | None:
    """The bot's live Settings and chances, one trade per window.

    ``params`` are the live Settings rules (``runner.LIVE_RULE_MODELS``). The
    chance follows the bot exactly: the learned blend when the "Use learned
    chances" setting is on AND the fit is active, otherwise the raw model.
    """
    up = None
    if runtime_knobs.cached("paper_learning"):
        up = learning.adjust(view.fair_up, view.up_ask, view.down_ask)
    if up is None:
        up = view.fair_up
    return _signal_at(view, params, "bot, 1 a window", up)
