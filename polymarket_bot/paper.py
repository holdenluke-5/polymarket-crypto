"""BTC 5-minute trading engine (paper by default, live opt-in).

It discovers the current Polymarket BTC 5m market, prices it against the
SETTLEMENT feed (Polymarket's Chainlink BTC/USD stream — reference open via
the crypto-price REST API, live spot + sigma via the ws-live-data WebSocket,
issue #21), quotes the EXECUTABLE market from the CLOB order book for both
outcome tokens (issue #22), and records entries/exits in SQLite. In paper
mode (the default) no real orders are ever placed. When the operator selects
LIVE in the dashboard AND the live boot gate passes (private key + coherent
wallet), entries/exits are ALSO routed through
:class:`polymarket_exec.execution.live.LiveExecutor`, which places real risk-gated
orders on the Polymarket CLOB.

Data-source discipline (three sources, zero level-mixing):

* Chainlink (REST + WS) — reference open, live spot, sigma. Settlement truth.
* CLOB order book — executable best bid/ask/size per outcome token. The only
  prices the strategy trades against; paper BUYs fill at best ask, SELLs at
  best bid. Gamma ``outcomePrices`` are journaled (``gamma_up_price``) purely
  to quantify their staleness and are never used for pricing.
* Binance — volatility-shape fallback only (returns, never levels).

If the Chainlink feed is unavailable (WS stale AND no usable reference) the
engine opens NO new entries and journals ``skip: settlement feed degraded``;
existing positions still exit on book prices / time / window roll.
"""
from __future__ import annotations

import asyncio
import json
import math
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from config import (
    BINANCE_API_BASE,
    MARKET_TIMEFRAME_MINUTES,
    POLYMARKET_CLOB_API,
    POLYMARKET_CRYPTO_PRICE_API,
    POLYMARKET_GAMMA_API,
    POLYMARKET_LIVE_DATA_WS,
    CHAINLINK_STALE_SECONDS,
    PRINT_GRANULARITY_USD,
)
import config as _config
from polymarket_bot import market_selection as _market_selection
from polymarket_bot import runtime_knobs as _knobs
from polymarket_bot import paper_wallet
from db import connect, get_config, journal_live_order, notify, set_config
from logging_setup import get_logger
from polymarket_exec.connectors.chainlink_settlement import (
    ChainlinkSettlementConnector,
    ChainlinkWsFeed,
)
from polymarket_exec.execution.live import (
    DEFAULT_MIN_ORDER_SIZE,
    LiveExecutor,
    build_live_executor,
)
from polymarket_exec.execution.gate import (
    EntryRequest,
    RiskGate,
    build_gate_from_config,
)
from polymarket_bot.shadow.fees import DEFAULT_TAKER_FEE_RATE as PAPER_TAKER_FEE_RATE
from polymarket_bot import learning as _learning
from polymarket_bot import clob_ws as _clob_ws
from polymarket_bot.shadow import ledger as shadow_ledger
from polymarket_bot.shadow import maker as shadow_maker
from polymarket_bot.shadow import runner as shadow_runner
from polymarket_bot.strategy import (
    StrategyParams,
    drift_per_second,
    fair_up_probability,
    signal_from_executable_edges,
    sigma_per_second,
)

log = get_logger("paper")

# Live executor for the current run loop. None means pure paper mode.
_live_executor: LiveExecutor | None = None

# Shared risk gate for the current run loop (issue #64). In paper mode this
# is a standalone RiskGate; in live mode it is the LiveExecutor's gate (same
# object), so both paths reuse the same daily counters and gate decisions.
_risk_gate: RiskGate | None = None

# Settlement-aligned Chainlink WS feed for the current run loop (issue #21).
# None / stale means NO new entries (the tick journals why).
_chainlink_feed: ChainlinkWsFeed | None = None
# Order books pushed by the CLOB market WebSocket (clob_ws.py); paper only.
_clob_feed: _clob_ws.ClobBookFeed | None = None
# WebSocket book reads per token, so the REST cross-check rotates over every
# token the tick uses instead of always landing on the same one.
_book_reads: dict[str, int] = {}

# Reference open print per window_start_ts. The open is immutable once the
# provisional revision settles, so one stabilized REST read per window.
_reference_cache: dict[int, float] = {}

# Strategy-disabled snapshots (including live snapshots) keep this reason.
NO_STRATEGY_REASON = "skip: no strategy loaded"

# --- Loop heartbeat + generation (#147 watchdog) --------------------------
# The heartbeat is stamped at loop entry and after EVERY iteration (including
# failed ticks); a stalled age while the bot should be running means the loop
# is wedged on an unbounded await. The generation counter lets an abandoned
# (wedged, later un-wedged) loop detect it was superseded so it never clears
# the new loop's globals or writes state=stopped over a running successor.
_heartbeat_monotonic: float | None = None
_loop_generation: int = 0


def _beat() -> None:
    global _heartbeat_monotonic
    _heartbeat_monotonic = time.monotonic()


def heartbeat_age_seconds() -> float:
    """Seconds since the loop last completed an iteration (inf if never)."""
    if _heartbeat_monotonic is None:
        return float("inf")
    return time.monotonic() - _heartbeat_monotonic


def _is_current_generation(my_generation: int) -> bool:
    return _loop_generation == my_generation


# Minimum points in the WS 1s series before it is trusted for sigma;
# below this the engine falls back to Binance return SHAPE (never levels).
_MIN_CHAINLINK_SIGMA_POINTS = 30

BINANCE_API = BINANCE_API_BASE
FIVE_MINUTES = MARKET_TIMEFRAME_MINUTES * 60
WINDOW_SECONDS = {"5m": FIVE_MINUTES, "15m": 15 * 60}


def _strategy_params() -> StrategyParams:
    """Paper prototype parameters and sizing for the shadow candidate roster.

    Thresholds are heuristic defaults, not a claim of profitability. Sizing
    reads the runtime knob cache refreshed once per paper tick.
    """
    # Operator runtime per-trade cap (#50): when the dashboard control is set,
    # it governs the sizing ceiling too (unified with the gate's effective cap),
    # so the clip actually changes without a restart. Unset → knob default, i.e.
    # fully backward-compatible. The gate refreshed this value earlier this tick.
    override = _risk_gate.runtime_max_trade_usd if _risk_gate is not None else None
    max_trade_usd = (
        override if override is not None else _knobs.cached("paper_max_trade_usd")
    )
    # Entry rules are runtime knobs (defaults = the env config values), so the
    # simple screen's Settings panel changes them on the next tick, no restart.
    return StrategyParams(
        min_trade_usd=_knobs.cached("paper_min_trade_usd"),
        max_trade_usd=max_trade_usd,
        entry_edge_min=float(_knobs.cached("paper_entry_edge_min")),
        min_confidence=_config.PAPER_MIN_CONFIDENCE,
        entry_min_remaining_seconds=int(_knobs.cached("paper_entry_min_remaining_seconds")),
        entry_edge_max=float(_knobs.cached("paper_entry_edge_max")),
        min_entry_price=float(_knobs.cached("paper_min_entry_price")),
        max_entry_price=float(_knobs.cached("paper_max_entry_price")),
        fee_rate=PAPER_TAKER_FEE_RATE if _knobs.cached("paper_fee_aware") else 0.0,
    )


def _shadow_params() -> StrategyParams:
    """Frozen entry rules for the shadow roster.

    Each candidate races on ONE spec, so the roster reads the env config
    values, never the simple screen's Settings knobs (which _strategy_params
    follows). Only the twins in shadow_runner.LIVE_RULE_MODELS get live rules.
    """
    return StrategyParams(
        min_trade_usd=_knobs.cached("paper_min_trade_usd"),
        max_trade_usd=_knobs.cached("paper_max_trade_usd"),
        entry_edge_min=_config.PAPER_ENTRY_EDGE_MIN,
        min_confidence=_config.PAPER_MIN_CONFIDENCE,
        entry_min_remaining_seconds=_config.PAPER_ENTRY_MIN_REMAINING_SECONDS,
        entry_edge_max=_config.PAPER_ENTRY_EDGE_MAX,
        min_entry_price=_config.PAPER_MIN_ENTRY_PRICE,
    )


@dataclass(frozen=True)
class BookTop:
    """Top of one outcome token's CLOB book (best level = LAST array element)."""

    best_bid: float | None = None
    best_ask: float | None = None
    bid_size: float | None = None
    ask_size: float | None = None

    @property
    def crossed(self) -> bool:
        return (
            self.best_bid is not None
            and self.best_ask is not None
            and self.best_bid > self.best_ask
        )

    @property
    def buyable(self) -> bool:
        """An entry BUY needs an ask, on a book that is not crossed."""
        return self.best_ask is not None and not self.crossed


EMPTY_BOOK = BookTop()


@dataclass
class PaperSnapshot:
    created_at: str
    window_slug: str
    market_question: str
    remaining_seconds: int
    spot_price: float
    reference_price: float
    sigma_per_second: float
    # Executable prices: best ASK per side from the CLOB book (what a BUY
    # actually pays). None when that side has no ask this tick.
    market_up_price: float | None
    market_down_price: float | None
    fair_up_prob: float
    edge: float
    signal_side: str | None
    confidence: float
    notional_usd: float
    reason: str
    feed_source: str
    up_token_id: str = ""
    down_token_id: str = ""
    # CLOB top-of-book for both outcome tokens (issue #22).
    up_best_bid: float | None = None
    up_best_ask: float | None = None
    up_bid_size: float | None = None
    up_ask_size: float | None = None
    down_best_bid: float | None = None
    down_best_ask: float | None = None
    down_bid_size: float | None = None
    down_ask_size: float | None = None
    quote_source: str = "clob"
    # Gamma outcomePrices Up — journaled ONLY to quantify staleness vs the book.
    gamma_up_price: float | None = None
    # True when the Chainlink settlement feed could not price this tick;
    # entries are blocked and pricing-model-based exits are suppressed.
    feed_degraded: bool = False
    # Pre-calibration fair_up_prob — populated when a calibrator is active so
    # the dashboard can show raw vs calibrated and the journal stays auditable.
    # Equals fair_up_prob when the identity calibrator is in use.
    fair_up_prob_raw: float | None = None
    # One-second directional drift (mean 1s log-return) from the settlement
    # series, paired with sigma to form the regime input the adaptive-cushion
    # candidates consume (#94). In-memory only — not journaled to the tick
    # table — and defaults to 0.0 (neutral regime) so historical replays and
    # the many existing constructors are unaffected.
    drift_per_second: float = 0.0
    # Learned Up chance (polymarket_bot/learning.py) the PAPER entry decision
    # used this tick, or None when learning was off/inactive. fair_up_prob stays
    # the raw pricing model so the journal, the shadow roster and the replay
    # tools keep one meaning for it.
    decision_up_prob: float | None = None

    @property
    def has_executable_quote(self) -> bool:
        return self.up_best_ask is not None or self.down_best_ask is not None


@dataclass
class ModeStats:
    """PnL/win-rate aggregates for one execution mode (live or paper)."""

    closed_positions: int = 0
    total_pnl_usd: float = 0.0
    closed_notional_usd: float = 0.0
    win_rate: float | None = None
    avg_pnl_usd: float | None = None
    avg_hold_seconds: float | None = None
    open_positions: int = 0
    open_exposure_usd: float = 0.0


@dataclass
class ConnectivityStatus:
    """Per-source liveness summary read from the most recent tick.

    The dashboard renders this verbatim so an operator can prove the bot is
    talking to Polymarket even when no entries have fired — a gap between
    real trades is normally the model skipping (risk gate / lopsided book),
    not a disconnect, and that distinction must be visible.
    """

    tick_age_seconds: int | None = None
    tick_stale_after_seconds: int = 0
    spot_source: str | None = None
    reference_source: str | None = None
    vol_source: str | None = None
    quote_source: str | None = None
    has_book: bool = False
    last_skip_reason: str | None = None
    last_live_order_at: str | None = None


@dataclass
class PaperSummary:
    running_state: str
    open_positions: int
    closed_positions: int
    total_pnl_usd: float
    open_exposure_usd: float
    closed_notional_usd: float
    win_rate: float | None
    avg_pnl_usd: float | None
    avg_hold_seconds: float | None
    risk_state: str
    last_signal: str
    last_tick_at: str | None
    last_window_slug: str | None
    last_spot_price: float | None
    last_fair_up_prob: float | None
    last_up_price: float | None
    last_edge: float | None
    last_feed_source: str | None
    recent_positions: list[dict[str, Any]]
    live_stats: ModeStats = None  # type: ignore[assignment]
    paper_stats: ModeStats = None  # type: ignore[assignment]
    connectivity: ConnectivityStatus = None  # type: ignore[assignment]


def _loss_halt_stop_detail(gate: Any, mode: str) -> str | None:
    """Stop-detail string when the daily loss halt is breached (#76), else None.

    ``run_paper_loop`` calls this once per tick. A non-None result means: stop
    the bot, flatten, and surface this as LAST DETAIL so the operator knows to
    Reset the tally before pressing Start. Returns None when the gate is absent,
    within the limit, or the operator has the bypass on.

    LIVE mode only (#146): a breached PAPER line never hard-stops the loop —
    its entries are already blocked per tick by the gate's ``block_reason``,
    and stopping would also kill the shadow-race recorder and settlement on a
    line that risks zero capital (which silently froze the race on 07-02).
    ``_notify_paper_halt_pause`` surfaces the paused state instead.
    """
    if gate is None or not gate.loss_halt_breached():
        return None
    if mode != "live":
        return None
    pnl = gate.halt_pnl
    limit = gate.effective_daily_loss_halt_usd
    # Trailing high-water-mark floor (#112): peak - limit. Cite it (not a fixed
    # -limit), since the halt can fire at a POSITIVE pnl after a banked peak.
    return (
        f"Daily loss halt: live realized {pnl:+.2f} USD at/below trailing floor "
        f"{gate.loss_halt_floor:+.2f} (peak {gate.halt_peak:+.2f} − {limit:.2f} limit). "
        "Bot stopped & flattened — Reset the halt, then Start to resume."
    )


# One notification per breach episode (#146); re-arms when the halt clears
# (daily roll or operator reset) so the next episode notifies again.
_paper_halt_pause_notified = False


async def _notify_paper_halt_pause(gate: Any, mode: str) -> None:
    """Surface a breached PAPER halt as a pause, not a stop (#146)."""
    global _paper_halt_pause_notified
    breached = mode != "live" and gate is not None and gate.loss_halt_breached()
    if not breached:
        _paper_halt_pause_notified = False
        return
    if _paper_halt_pause_notified:
        return
    _paper_halt_pause_notified = True
    await notify(
        "paper_halt_pause",
        f"Paper loss halt hit (realized {gate.halt_pnl:+.2f} at/below trailing "
        f"floor {gate.loss_halt_floor:+.2f}): paper entries paused until the "
        "daily window rolls or the halt is reset — the loop keeps running and "
        "shadow logging continues (#146).",
        {"halt_pnl": gate.halt_pnl, "floor": gate.loss_halt_floor},
    )
    log.warning(
        "paper_loop.loss_halt_pause",
        halt_pnl=gate.halt_pnl,
        floor=gate.loss_halt_floor,
    )


async def run_paper_loop(stop_event: threading.Event, mode: str | None = None) -> None:
    """Run until Stop is pressed or the process exits.

    Mode comes from ``BOT_MODE``: ``paper`` (default) journals simulated
    trades only; ``live`` ALSO routes entries/exits through the risk-gated
    LiveExecutor. Live boot refusal stops the loop — it never silently falls
    back to paper. The controller passes the ``mode`` Start decided on; when
    omitted it is read from the runtime selector (falling back to BOT_MODE).
    """
    global _live_executor, _chainlink_feed, _risk_gate, _loop_generation, _clob_feed
    # Watchdog bookkeeping (#147): claim a fresh generation and stamp the
    # heartbeat before any await, so a stall during startup is also visible.
    _loop_generation += 1
    my_generation = _loop_generation
    _beat()
    # Runtime mode selector (dashboard) overrides the env default; live still
    # passes the same boot gate. Falls back to BOT_MODE when unset.
    if mode is None:
        mode = await get_config("polymarket_bot.requested_mode", _config.BOT_MODE) or "paper"
    if mode == "live":
        try:
            executor = build_live_executor()
            await executor.start()
        except Exception as e:  # noqa: BLE001 — includes LiveBootRefused
            error = f"{type(e).__name__}: {e!s}"
            await set_config("polymarket_bot.state", "stopped")
            await set_config("polymarket_bot.mode", "live")
            await _set_detail(
                f"LIVE mode refused to start: {error} "
                "The bot did NOT fall back to paper mode and is not running."
            )
            await notify("live_boot_refused", f"Live mode boot refused: {error}")
            log.error("live_loop.boot_refused", error=error)
            return
        _live_executor = executor
        _risk_gate = executor.gate  # share state: counters, kill flag, cfg
    else:
        # Paper mode: same gate class, same persisted counters, same config.
        # "What paper does is what live would have done." is_live defaults False
        # so the paper gate halts on the paper (study) leg (#76). The loss-halt
        # bypass is re-read each tick via refresh_overrides and applies here too.
        _risk_gate = build_gate_from_config()
        await _risk_gate.load()
        await _risk_gate.refresh_overrides()

    # Settlement-aligned live spot (issue #21): the WS feed task lives and
    # dies with this loop. Until its first print arrives, ticks journal
    # "settlement feed degraded" and open no entries — by design.
    feed = ChainlinkWsFeed(
        url=POLYMARKET_LIVE_DATA_WS,
        stale_after_s=CHAINLINK_STALE_SECONDS,
    )
    feed_task = asyncio.create_task(feed.run())
    _chainlink_feed = feed
    # Live order books over the CLOB WebSocket (paper only; REST stays the
    # fallback and the live path never uses it).
    clob_feed: _clob_ws.ClobBookFeed | None = None
    clob_task: asyncio.Task[None] | None = None
    if mode != "live" and _config.CLOB_WS_QUOTES == "on":
        clob_feed = _clob_ws.ClobBookFeed(url=_config.POLYMARKET_CLOB_WS)
        clob_task = asyncio.create_task(clob_feed.run())
        _clob_feed = clob_feed

    await set_config("polymarket_bot.state", "running")
    await set_config("polymarket_bot.mode", mode)
    # Mark this run's start so the ribbon's session P&L covers THIS run only.
    await set_config(
        "polymarket_bot.session_start", datetime.now(UTC).isoformat(timespec="seconds")
    )
    if mode == "live":
        await _set_detail(
            "BTC LIVE loop running — orders are REAL. "
            f"Kill switch: touch {_config.KILL_SWITCH_PATH} to halt and cancel."
        )
        await notify("live_started", "BTC LIVE bot started — orders are real")
    else:
        await _set_detail("BTC paper loop running. No real orders will be placed.")
        await notify("paper_started", "BTC paper bot started")
        try:
            await _learning.load_saved()
        except Exception as e:  # noqa: BLE001 — learning must never block the loop
            log.warning("learning.load_failed", error=str(e))
    log.info("paper_loop.started", mode=mode)

    # Set when the daily loss halt trips (#76): the loop stops the bot and the
    # finally surfaces this as LAST DETAIL instead of the generic stop line.
    stop_detail: str | None = None
    try:
        while not stop_event.is_set():
            try:
                snapshot = await paper_tick_once()
                await _set_detail(_detail_from_snapshot(snapshot))
            except Exception as e:  # noqa: BLE001
                error = f"{type(e).__name__}: {e!s}"
                log.warning("paper_loop.tick_failed", error=error)
                await _set_detail(f"BTC {mode} loop tick failed: {error}")
            # Issue #76: a breached daily loss halt STOPS the bot (cancel +
            # flatten via the finally below), not just blocks entries — so the
            # operator resets the tally and restarts to resume trading.
            stop_detail = _loss_halt_stop_detail(_risk_gate, mode)
            if stop_detail is not None:
                log.warning("paper_loop.loss_halt_stop", detail=stop_detail)
                await notify("loss_halt_stop", stop_detail)
                break
            # Paper breach (#146): entries pause, the loop and the shadow
            # race keep running — notify once per episode.
            await _notify_paper_halt_pause(_risk_gate, mode)
            if _live_executor is None:
                try:
                    _learning.schedule_refit()
                except Exception as e:  # noqa: BLE001 — never break the loop
                    log.warning("learning.schedule_failed", error=str(e))
            _beat()  # #147: iteration completed (even a failed tick beats)
            await _sleep_interruptible(stop_event, float(_knobs.cached('paper_tick_seconds')))
    finally:
        if not _is_current_generation(my_generation):
            # A watchdog respawn superseded this loop while it was wedged
            # (#147). Its stop_event is set, so it exits here — but it must
            # NOT clear the successor's globals or write state=stopped over
            # a running loop. Only its own local feed gets torn down.
            log.warning(
                "paper_loop.superseded_exit", generation=my_generation
            )
            feed.stop()
            feed_task.cancel()
            if clob_feed is not None and clob_task is not None:
                clob_feed.stop()
                clob_task.cancel()
            return
        if _live_executor is not None:
            # Flatten BEFORE dropping the executor: this thread owns it, so
            # Stop can never paper-close a live position (which would strand
            # real tokens on the exchange with a ledger that says flat).
            try:
                await _live_executor.cancel_open(reason="LOOP_STOP")
            except Exception as e:  # noqa: BLE001
                log.warning("live_loop.stop_cancel_failed", error=str(e))
            try:
                await force_close_open_positions("STOP_REQUEST")
            except Exception as e:  # noqa: BLE001
                log.warning("live_loop.stop_flatten_failed", error=str(e))
            _live_executor = None
        _risk_gate = None
        _chainlink_feed = None
        feed.stop()
        feed_task.cancel()
        if clob_feed is not None and clob_task is not None:
            _clob_feed = None
            clob_feed.stop()
            clob_task.cancel()
            try:
                await clob_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        try:
            await feed_task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        await set_config("polymarket_bot.state", "stopped")
        await _set_detail(
            stop_detail
            or f"BTC {mode} loop stopped. No new entries will be opened."
        )
        await notify("paper_stopped", f"BTC {mode} bot stopped")
        log.info("paper_loop.stopped", mode=mode)


def _make_settlement_client() -> httpx.AsyncClient:
    """HTTP client for the Polymarket reference/settlement reads.

    HTTP/2 is REQUIRED (#120): the ``crypto-price`` endpoint is behind Cloudflare
    bot management, which 403s ("Just a moment...") a Chrome-spoofed request sent
    over HTTP/1.1 — real Chrome speaks HTTP/2, so the UA-vs-protocol mismatch
    reads as a bot. Over HTTP/2 the same request passes (measured 0/5 → 5/5).
    Without the reference price the bot SKIPs every window, so this is
    load-bearing for trading at all.
    """
    return httpx.AsyncClient(timeout=10.0, follow_redirects=True, http2=True)


async def paper_tick_once() -> PaperSnapshot:
    """One trading tick. Useful for tests and dashboard-driven smoke checks."""
    kill_active = False
    if _live_executor is not None:
        # Kill switch is checked every tick BEFORE any order can be placed.
        kill_active = await _live_executor.enforce_kill_switch()
    # Re-read paper override toggles so dashboard changes take effect on the
    # very next tick without needing a Stop/Start. No-op in live mode.
    # The runtime per-trade cap (#50) is re-read for BOTH modes — it is a
    # tuning knob the operator sets from the dashboard, not a paper-only
    # safety override.
    if _risk_gate is not None:
        await _risk_gate.refresh_overrides()
        await _risk_gate.refresh_runtime_limits()
    # Dashboard-editable strategy/behavior knobs (#206) — re-read every tick so
    # an operator change applies without a restart, same as the gate above.
    await _knobs.refresh_cache()
    async with _make_settlement_client() as client:
        snapshot = await _build_snapshot(
            client, allow_paper_strategy=_live_executor is None
        )
        await _log_tick(snapshot)
        await _close_due_positions(snapshot, client)
        if not kill_active:
            await _maybe_open_position(snapshot)
        await _record_and_settle_shadow(snapshot, client)
    return snapshot


async def force_close_open_positions(exit_reason: str = "STOP_REQUEST") -> int:
    """Close all open positions; returns how many actually closed.

    In live mode a position only counts as closed when the executor confirmed
    the flatten — failed live exits keep their ledger rows OPEN so they are
    retried (or escalated to the operator) instead of stranding real tokens.

    Without a live executor, LIVE rows are never touched: a paper close would
    mark them flat at a fictional price while real tokens stay on the exchange.
    """
    async with connect() as db:
        async with db.execute(
            "SELECT * FROM paper_positions WHERE state = 'open' ORDER BY opened_at"
        ) as cur:
            positions = [dict(r) for r in await cur.fetchall()]
    if _live_executor is None:
        live_rows = [p for p in positions if p.get("mode") == "live"]
        if live_rows:
            log.warning(
                "force_close.live_rows_left_open",
                count=len(live_rows),
                reason="no live executor — flatten on Polymarket",
            )
        positions = [p for p in positions if p.get("mode") != "live"]
    if not positions:
        return 0
    async with _make_settlement_client() as client:
        snapshot = await _build_snapshot(
            client, allow_paper_strategy=_live_executor is None
        )
        closed = 0
        for pos in positions:
            if pos["window_slug"] != snapshot.window_slug:
                if await _close_rolled_position(pos, snapshot, client):
                    closed += 1
                continue
            if await _close_position(
                pos,
                snapshot,
                _current_price_for_side(snapshot, pos["side"]),
                exit_reason,
            ):
                closed += 1
    return closed


async def count_open_positions(mode: str | None = None) -> int:
    """Number of open rows in the position ledger (optionally one mode's)."""
    sql = "SELECT COUNT(*) AS n FROM paper_positions WHERE state = 'open'"
    params: tuple[str, ...] = ()
    if mode is not None:
        sql += " AND mode = ?"
        params = (mode,)
    async with connect() as db:
        async with db.execute(sql, params) as cur:
            return int((await cur.fetchone())["n"])


async def load_paper_summary() -> PaperSummary:
    """Dashboard summary from the SQLite paper ledger."""
    async with connect() as db:
        async with db.execute(
            "SELECT * FROM paper_ticks ORDER BY created_at DESC LIMIT 1"
        ) as cur:
            tick = await cur.fetchone()
        async with db.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(notional_usd), 0) AS exposure "
            "FROM paper_positions WHERE state = 'open'"
        ) as cur:
            open_row = await cur.fetchone()
        async with db.execute(
            # Re-baseline (issues #22/#28): KPIs aggregate only honest-quote
            # rows of the ACTIVE trade shape; other rows stay as audit trail.
            "SELECT COUNT(*) AS n, COALESCE(SUM(realized_pnl_usd), 0) AS pnl, "
            "COALESCE(SUM(notional_usd), 0) AS notional, "
            "SUM(CASE WHEN realized_pnl_usd > 0 THEN 1 ELSE 0 END) AS wins, "
            "AVG(realized_pnl_usd) AS avg_pnl, "
            "AVG(strftime('%s', closed_at) - strftime('%s', opened_at)) AS avg_hold "
            "FROM paper_positions WHERE state = 'closed' "
            "AND quote_source = 'clob' AND strategy_style = ?",
            (_knobs.cached('exit_style'),),
        ) as cur:
            closed = await cur.fetchone()
        async with db.execute(
            "SELECT * FROM paper_positions ORDER BY opened_at DESC LIMIT 10"
        ) as cur:
            recent = [dict(r) for r in await cur.fetchall()]
        # Per-mode aggregates: same KPI rules as the combined view (honest
        # CLOB quotes + active strategy style), partitioned by mode so live
        # alpha is never blended with paper-only fills (issues #22/#28).
        live_stats = await _mode_stats(db, "live")
        paper_stats = await _mode_stats(db, "paper")
        # Last live order touch: surfaced separately because a stale live
        # journal is the operator's clearest signal that the bot stopped
        # actually placing orders, even when ticks keep flowing.
        async with db.execute(
            "SELECT MAX(created_at) AS last_at FROM live_orders"
        ) as cur:
            last_live_row = await cur.fetchone()
        last_live_order_at = last_live_row["last_at"] if last_live_row else None

    last_signal = "none"
    if tick is not None:
        side = tick["signal_side"] or "SKIP"
        conf = tick["confidence"] if tick["confidence"] is not None else 0.0
        notional = tick["notional_usd"] if tick["notional_usd"] is not None else 0.0
        last_signal = f"{side} conf {conf:.2f} ${notional:.0f}: {tick['reason']}"

    open_count = int(open_row["n"] if open_row else 0)
    closed_count = int(closed["n"] if closed else 0)
    wins = int(closed["wins"] or 0) if closed else 0
    win_rate = (wins / closed_count) if closed_count else None
    avg_pnl = float(closed["avg_pnl"]) if closed and closed["avg_pnl"] is not None else None
    avg_hold = float(closed["avg_hold"]) if closed and closed["avg_hold"] is not None else None
    risk_state = _risk_state(open_count, tick["created_at"] if tick else None)
    connectivity = _connectivity_from_tick(tick, last_live_order_at)

    return PaperSummary(
        running_state="paper",
        open_positions=open_count,
        closed_positions=closed_count,
        total_pnl_usd=float(closed["pnl"] if closed else 0.0),
        open_exposure_usd=float(open_row["exposure"] if open_row else 0.0),
        closed_notional_usd=float(closed["notional"] if closed else 0.0),
        win_rate=win_rate,
        avg_pnl_usd=avg_pnl,
        avg_hold_seconds=avg_hold,
        risk_state=risk_state,
        last_signal=last_signal,
        last_tick_at=tick["created_at"] if tick else None,
        last_window_slug=tick["window_slug"] if tick else None,
        last_spot_price=_f(tick, "spot_price"),
        last_fair_up_prob=_f(tick, "fair_up_prob"),
        last_up_price=_f(tick, "market_up_price"),
        last_edge=_f(tick, "edge"),
        last_feed_source=tick["feed_source"] if tick else None,
        recent_positions=recent,
        live_stats=live_stats,
        paper_stats=paper_stats,
        connectivity=connectivity,
    )


async def _mode_stats(db: Any, mode: str) -> ModeStats:
    """KPI aggregate for one execution mode — same exclusions as the combined view."""
    async with db.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(notional_usd), 0) AS exposure "
        "FROM paper_positions WHERE state = 'open' AND mode = ?",
        (mode,),
    ) as cur:
        open_row = await cur.fetchone()
    async with db.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(realized_pnl_usd), 0) AS pnl, "
        "COALESCE(SUM(notional_usd), 0) AS notional, "
        "SUM(CASE WHEN realized_pnl_usd > 0 THEN 1 ELSE 0 END) AS wins, "
        "AVG(realized_pnl_usd) AS avg_pnl, "
        "AVG(strftime('%s', closed_at) - strftime('%s', opened_at)) AS avg_hold "
        "FROM paper_positions WHERE state = 'closed' "
        "AND quote_source = 'clob' AND strategy_style = ? AND mode = ?",
        (_knobs.cached('exit_style'), mode),
    ) as cur:
        closed = await cur.fetchone()
    closed_count = int(closed["n"] if closed else 0)
    wins = int(closed["wins"] or 0) if closed else 0
    win_rate = (wins / closed_count) if closed_count else None
    avg_pnl = float(closed["avg_pnl"]) if closed and closed["avg_pnl"] is not None else None
    avg_hold = float(closed["avg_hold"]) if closed and closed["avg_hold"] is not None else None
    return ModeStats(
        closed_positions=closed_count,
        total_pnl_usd=float(closed["pnl"] if closed else 0.0),
        closed_notional_usd=float(closed["notional"] if closed else 0.0),
        win_rate=win_rate,
        avg_pnl_usd=avg_pnl,
        avg_hold_seconds=avg_hold,
        open_positions=int(open_row["n"] if open_row else 0),
        open_exposure_usd=float(open_row["exposure"] if open_row else 0.0),
    )


def _connectivity_from_tick(
    tick: Any, last_live_order_at: str | None
) -> ConnectivityStatus:
    """Decompose the last tick's feed_source / book presence into per-source liveness.

    The tick itself proves the loop is alive AND that market discovery + book
    fetch + spot read succeeded. The feed_source string carries one label per
    source so a degraded sub-feed shows up here even when the loop keeps
    journaling ticks.
    """
    stale_after = int(max(_knobs.cached('paper_tick_seconds') * 3, 20))
    if tick is None:
        return ConnectivityStatus(
            tick_age_seconds=None,
            tick_stale_after_seconds=stale_after,
            last_live_order_at=last_live_order_at,
        )
    try:
        parsed = datetime.fromisoformat(str(tick["created_at"]).replace("Z", "+00:00"))
    except ValueError:
        parsed = None
    age = (
        max(0, int((datetime.now(UTC) - parsed).total_seconds()))
        if parsed is not None
        else None
    )
    parts = _parse_feed_source(tick["feed_source"])
    has_book = (
        tick["up_best_ask"] is not None
        or tick["down_best_ask"] is not None
        or tick["up_best_bid"] is not None
        or tick["down_best_bid"] is not None
    )
    return ConnectivityStatus(
        tick_age_seconds=age,
        tick_stale_after_seconds=stale_after,
        spot_source=parts.get("spot"),
        reference_source=parts.get("ref"),
        vol_source=parts.get("vol"),
        quote_source=parts.get("quotes") or (tick["quote_source"] if "quote_source" in tick.keys() else None),
        has_book=has_book,
        last_skip_reason=tick["reason"],
        last_live_order_at=last_live_order_at,
    )


def _parse_feed_source(raw: Any) -> dict[str, str]:
    """Parse 'spot=...;ref=...;vol=...;quotes=...' into a dict; lenient on shape."""
    if not isinstance(raw, str):
        return {}
    out: dict[str, str] = {}
    for chunk in raw.split(";"):
        if "=" not in chunk:
            continue
        k, v = chunk.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _f(row: Any, key: str) -> float | None:
    """Safe float for a nullable journal column (market prices can be None)."""
    if row is None:
        return None
    val = row[key]
    return float(val) if val is not None else None


def _risk_state(open_positions: int, last_tick_at: str | None) -> str:
    limit = max_open_positions()
    if open_positions > limit:
        if limit == 1:
            return "BREACH: more than one open BTC paper position"
        return f"BREACH: more than {limit} open BTC paper positions"
    if last_tick_at is None:
        return "IDLE: no ticks yet"
    try:
        ts = datetime.fromisoformat(last_tick_at.replace("Z", "+00:00"))
    except ValueError:
        return "UNKNOWN: bad tick timestamp"
    age = (datetime.now(UTC) - ts).total_seconds()
    if age > max(_knobs.cached('paper_tick_seconds') * 3, 20):
        return f"STALE: last tick {int(age)}s ago"
    return "OK"


def _now() -> int:
    """Wall clock in unix seconds — module-level so tests can pin time."""
    return int(time.time())


def _share_sized_notional(
    side: str | None,
    notional: float,
    up_ask: float | None,
    down_ask: float | None,
    trade_shares: float | None,
) -> float:
    """Resize a clip to a fixed share count when the operator set one (#89).

    Returns ``trade_shares × the chosen side's ask`` so the order sizes to ≈N
    shares. Falls through to the original dollar ``notional`` when no share
    target is set, no side was chosen, or the side has no usable ask.
    """
    if side is None or notional <= 0 or trade_shares is None:
        return notional
    side_ask = up_ask if side == "Up" else down_ask
    if side_ask and side_ask > 0:
        return trade_shares * side_ask
    return notional


async def _build_snapshot(
    client: httpx.AsyncClient, *, allow_paper_strategy: bool = False
) -> PaperSnapshot:
    now = _now()
    if allow_paper_strategy:
        selection = await _market_selection.get_selection()
        if selection.asset != "btc" or selection.timeframe not in WINDOW_SECONDS:
            raise RuntimeError(
                "Paper strategy supports BTC 5m and 15m markets only; "
                f"selected {selection.asset} {selection.timeframe}."
            )
        asset, timeframe = selection.asset, selection.timeframe
    else:
        # Strategy-free snapshots, including the live path, stay on BTC 5m.
        asset, timeframe = "btc", "5m"
    window_seconds = WINDOW_SECONDS[timeframe]
    market = await _fetch_current_market(
        client, now, asset=asset, timeframe=timeframe
    )
    start_ts = int(market["window_start_ts"])
    slug = str(market["slug"])
    question = str(market.get("question") or slug)
    remaining = max(0, start_ts + window_seconds - now)

    # Gamma is used for market DISCOVERY only. Its outcomePrices are
    # journaled to quantify staleness, never used for pricing (issue #22).
    gamma_up_price, _gamma_down_price = _outcome_prices(market)
    up_token_id, down_token_id = _outcome_token_ids(market)

    # Executable quotes: CLOB top-of-book for both outcome tokens — from the
    # market WebSocket when it is live and trusted (paper only), else REST.
    if _clob_feed is not None and allow_paper_strategy:
        _clob_feed.want("main", (up_token_id, down_token_id))
    up_book, up_ws = await _book_top_with_source(client, up_token_id)
    down_book, down_ws = await _book_top_with_source(client, down_token_id)
    quotes_label = "clob_ws" if (up_ws and down_ws) else "clob"

    # Settlement feed: spot from the Chainlink WS series (REST print poll as
    # fallback — same stream, same levels), reference open from the
    # crypto-price REST API (cached per window).
    spot, chainlink_closes = _chainlink_spot_and_closes()
    spot_source = "chainlink_ws" if spot is not None else "unavailable"
    if spot is None:
        rest_print = await _rest_spot_fallback(client, slug)
        if rest_print is not None:
            spot = rest_print[1]
            spot_source = "chainlink_rest_poll"
    reference = await _get_window_reference(client, slug, start_ts)

    sigma, vol_source = await _sigma_with_fallback(client, chainlink_closes)
    # Directional drift for the regime-adaptive candidates (#94), from the SAME
    # settlement series as sigma. Chainlink-only on purpose: a thin series ->
    # 0.0 -> neutral regime (candidates fall back to their fixed cushion), and
    # the Binance shape-fallback is a different instrument's level path, so its
    # drift direction would be misleading even though its return shape is fine
    # for volatility.
    drift = drift_per_second(chainlink_closes)

    degraded_reason: str | None = None
    if spot is None:
        degraded_reason = "chainlink spot unavailable (WS stale and REST poll failed)"
    elif reference is None:
        degraded_reason = "chainlink reference unavailable (REST)"

    if degraded_reason is None:
        fair_up = fair_up_probability(
            spot, reference, sigma, remaining, print_granularity=PRINT_GRANULARITY_USD
        )
    else:
        fair_up = 0.5
    # Learned chances (paper only): the raw model blended with the market's own
    # prices, once a fit has beaten the raw model on held-out windows.
    learned_up: float | None = None
    if degraded_reason is None and allow_paper_strategy and _knobs.cached("paper_learning"):
        learned_up = _learning.adjust(fair_up, up_book.best_ask, down_book.best_ask)
    decision_up = learned_up if learned_up is not None else fair_up

    # Edge against the EXECUTABLE price: a BUY of side X pays X's best ask.
    # A degraded feed pins fair_up at 0.5, so any "edge" against a lopsided
    # book would be an artifact — journal no edge at all in that state.
    # Journaled as market observations for the dashboard and the shadow
    # roster; nothing on the trading path acts on them.
    if degraded_reason is None:
        edge_up = decision_up - up_book.best_ask if up_book.buyable else None
        edge_down = (1.0 - decision_up) - down_book.best_ask if down_book.buyable else None
    else:
        edge_up = edge_down = None

    # The edge-threshold prototype is paper-only. A degraded feed always
    # takes precedence so its actual reason remains visible.
    side, confidence, notional = None, 0.0, 0.0
    if degraded_reason is not None:
        reason = f"skip: settlement feed degraded ({degraded_reason})"
    elif allow_paper_strategy:
        side, confidence, notional, reason = signal_from_executable_edges(
            edge_up,
            edge_down,
            remaining,
            up_book.best_ask,
            down_book.best_ask,
            _strategy_params(),
        )
    else:
        reason = NO_STRATEGY_REASON

    # Share-denominated sizing (#89): when the operator sets a target share count,
    # resize the clip to ≈N shares (notional = N × the chosen side's ask). The
    # live executor / paper fill still auto-bumps to the venue minimum (#87).
    if _risk_gate is not None:
        notional = _share_sized_notional(
            side, notional, up_book.best_ask, down_book.best_ask,
            _risk_gate.runtime_trade_shares,
        )

    candidate_edges = [e for e in (edge_up, edge_down) if e is not None]
    edge = max(candidate_edges) if candidate_edges else 0.0

    return PaperSnapshot(
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        window_slug=slug,
        market_question=question,
        remaining_seconds=remaining,
        spot_price=spot if spot is not None else 0.0,
        reference_price=reference if reference is not None else 0.0,
        sigma_per_second=sigma,
        drift_per_second=drift,
        market_up_price=up_book.best_ask,
        market_down_price=down_book.best_ask,
        fair_up_prob=fair_up,
        fair_up_prob_raw=fair_up,
        edge=edge,
        signal_side=side,
        confidence=confidence,
        notional_usd=notional,
        reason=reason,
        feed_source=(
            f"spot={spot_source};"
            f"ref={'chainlink_rest' if reference is not None else 'unavailable'};"
            f"vol={vol_source};quotes={quotes_label}"
        ),
        up_token_id=up_token_id,
        down_token_id=down_token_id,
        up_best_bid=up_book.best_bid,
        up_best_ask=up_book.best_ask,
        up_bid_size=up_book.bid_size,
        up_ask_size=up_book.ask_size,
        down_best_bid=down_book.best_bid,
        down_best_ask=down_book.best_ask,
        down_bid_size=down_book.bid_size,
        down_ask_size=down_book.ask_size,
        quote_source="clob",
        gamma_up_price=gamma_up_price,
        feed_degraded=degraded_reason is not None,
        decision_up_prob=learned_up,
    )


def _chainlink_spot_and_closes() -> tuple[float | None, list[float]]:
    """Latest Chainlink WS print and 1s series; (None, []) when stale/absent."""
    feed = _chainlink_feed
    if feed is None or not feed.is_fresh():
        return None, []
    latest = feed.latest()
    if latest is None:
        return None, []
    return latest[1], feed.recent_closes()


async def _rest_spot_fallback(
    client: httpx.AsyncClient, slug: str
) -> tuple[float, float] | None:
    """Near-live settlement print via REST when the WS feed is stale/down."""
    connector = _make_settlement_connector(client, slug)
    try:
        return await connector.get_recent_print()
    except Exception as e:  # noqa: BLE001
        log.warning("chainlink_spot.rest_fallback_failed", error=str(e))
        return None


async def _sigma_with_fallback(
    client: httpx.AsyncClient, chainlink_closes: list[float]
) -> tuple[float, str]:
    """Sigma from the Chainlink 1s series; Binance return SHAPE as fallback.

    Binance levels are never compared with Chainlink levels (measured basis
    ~ -$50.7, std $3.8) — log-returns are basis-free, so the fallback only
    borrows the volatility shape.
    """
    if len(chainlink_closes) >= _MIN_CHAINLINK_SIGMA_POINTS:
        return sigma_per_second(chainlink_closes), "chainlink_ws"
    try:
        _, closes = await _fetch_spot_and_recent_closes(client)
        return sigma_per_second(closes), "binance_shape_fallback"
    except Exception as e:  # noqa: BLE001
        log.warning("sigma_fallback.binance_failed", error=str(e))
        return sigma_per_second([]), "floor"


def _make_settlement_connector(
    client: httpx.AsyncClient, slug: str
) -> ChainlinkSettlementConnector:
    """Factory for the REST settlement connector — patchable in tests."""
    return ChainlinkSettlementConnector(
        client,
        api_base=POLYMARKET_CRYPTO_PRICE_API,
        referer_slug=slug,
    )


async def _get_window_reference(
    client: httpx.AsyncClient, slug: str, start_ts: int
) -> float | None:
    """Stabilized Chainlink open print for the window, cached per window."""
    cached = _reference_cache.get(start_ts)
    if cached is not None:
        return cached
    connector = _make_settlement_connector(client, slug)
    try:
        reference = await connector.get_reference_price(start_ts)
    except Exception as e:  # noqa: BLE001
        log.warning("chainlink_reference.fetch_failed", window_start_ts=start_ts, error=str(e))
        return None
    _reference_cache[start_ts] = reference
    # Prune anything older than an hour so the cache cannot grow unbounded.
    for ts in [ts for ts in _reference_cache if ts < start_ts - 3600]:
        _reference_cache.pop(ts, None)
    return reference


def _quote_source_label() -> str:
    # Still the CLOB book whichever transport delivered it; the transport is
    # in feed_source ("quotes=clob_ws"). Stats filter on quote_source='clob'.
    return "clob"


async def _book_top(client: httpx.AsyncClient, token_id: str) -> BookTop:
    """Top of book for one outcome token (WebSocket if trusted, else REST)."""
    book, _ws = await _book_top_with_source(client, token_id)
    return book


async def _book_top_with_source(
    client: httpx.AsyncClient, token_id: str
) -> tuple[BookTop, bool]:
    """(book, came_from_websocket). REST unless the paper WebSocket is trusted.

    Every ``VERIFY_EVERY_TICKS``-th WebSocket read of each token is checked against REST; a
    mismatch distrusts that book (fresh reconnect) and REST is used.
    """
    feed = _clob_feed
    if feed is None or _live_executor is not None:
        return await _fetch_clob_book(client, token_id), False
    top = feed.top(token_id)
    if top is None:
        return await _fetch_clob_book(client, token_id), False
    reads = _book_reads.get(token_id, 0) + 1
    if len(_book_reads) > 64:  # old windows' tokens
        _book_reads.clear()
    _book_reads[token_id] = reads
    book = BookTop(best_bid=top[0], bid_size=top[1], best_ask=top[2], ask_size=top[3])
    if reads % _clob_ws.VERIFY_EVERY_TICKS == 0:
        rest = await _fetch_clob_book(client, token_id)
        if rest.best_bid is None and rest.best_ask is None:
            return book, True  # REST failed: nothing to compare against
        if not _clob_ws.books_agree(top, rest.best_bid, rest.best_ask):
            feed.invalidate(
                token_id,
                f"ws bid/ask {top[0]}/{top[2]} vs rest {rest.best_bid}/{rest.best_ask}",
            )
            return rest, False
    return book, True


async def _fetch_clob_book(client: httpx.AsyncClient, token_id: str) -> BookTop:
    """Top-of-book for one outcome token from the public CLOB /book endpoint.

    CLOB books list levels worst-to-best, so the best level is the LAST
    element of each array (same convention as the live executor's
    ``_book_context``). Returns an empty book on any error — an empty book
    blocks entries, never crashes the tick.
    """
    if not token_id:
        return EMPTY_BOOK
    try:
        r = await client.get(
            f"{POLYMARKET_CLOB_API}/book", params={"token_id": token_id}
        )
        r.raise_for_status()
        data = r.json()
    except Exception as e:  # noqa: BLE001
        log.warning("clob_book.fetch_failed", token_id=token_id[:16], error=str(e))
        return EMPTY_BOOK
    if not isinstance(data, dict):
        return EMPTY_BOOK
    best_bid, bid_size = _best_level(data.get("bids"))
    best_ask, ask_size = _best_level(data.get("asks"))
    return BookTop(
        best_bid=best_bid, best_ask=best_ask, bid_size=bid_size, ask_size=ask_size
    )


def _best_level(levels: Any) -> tuple[float | None, float | None]:
    """(price, size) of the best level — the LAST element of a CLOB array."""
    if not isinstance(levels, list) or not levels:
        return None, None
    best = levels[-1]
    if not isinstance(best, dict):
        return None, None
    try:
        return float(best["price"]), float(best["size"])
    except (KeyError, TypeError, ValueError):
        return None, None


async def _fetch_current_market(
    client: httpx.AsyncClient,
    now: int,
    *,
    asset: str = "btc",
    timeframe: str = "5m",
) -> dict[str, Any]:
    window_seconds = WINDOW_SECONDS.get(timeframe)
    if window_seconds is None:
        raise ValueError(f"unsupported market timeframe {timeframe!r}")
    current_start = now - (now % window_seconds)
    # Try current first, then next and previous to handle boundary/API timing.
    for start_ts in (
        current_start,
        current_start + window_seconds,
        current_start - window_seconds,
    ):
        slug = f"{asset}-updown-{timeframe}-{start_ts}"
        data = await _gamma_get(client, "markets", {"slug": slug})
        market = _first(data)
        if market is None:
            event_data = await _gamma_get(client, "events", {"slug": slug})
            event = _first(event_data)
            markets = event.get("markets") if event else None
            market = markets[0] if isinstance(markets, list) and markets else None
        if market is None:
            continue
        market["window_start_ts"] = start_ts
        return market
    raise RuntimeError(
        f"Could not discover current {asset.upper()} {timeframe} "
        "Polymarket market."
    )


async def _gamma_get(
    client: httpx.AsyncClient, endpoint: str, params: dict[str, Any]
) -> Any:
    r = await client.get(f"{POLYMARKET_GAMMA_API}/{endpoint}", params=params)
    r.raise_for_status()
    return r.json()


async def _fetch_spot_and_recent_closes(client: httpx.AsyncClient) -> tuple[float, list[float]]:
    r = await client.get(
        f"{BINANCE_API}/api/v3/klines",
        params={"symbol": "BTCUSDT", "interval": "1s", "limit": 90},
    )
    r.raise_for_status()
    rows = r.json()
    closes = [float(row[4]) for row in rows if len(row) > 4]
    if not closes:
        raise RuntimeError("Binance returned no BTC closes.")
    return closes[-1], closes


def _outcome_prices(market: dict[str, Any]) -> tuple[float, float]:
    prices = _json_list(market.get("outcomePrices"))
    outcomes = _json_list(market.get("outcomes"))
    if len(prices) != 2:
        raise RuntimeError("BTC market did not expose two outcome prices.")
    up_idx = 0
    if len(outcomes) == 2:
        labels = [str(x).lower() for x in outcomes]
        if "up" in labels:
            up_idx = labels.index("up")
    down_idx = 1 - up_idx
    return float(prices[up_idx]), float(prices[down_idx])


def _outcome_token_ids(market: dict[str, Any]) -> tuple[str, str]:
    """(up_token_id, down_token_id) from the gamma market's clobTokenIds.

    The clobTokenIds list is aligned with the outcomes list. Returns empty
    strings when unavailable — live entries are then blocked, never guessed.
    """
    token_ids = _json_list(market.get("clobTokenIds"))
    if len(token_ids) != 2:
        return "", ""
    outcomes = _json_list(market.get("outcomes"))
    up_idx = 0
    if len(outcomes) == 2:
        labels = [str(x).lower() for x in outcomes]
        if "up" in labels:
            up_idx = labels.index("up")
    return str(token_ids[up_idx]), str(token_ids[1 - up_idx])


def _token_id_for_side(snapshot: PaperSnapshot, side: str) -> str:
    return snapshot.up_token_id if side == "Up" else snapshot.down_token_id


def _json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _first(value: Any) -> dict[str, Any] | None:
    if isinstance(value, list) and value:
        first = value[0]
        return first if isinstance(first, dict) else None
    return None


async def _log_tick(snapshot: PaperSnapshot) -> None:
    async with connect() as db:
        await db.execute(
            """
            INSERT INTO paper_ticks(
              created_at, window_slug, market_question, remaining_seconds,
              spot_price, reference_price, sigma_per_second, market_up_price,
              market_down_price, fair_up_prob, edge, signal_side, confidence,
              notional_usd, feed_source, reason,
              up_best_bid, up_best_ask, up_bid_size, up_ask_size,
              down_best_bid, down_best_ask, down_bid_size, down_ask_size,
              quote_source, gamma_up_price, learned_up_prob
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                      ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                snapshot.created_at,
                snapshot.window_slug,
                snapshot.market_question,
                snapshot.remaining_seconds,
                snapshot.spot_price,
                snapshot.reference_price,
                snapshot.sigma_per_second,
                snapshot.market_up_price,
                snapshot.market_down_price,
                snapshot.fair_up_prob,
                snapshot.edge,
                snapshot.signal_side,
                snapshot.confidence,
                snapshot.notional_usd,
                snapshot.feed_source,
                snapshot.reason,
                snapshot.up_best_bid,
                snapshot.up_best_ask,
                snapshot.up_bid_size,
                snapshot.up_ask_size,
                snapshot.down_best_bid,
                snapshot.down_best_ask,
                snapshot.down_bid_size,
                snapshot.down_ask_size,
                snapshot.quote_source,
                snapshot.gamma_up_price,
                snapshot.decision_up_prob,
            ),
        )
        await db.commit()


def max_open_positions() -> int:
    """How many BTC positions may be open at once.

    Paper: the operator's "Most trades open at once" setting (1 = the old
    one-at-a-time rule). LIVE: always 1 — the executor holds a single
    position (its singleton gate, issue #91) and live sizing was never
    validated for stacked entries.
    """
    if _live_executor is not None:
        return 1
    try:
        return max(1, int(_knobs.cached("paper_max_open_positions")))
    except (TypeError, ValueError):
        return 1


def _spacing_wait_seconds(
    snapshot: PaperSnapshot, open_rows: list[dict[str, Any]]
) -> int:
    """Seconds left before another entry may open in this window (0 = now).

    Counts from the newest position still OPEN in the snapshot's window, so
    one signal isn't bought on several ticks in a row. A window with no open
    position (a scalp exit, or the first entry) never waits.
    """
    spacing = int(_knobs.cached("paper_entry_spacing_seconds") or 0)
    if spacing <= 0:
        return 0
    now = _iso_seconds(snapshot.created_at)
    newest = max(
        (
            t
            for row in open_rows
            if row.get("window_slug") == snapshot.window_slug
            and (t := _iso_seconds(row.get("opened_at"))) is not None
        ),
        default=None,
    )
    if now is None or newest is None:
        return 0
    return max(0, int(math.ceil(spacing - (now - newest))))


def _iso_seconds(value: Any) -> float | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


async def _maybe_open_position(snapshot: PaperSnapshot) -> None:
    if not snapshot.signal_side or snapshot.notional_usd <= 0:
        return
    limit = max_open_positions()
    async with connect() as db:
        async with db.execute(
            "SELECT window_slug, opened_at FROM paper_positions WHERE state = 'open'"
        ) as cur:
            open_rows = [dict(r) for r in await cur.fetchall()]
        if len(open_rows) >= limit:
            log.info(
                "paper_entry.skipped_open_position",
                window_slug=snapshot.window_slug,
                side=snapshot.signal_side,
                open_positions=len(open_rows),
                limit=limit,
                reason="another position is already open"
                if limit == 1
                else f"{len(open_rows)} positions open, the most allowed at once",
            )
            return
        if _knobs.cached('exit_style') == "settle":
            # Entries per window are capped at the same limit (issue #28 kept
            # it to one): re-entering a window after a Stop sold the position
            # pays the spread again for the same signal — the churn that lost
            # the scalp-style soak. With a limit of 1 this is the old rule.
            async with db.execute(
                "SELECT COUNT(*) AS n FROM paper_positions WHERE window_slug = ?",
                (snapshot.window_slug,),
            ) as cur:
                window_count = int((await cur.fetchone())["n"])
            if window_count >= limit:
                log.info(
                    "paper_entry.skipped_window_already_traded",
                    window_slug=snapshot.window_slug,
                    side=snapshot.signal_side,
                    reason="settle style allows one entry per window"
                    if limit == 1
                    else f"settle style allows {limit} entries per window",
                )
                return
    wait = _spacing_wait_seconds(snapshot, open_rows)
    if wait > 0:
        log.info(
            "paper_entry.skipped_spacing",
            window_slug=snapshot.window_slug,
            side=snapshot.signal_side,
            wait_seconds=wait,
        )
        return
    # Honest paper fill (issue #22): a BUY fills at the side's best ASK,
    # capped by the top-of-book size. No ask means no executable entry.
    entry_price = (
        snapshot.market_up_price
        if snapshot.signal_side == "Up"
        else snapshot.market_down_price
    )
    if entry_price is None or entry_price <= 0:
        log.info(
            "paper_entry.skipped_no_ask",
            window_slug=snapshot.window_slug,
            side=snapshot.signal_side,
        )
        return
    top_size = (
        snapshot.up_ask_size if snapshot.signal_side == "Up" else snapshot.down_ask_size
    )
    notional = snapshot.notional_usd
    shares = notional / entry_price
    # Parity with live auto-bump (#87): round a sub-minimum clip up to the venue
    # share minimum so paper previews the same fill live would place.
    if shares < DEFAULT_MIN_ORDER_SIZE:
        shares = DEFAULT_MIN_ORDER_SIZE
        notional = shares * entry_price
    if top_size is not None:
        if top_size <= 0:
            log.info(
                "paper_entry.skipped_empty_top_of_book",
                window_slug=snapshot.window_slug,
                side=snapshot.signal_side,
            )
            return
        if shares > top_size:
            shares = top_size
            notional = shares * entry_price
            log.info(
                "paper_entry.size_capped_to_top_of_book",
                window_slug=snapshot.window_slug,
                side=snapshot.signal_side,
                shares=round(shares, 4),
                notional=round(notional, 4),
            )

    executor = _live_executor
    if executor is not None:
        # The ledger is authoritatively flat here (the open-row check above
        # returned none). A live ledger row closes only after a confirmed
        # venue flatten, so heal any phantom in-memory open-state the executor
        # may still hold (e.g. left by an interrupted stop/restart) — otherwise
        # its singleton gate blocks every entry with "max 1" (issue #91).
        await executor.resync_flat()
        # Live mode: the ledger row is written BEFORE the real order goes
        # out. Every failure mode of this ordering is benign: a failed
        # submit deletes the row (or, if even that write fails, the row is
        # later closed as a confirmed zero-fill), whereas submitting first
        # could leave a REAL position with no ledger row — unmanaged by
        # every exit path. The shared RiskGate runs inside submit_entry.
        position_id = await _insert_position_row(
            snapshot, entry_price, notional, shares
        )
        if position_id is None:
            raise RuntimeError("live position row was unexpectedly not created")
        result = await executor.submit_entry(
            token_id=_token_id_for_side(snapshot, snapshot.signal_side),
            side_price=entry_price,
            notional_usd=notional,
            window_slug=snapshot.window_slug,
        )
        if not result.ok:
            # Blocked/error — journaled in live_orders. Remove the
            # provisional row so the ledger mirrors live intent.
            await _delete_position_row(position_id)
            return
        entry_price = result.price or entry_price
        notional = result.notional_usd or notional
        shares = result.size or (notional / entry_price)
        await _update_position_terms(position_id, entry_price, notional, shares)
    else:
        # Paper mode: route the entry through the SAME RiskGate live uses
        # (issue #64). A paper trade that paper opens is one live would have
        # opened too; a paper trade live would have blocked is recorded in
        # live_orders with mode='paper' instead.
        gate = _risk_gate
        if gate is not None:
            blocked = gate.block_reason(
                EntryRequest(
                    notional_usd=notional,
                    position_open=False,  # already checked the ledger above
                    entry_order_resting=False,  # paper has no resting orders
                    # Same snapshot for both → slippage delta is 0; honest
                    # live-grade slippage parity requires re-quoting the book
                    # at this point (follow-up after issue #64).
                    side_price=entry_price,
                    best_ask=entry_price,
                )
            )
            if blocked is not None:
                await journal_live_order(
                    intent="ENTRY", side="BUY", status="BLOCKED",
                    window_slug=snapshot.window_slug,
                    token_id=_token_id_for_side(snapshot, snapshot.signal_side),
                    price=entry_price, size=shares, notional_usd=notional,
                    error=blocked, mode="paper",
                )
                log.info(
                    "paper_entry.blocked_by_gate",
                    window_slug=snapshot.window_slug,
                    side=snapshot.signal_side,
                    reason=blocked,
                )
                return
        position_id = await _insert_position_row(
            snapshot,
            entry_price,
            notional,
            shares,
            debit_paper_wallet=True,
        )
        if position_id is None:
            cash = await paper_wallet.cash_balance()
            required = round(
                entry_price * shares + paper_wallet.taker_fee(entry_price, shares), 4
            )
            reason = (
                f"paper wallet has insufficient cash: requires ${required:.2f} "
                f"including the trading fee, available ${cash:.2f}"
            )
            await journal_live_order(
                intent="ENTRY",
                side="BUY",
                status="BLOCKED",
                window_slug=snapshot.window_slug,
                token_id=_token_id_for_side(snapshot, snapshot.signal_side),
                price=entry_price,
                size=shares,
                notional_usd=notional,
                error=reason,
                mode="paper",
            )
            log.info(
                "paper_entry.blocked_by_wallet",
                window_slug=snapshot.window_slug,
                side=snapshot.signal_side,
                reason=reason,
            )
            await notify(
                "paper_wallet.entry_blocked",
                reason,
                {"window_slug": snapshot.window_slug, "required_usd": required},
            )
            return
        if gate is not None:
            await gate.record_buy_notional(round(entry_price * shares, 4))
    label = "LIVE" if executor is not None else "Paper"
    fee_note = ""
    if executor is None:
        fee_note = f" + ${paper_wallet.taker_fee(entry_price, shares):.2f} fee"
    await notify(
        "live_entry" if executor is not None else "paper_entry",
        f"{label} BUY {snapshot.signal_side} ${notional:.2f} @ {entry_price:.3f}{fee_note}",
        {"window_slug": snapshot.window_slug, "confidence": snapshot.confidence},
    )
    log.info(
        "paper_position.opened",
        mode="live" if executor is not None else "paper",
        window_slug=snapshot.window_slug,
        side=snapshot.signal_side,
        notional=notional,
        entry_price=entry_price,
    )


async def _insert_position_row(
    snapshot: PaperSnapshot,
    entry_price: float,
    notional: float,
    shares: float,
    *,
    debit_paper_wallet: bool = False,
) -> int | None:
    mode = "live" if _live_executor is not None else "paper"
    # Paper pays the venue taker fee at entry, in dollars, exactly like live
    # (#133): every paper profit and loss is after fees (Luke, 2026-11-18).
    # Live rows leave it NULL: the executor books its own fee-true PnL.
    entry_fee = paper_wallet.taker_fee(entry_price, shares) if debit_paper_wallet else None
    async with connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """
            INSERT INTO paper_positions(
              opened_at, window_slug, market_question, side, state, entry_price,
              notional_usd, shares, opened_spot, confidence, edge, entry_reason,
              feed_source, quote_source, strategy_style, mode, fees_usd
            ) VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                snapshot.created_at,
                snapshot.window_slug,
                snapshot.market_question,
                snapshot.signal_side,
                entry_price,
                notional,
                shares,
                snapshot.spot_price,
                snapshot.confidence,
                snapshot.edge,
                snapshot.reason,
                snapshot.feed_source,
                snapshot.quote_source,
                _knobs.cached('exit_style'),
                mode,
                entry_fee,
            ),
        )
        position_id = int(cur.lastrowid or 0)
        if debit_paper_wallet:
            cash_after = await paper_wallet.apply_cash_flow(
                db,
                position_id=position_id,
                window_slug=snapshot.window_slug,
                transaction_type="BUY",
                amount_usd=entry_price * shares,
                fee_usd=entry_fee or 0.0,
                details={
                    "entry_price": entry_price,
                    "shares": shares,
                    "notional_usd": notional,
                    "fee_usd": entry_fee,
                },
            )
            if cash_after is None:
                await db.rollback()
                return None
        await db.commit()
    return position_id


async def _delete_position_row(position_id: int) -> None:
    async with connect() as db:
        await db.execute(
            "DELETE FROM paper_positions WHERE position_id = ?", (position_id,)
        )
        await db.commit()


async def _update_position_terms(
    position_id: int, entry_price: float, notional: float, shares: float
) -> None:
    """Overwrite a provisional row with the terms the executor actually used."""
    async with connect() as db:
        await db.execute(
            "UPDATE paper_positions SET entry_price = ?, notional_usd = ?, "
            "shares = ? WHERE position_id = ?",
            (entry_price, notional, shares, position_id),
        )
        await db.commit()


async def _close_due_positions(
    snapshot: PaperSnapshot, client: httpx.AsyncClient
) -> None:
    async with connect() as db:
        async with db.execute(
            "SELECT * FROM paper_positions WHERE state = 'open' ORDER BY opened_at"
        ) as cur:
            positions = [dict(r) for r in await cur.fetchall()]

    for pos in positions:
        if pos["window_slug"] != snapshot.window_slug:
            await _close_rolled_position(pos, snapshot, client)
            continue
        # Honest paper exit (issue #22): a SELL receives the side's best BID.
        # No bid means no executable exit — hold and retry next tick.
        exit_price = _current_price_for_side(snapshot, pos["side"])
        if exit_price is None:
            log.info(
                "paper_exit.held_no_bid",
                position_id=pos["position_id"],
                window_slug=pos["window_slug"],
                side=pos["side"],
            )
            continue
        reason = _exit_reason(snapshot, pos, exit_price)
        if reason is None:
            continue
        await _close_position(pos, snapshot, exit_price, reason)


async def _close_rolled_position(
    pos: dict[str, Any], snapshot: PaperSnapshot, client: httpx.AsyncClient
) -> bool:
    """Close a position whose 5-minute window has rolled.

    Live mode keeps the established path: the executor cancels any resting
    entry and flattens at the REAL book; the price passed here is advisory.

    Paper mode: the old window has resolved (or is resolving), so the only
    honest exit value is the SETTLEMENT payout — 1.0 when the held side won
    (Chainlink close >= open resolves Up), else 0.0 — read from the same
    crypto-price endpoint that defines resolution. The pre-fix behavior
    (pricing the OLD position off the NEW window's quote) was fiction.
    While settlement is not yet readable the row is held and retried.
    """
    if _live_executor is not None and _knobs.cached('exit_style') != "settle":
        advisory = _current_price_for_side(snapshot, pos["side"])
        if advisory is None:
            advisory = float(pos["entry_price"])
        return await _close_position(pos, snapshot, advisory, "WINDOW_ROLL")
    won = await _settle_position_outcome(pos, client)
    if won is None:
        log.info(
            "paper_exit.window_roll_awaiting_settlement",
            position_id=pos["position_id"],
            window_slug=pos["window_slug"],
        )
        return False
    settled_held: float | None = None
    settled_pnl: float | None = None
    if _live_executor is not None:
        # Settle-style live: no exit order — register the resolution with the
        # executor (PnL into the daily halt, slot freed; winning tokens await
        # operator redemption per the runbook). A failed registration keeps
        # the row open and retries next tick.
        result = await _live_executor.record_settlement(won, pos["window_slug"])
        if not result.ok and result.status != "SKIPPED":
            return False
        # Real held size the venue actually settled (0 when the entry never
        # filled) — the ledger books on THIS, not the recorded shares (#103) —
        # and the executor's fee-true realized PnL (#133), so the ledger row
        # matches the journal and the daily halt to the cent.
        settled_held = result.size or 0.0
        settled_pnl = result.notional_usd
    return await _close_position(
        pos, snapshot, 1.0 if won else 0.0, "WINDOW_ROLL",
        settled=True, settled_held=settled_held, settled_pnl=settled_pnl,
    )


async def _settle_position_outcome(
    pos: dict[str, Any], client: httpx.AsyncClient
) -> bool | None:
    """True/False when the held side won/lost; None while not yet settleable."""
    start_ts = _window_start_from_slug(pos["window_slug"])
    window_seconds = _window_seconds_from_slug(pos["window_slug"])
    if start_ts is None or window_seconds is None:
        log.warning(
            "paper_exit.unparseable_window_slug", window_slug=pos["window_slug"]
        )
        return None
    connector = _make_settlement_connector(client, pos["window_slug"])
    try:
        up_won = await connector.settle_window(
            start_ts, window_seconds=window_seconds
        )
    except Exception as e:  # noqa: BLE001
        log.warning(
            "paper_exit.settlement_read_failed",
            window_slug=pos["window_slug"],
            error=str(e),
        )
        return None
    if up_won is None:
        return None
    return up_won if pos["side"] == "Up" else (not up_won)


def _window_start_from_slug(slug: str) -> int | None:
    """Unix start timestamp from an Up/Down market slug, or None."""
    try:
        return int(str(slug).rsplit("-", 1)[-1])
    except (TypeError, ValueError):
        return None


def _window_seconds_from_slug(slug: str) -> int | None:
    """Window duration from a supported Up/Down market slug, or None."""
    parts = str(slug).rsplit("-", 2)
    if len(parts) != 3:
        return None
    return WINDOW_SECONDS.get(parts[1])


async def _settle_due_shadows(
    client: httpx.AsyncClient, current_slug: str | None
) -> None:
    """Settle every resolvable OPEN shadow window via the Chainlink connector.

    Resolves the ABSOLUTE window winner (Up/Down) — reusing the same settlement
    read as live positions — so candidates that opened on windows the live bot
    never traded are still settled. The in-progress window is skipped; the
    connector returns ``None`` for windows not yet settleable, which we skip.
    """
    async with connect() as db:
        async with db.execute(
            "SELECT DISTINCT window_slug FROM model_shadow_positions "
            "WHERE state = 'open'"
        ) as cur:
            slugs = [str(row["window_slug"]) for row in await cur.fetchall()]
    for slug in slugs:
        if slug == current_slug:
            continue
        start_ts = _window_start_from_slug(slug)
        window_seconds = _window_seconds_from_slug(slug)
        if start_ts is None or window_seconds is None:
            continue
        if start_ts + window_seconds > _now():
            # Still running (e.g. the shadow-only 15-minute window while the
            # bot trades 5-minute ones): nothing to settle, skip the request.
            continue
        connector = _make_settlement_connector(client, slug)
        try:
            up_won = await connector.settle_window(
                start_ts, window_seconds=window_seconds
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("shadow.settle_read_failed", window_slug=slug, error=str(exc))
            continue
        if up_won is None:
            continue
        await shadow_ledger.settle_open_shadow(
            window_slug=slug,
            outcome_side="Up" if up_won else "Down",
            settlement_price=1.0,
            resolved_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )


async def _record_and_settle_shadow(
    snapshot: PaperSnapshot, client: httpx.AsyncClient
) -> None:
    """Run the shadow forward-tester, fully isolated so it can never break the
    live trading loop. Records each candidate's would-be trade for this window
    and settles any now-resolvable shadow windows."""
    if _config.SHADOW_ENABLED != "on":
        return
    timeframe = _timeframe_from_slug(snapshot.window_slug)
    try:
        await shadow_runner.record_shadow(
            snapshot,
            _shadow_params(),
            live_params=_strategy_params(),
            models=shadow_runner.models_for(timeframe, main=True),
        )
    except Exception as exc:  # noqa: BLE001 — never let the harness break the loop
        log.warning("shadow.harness_error", error=str(exc))
    # Each extra harness is isolated on its own: one failing must not stop
    # the others or the settlement below.
    if _live_executor is None:
        try:
            # The limit-order candidates: K1 (maker only) and H1 (hybrid).
            await shadow_maker.step_all(snapshot)
        except Exception as exc:  # noqa: BLE001
            log.warning("shadow.maker_error", error=str(exc))
        if timeframe == "5m" and _config.SHADOW_15M == "on":
            try:
                await asyncio.wait_for(
                    _record_15m_shadow(client, snapshot), M15_SHADOW_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                log.warning("shadow.m15_timeout", seconds=M15_SHADOW_TIMEOUT_SECONDS)
            except Exception as exc:  # noqa: BLE001
                log.warning("shadow.m15_error", error=f"{type(exc).__name__}: {exc}")
        elif _clob_feed is not None:
            _clob_feed.want("m15", ())
    try:
        await _settle_due_shadows(client, snapshot.window_slug)
    except Exception as exc:  # noqa: BLE001 — never let the harness break the loop
        log.warning("shadow.harness_error", error=str(exc))


def _timeframe_from_slug(slug: str) -> str | None:
    seconds = _window_seconds_from_slug(slug)
    for name, length in WINDOW_SECONDS.items():
        if length == seconds:
            return name
    return None


# Gamma discovery result for the shadow-only 15-minute window, kept for the
# window's life so the extra market costs one lookup per 15 minutes, not one
# per tick.
_m15_market_cache: dict[int, dict[str, Any] | None] = {}
# A window whose market isn't listed yet is retried after this long, not on
# every tick.
_M15_MISS_RETRY_SECONDS = 30
_m15_miss_at: dict[int, int] = {}
# The whole 15-minute shadow step gets this long per tick, so a slow network
# can't stretch the trading tick.
M15_SHADOW_TIMEOUT_SECONDS = 5.0


async def _m15_market(client: httpx.AsyncClient, now: int) -> dict[str, Any] | None:
    """The CURRENT 15-minute window's market, or None (cached both ways)."""
    start = now - (now % WINDOW_SECONDS["15m"])
    if start in _m15_market_cache:
        return _m15_market_cache[start]
    missed = _m15_miss_at.get(start)
    if missed is not None and now - missed < _M15_MISS_RETRY_SECONDS:
        return None
    try:
        market = await _fetch_current_market(client, now, asset="btc", timeframe="15m")
    except RuntimeError:
        market = None
    if market is None or int(market["window_start_ts"]) != start:
        # Discovery fell back to the next/previous window: not the one that
        # is running now, so don't shadow-trade it.
        _m15_miss_at.clear()
        _m15_miss_at[start] = now
        return None
    _m15_market_cache.clear()
    _m15_market_cache[start] = market
    return market


async def build_15m_shadow_snapshot(
    client: httpx.AsyncClient, base: PaperSnapshot
) -> PaperSnapshot | None:
    """A shadow-only snapshot of the current BTC 15-minute window.

    Spot, volatility and drift come from ``base`` (the same settlement feed,
    the same instant); the 15-minute market's own books and reference open
    are read here. Never journaled to ``paper_ticks`` (learning and the
    Strategy Lab stay on the traded market) and never traded: only the
    15-minute shadow candidates see it.
    """
    if base.feed_degraded or base.spot_price <= 0:
        return None
    now = _now()
    market = await _m15_market(client, now)
    if market is None:
        return None
    start_ts = int(market["window_start_ts"])
    slug = str(market["slug"])
    remaining = max(0, start_ts + WINDOW_SECONDS["15m"] - now)
    if remaining <= 0:
        return None
    up_token_id, down_token_id = _outcome_token_ids(market)
    if _clob_feed is not None:
        _clob_feed.want("m15", (up_token_id, down_token_id))
    up_book = await _book_top(client, up_token_id)
    down_book = await _book_top(client, down_token_id)
    reference = await _get_window_reference(client, slug, start_ts)
    if reference is None:
        return None
    fair_up = fair_up_probability(
        base.spot_price,
        reference,
        base.sigma_per_second,
        remaining,
        print_granularity=PRINT_GRANULARITY_USD,
    )
    return PaperSnapshot(
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        window_slug=slug,
        market_question=str(market.get("question") or slug),
        remaining_seconds=remaining,
        spot_price=base.spot_price,
        reference_price=reference,
        sigma_per_second=base.sigma_per_second,
        drift_per_second=base.drift_per_second,
        market_up_price=up_book.best_ask,
        market_down_price=down_book.best_ask,
        fair_up_prob=fair_up,
        fair_up_prob_raw=fair_up,
        edge=0.0,
        signal_side=None,
        confidence=0.0,
        notional_usd=0.0,
        reason="shadow-only 15-minute snapshot",
        feed_source=base.feed_source,
        up_token_id=up_token_id,
        down_token_id=down_token_id,
        up_best_bid=up_book.best_bid,
        up_best_ask=up_book.best_ask,
        up_bid_size=up_book.bid_size,
        up_ask_size=up_book.ask_size,
        down_best_bid=down_book.best_bid,
        down_best_ask=down_book.best_ask,
        down_bid_size=down_book.bid_size,
        down_ask_size=down_book.ask_size,
        quote_source=_quote_source_label(),
    )


async def _record_15m_shadow(client: httpx.AsyncClient, base: PaperSnapshot) -> None:
    snapshot = await build_15m_shadow_snapshot(client, base)
    if snapshot is None:
        return
    await shadow_runner.record_shadow(
        snapshot,
        _shadow_params(),
        models=shadow_runner.models_for("15m", main=False),
    )


async def _close_position(
    pos: dict[str, Any],
    snapshot: PaperSnapshot,
    exit_price: float,
    reason: str,
    settled: bool = False,
    settled_held: float | None = None,
    settled_pnl: float | None = None,
) -> bool:
    """Close one position; returns True when the ledger row was closed.

    Live mode only closes the row when the executor CONFIRMED the flatten
    (or confirmed the entry never filled). A blocked/failed/unfilled live
    exit keeps the row open so it is retried on the next tick — the ledger
    must never claim flat while real tokens remain on the exchange. Realized
    PnL for the daily loss halt is recorded inside the executor on confirmed
    fills, never here from paper prices.

    ``settled=True`` means the market resolved and the executor (if any)
    already registered the outcome via ``record_settlement`` — no exit order
    is placed and the row closes at the settlement payout.
    """
    executor = _live_executor
    entry_price = float(pos["entry_price"])
    prior_pnl = float(pos["realized_pnl_usd"] or 0.0)
    exit_fee = 0.0  # paper only (set below); live books fees in the executor
    paper_fees: float | None = None
    if executor is not None and not settled:
        # Window roll / band re-entry must first cancel any unfilled resting
        # entry order before flattening whatever did fill.
        if reason in ("WINDOW_ROLL", "BAND_REENTRY"):
            await executor.cancel_open(reason=reason)
        exit_result = await executor.submit_exit(
            side_price=exit_price,
            size=float(pos["shares"]),
            window_slug=pos["window_slug"],
        )
        if not exit_result.ok and exit_result.status != "SKIPPED":
            # BLOCKED / ERROR / UNFILLED: real tokens may still be held.
            # Record any partial fill into the row, keep it OPEN, and retry.
            tranche_size = exit_result.size or 0.0
            if tranche_size > 0:
                tranche_price = (
                    exit_result.price if exit_result.price is not None else exit_price
                )
                prior_pnl += tranche_size * (tranche_price - entry_price)
                async with connect() as db:
                    await db.execute(
                        "UPDATE paper_positions SET realized_pnl_usd = ? "
                        "WHERE position_id = ?",
                        (prior_pnl, pos["position_id"]),
                    )
                    await db.commit()
            log.warning(
                "live_exit.failed_position_kept_open",
                position_id=pos["position_id"],
                window_slug=pos["window_slug"],
                status=exit_result.status,
                reason=exit_result.reason,
            )
            return False
        if exit_result.status == "SKIPPED":
            # Confirmed: the entry never filled, so nothing real existed.
            pnl = prior_pnl
        else:
            sold = exit_result.size or 0.0
            if exit_result.price is not None:
                exit_price = exit_result.price
            pnl = prior_pnl + sold * (exit_price - entry_price)
    elif executor is not None:
        # Live settled (#103). record_settlement already booked the REAL held-size
        # PnL to the LIVE counter, so the ledger row must use that same real held
        # — NOT the recorded shares, which can include an entry that never filled
        # (a phantom that would otherwise book a fictional win). And we must NOT
        # re-book here: a second record_realized_pnl(is_live=False) would
        # double-count this live PnL into the PAPER leg (the bug behind
        # paper_pnl mirroring live_pnl).
        held = settled_held if settled_held is not None else float(pos["shares"])
        # Prefer the executor's realized number — it is net of the entry taker
        # fee (#133); the price×size fallback covers older callers only.
        realized = (
            settled_pnl
            if settled_pnl is not None
            else held * (exit_price - entry_price)
        )
        pnl = prior_pnl + realized
    else:
        # Paper is fee-true like live (#133): the entry fee was paid when the
        # trade opened (``fees_usd``; trades opened before fees were charged
        # got it from the one-time catch-up), and a sale into the bid pays a
        # taker fee on the way out too. A settlement pays no fee.
        shares_held = float(pos["shares"])
        entry_fee = float(pos.get("fees_usd") or 0.0)
        exit_fee = 0.0 if settled else paper_wallet.taker_fee(exit_price, shares_held)
        paper_fees = round(entry_fee + exit_fee, 4)
        pnl = shares_held * (exit_price - entry_price) - entry_fee - exit_fee
    if executor is None:
        gate = _risk_gate
    else:
        gate = None
    async with connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        if executor is None:
            async with db.execute(
                "SELECT state FROM paper_positions WHERE position_id = ?",
                (pos["position_id"],),
            ) as cur:
                current = await cur.fetchone()
            if current is None or current["state"] != "open":
                await db.rollback()
                return False
            if await paper_wallet.has_entry_transaction(db, int(pos["position_id"])):
                cash_after = await paper_wallet.apply_cash_flow(
                    db,
                    position_id=int(pos["position_id"]),
                    window_slug=str(pos["window_slug"]),
                    transaction_type="SETTLEMENT" if settled else "SELL",
                    amount_usd=float(pos["shares"]) * exit_price,
                    fee_usd=exit_fee,
                    details={
                        "exit_price": exit_price,
                        "reason": reason,
                        "realized_pnl_usd": pnl,
                        "fee_usd": exit_fee,
                    },
                )
                if cash_after is None:
                    raise RuntimeError(
                        f"paper wallet could not credit closed position "
                        f"{pos['position_id']}"
                    )
            else:
                log.warning(
                    "paper_wallet.close_without_entry",
                    position_id=pos["position_id"],
                    window_slug=pos["window_slug"],
                )
        update = await db.execute(
            """
            UPDATE paper_positions
            SET state = 'closed', closed_at = ?, exit_price = ?,
                closed_spot = ?, exit_reason = ?, realized_pnl_usd = ?,
                fees_usd = COALESCE(?, fees_usd)
            WHERE position_id = ? AND (? = 1 OR state = 'open')
            """,
            (
                snapshot.created_at,
                exit_price,
                snapshot.spot_price,
                reason,
                pnl,
                paper_fees if executor is None else None,
                pos["position_id"],
                1 if executor is not None else 0,
            ),
        )
        if update.rowcount != 1:
            await db.rollback()
            return False
        await db.commit()
    # Paper closes feed the SAME daily-loss-halt counter live closes do
    # (issue #64). Without this, paper losses don't advance the halt and
    # paper diverges from what live would have done next.
    if gate is not None:
        await gate.record_realized_pnl(round(pnl - prior_pnl, 4), is_live=False)
    await notify(
        "live_exit" if executor is not None else "paper_exit",
        f"{'LIVE' if executor is not None else 'Paper'} EXIT {pos['side']} ${pnl:+.2f} ({reason})",
        {"window_slug": pos["window_slug"], "position_id": pos["position_id"]},
    )
    log.info(
        "paper_position.closed",
        mode="live" if executor is not None else "paper",
        position_id=pos["position_id"],
        window_slug=pos["window_slug"],
        side=pos["side"],
        pnl=round(pnl, 4),
        exit_reason=reason,
    )
    return True


def _current_price_for_side(snapshot: PaperSnapshot, side: str) -> float | None:
    """EXECUTABLE exit price: the held side's best BID (what a SELL receives).

    Selling at the bid (after buying at the ask) is what makes the paper
    fill model pay the spread like a real taker. None when the book shows
    no bid this tick.
    """
    return snapshot.up_best_bid if side == "Up" else snapshot.down_best_bid


def _exit_reason(snapshot: PaperSnapshot, pos: dict[str, Any], exit_price: float) -> str | None:
    if _knobs.cached('exit_style') == "settle":
        # Hold to resolution: the only exits are WINDOW_ROLL settlement
        # (handled in _close_rolled_position) and operator stop. Intra-window
        # marks against the bid are noise, not realized outcomes.
        return None
    if pos["window_slug"] != snapshot.window_slug:
        return "WINDOW_ROLL"
    entry_price = float(pos["entry_price"])
    notional = float(pos["notional_usd"])
    shares = float(pos["shares"])
    pnl = shares * (exit_price - entry_price)
    if snapshot.remaining_seconds <= _knobs.cached('paper_time_exit_seconds'):
        return "TIME"
    if pnl >= notional * _knobs.cached('paper_target_return'):
        return "TARGET"
    if pnl <= notional * _knobs.cached('paper_stop_return'):
        return "STOP"
    # Pricing-model-based exit only when the pricing model is trustworthy this tick:
    # a degraded settlement feed or an unquotable book pins edge near zero,
    # which must not masquerade as "the edge genuinely collapsed".
    if (
        not snapshot.feed_degraded
        and snapshot.has_executable_quote
        and abs(snapshot.edge) < float(_knobs.cached("paper_entry_edge_min")) / 2
    ):
        return "BAND_REENTRY"
    return None


async def _set_detail(detail: str) -> None:
    now = datetime.now(UTC).isoformat(timespec="seconds")
    await set_config("polymarket_bot.updated_at", now)
    await set_config("polymarket_bot.detail", detail)


def _detail_from_snapshot(snapshot: PaperSnapshot) -> str:
    side = snapshot.signal_side or "SKIP"
    up_price = (
        "—"
        if snapshot.market_up_price is None
        else f"{snapshot.market_up_price:.3f}"
    )
    if _live_executor is not None:
        header = (
            "BTC LIVE loop running — orders are REAL. "
            f"Kill switch: touch {_config.KILL_SWITCH_PATH}.\n\n"
        )
    else:
        header = "BTC paper loop running. No real orders are placed.\n\n"
    return header + (
        f"Window: {snapshot.window_slug} ({snapshot.remaining_seconds}s left)\n"
        f"Spot: ${snapshot.spot_price:,.2f} vs ref ${snapshot.reference_price:,.2f}\n"
        f"Polymarket Up: {up_price}; fair Up: {snapshot.fair_up_prob:.3f}"
        + (f" (learned {snapshot.decision_up_prob:.3f})" if snapshot.decision_up_prob is not None else "")
        + f"; edge: {snapshot.edge:+.3f}\n"
        f"Signal: {side}; confidence {snapshot.confidence:.2f}; notional ${snapshot.notional_usd:.0f}\n"
        f"Gate: {_gate_preview_line(snapshot)}\n"
        f"{_feed_label(snapshot.feed_source)}"
    )


# Human labels for the per-component feed_source tokens (issue #151). The old
# hardcoded "Binance public fallback" line misstated the settlement story: spot
# and reference resolve on Chainlink — Polymarket's own settlement feed (#21) —
# and only the volatility SHAPE ever falls back to Binance.
_FEED_SOURCE_LABELS = {
    "chainlink_ws": "Chainlink WS",
    "chainlink_rest_poll": "Chainlink REST-poll",
    "chainlink_rest": "Chainlink REST",
    "binance_shape_fallback": "Binance (vol shape)",
    "binance_public": "Binance public",
    "binance": "Binance",
    "clob": "CLOB",
    "clob_ws": "CLOB WebSocket",
    "unavailable": "unavailable",
}


def _feed_label(feed_source: str) -> str:
    """Human-readable feed line derived from the actual per-component sources.

    ``feed_source`` is ``spot=…;ref=…;vol=…;quotes=…`` (see
    :func:`_parse_feed_source`). Rendering the real sources — rather than a
    fixed string — lets the status panel tell the truth about the
    settlement-critical spot/reference feeds (Chainlink) versus the
    volatility-shape input that may fall back to Binance (issue #151).

    A trailing qualifier states settlement alignment plainly: Polymarket
    resolves each window on its Chainlink BTC/USD print, so what matters is
    that spot and reference are Chainlink; a Binance vol-shape fallback is
    cosmetic to settlement, whereas spot leaving Chainlink is a real warning.
    """
    parts = _parse_feed_source(feed_source)
    if not parts:
        return "Feed: source unavailable"

    def lbl(token: str | None) -> str:
        if not token:
            return "—"
        return _FEED_SOURCE_LABELS.get(token, token)

    segments = [
        f"spot {lbl(parts.get('spot'))}",
        f"ref {lbl(parts.get('ref'))}",
        f"vol {lbl(parts.get('vol'))}",
    ]
    if parts.get("quotes"):
        segments.append(f"quotes {lbl(parts.get('quotes'))}")
    line = "Feed: " + " · ".join(segments)

    spot_src = parts.get("spot", "") or ""
    ref_src = parts.get("ref", "") or ""
    if spot_src.startswith("chainlink") and ref_src.startswith("chainlink"):
        line += " (settlement-aligned)"
    elif not spot_src.startswith("chainlink"):
        line += " (⚠ spot off Chainlink — settlement risk)"
    return line


def _gate_preview_line(snapshot: PaperSnapshot) -> str:
    """Live-equivalent verdict for the next entry, surfaced on every tick.

    Same RiskGate decides paper and live, so this line is the operator's
    single source of truth: paper-side BLOCKED rows in live_orders carry
    the same reason, and live-mode behaviour is identical.
    """
    gate = _risk_gate
    if gate is None or not snapshot.signal_side or snapshot.notional_usd <= 0:
        return "—"
    entry_price = (
        snapshot.market_up_price
        if snapshot.signal_side == "Up"
        else snapshot.market_down_price
    )
    side_price = entry_price if entry_price and entry_price > 0 else None
    reason = gate.block_reason(
        EntryRequest(
            notional_usd=snapshot.notional_usd,
            position_open=False,  # ledger check is separate; preview only
            entry_order_resting=False,
            side_price=side_price,
            best_ask=side_price,
        )
    )
    if reason is None:
        return "OK"
    return f"BLOCK — {reason}"


async def _sleep_interruptible(stop_event: threading.Event, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if stop_event.is_set():
            return
        await asyncio.sleep(min(0.25, deadline - time.monotonic()))
