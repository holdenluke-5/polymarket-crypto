# Code Map — where to make what change

> Read this first. This repo is **two coupled code trees**, not one. Most doc confusion
> comes from treating one as "the codebase" and the other as legacy. Both are LIVE.

## The two trees

| Concern | Edit here |
|---|---|
| Trading loop, shared pricing math, paper fills | **`polymarket_bot/`** — `paper.py:run_paper_loop` is *the* loop; its executable-edge prototype is paper-only (BTC 5m/15m); live remains strategy-disabled |
| Persistent paper cash and simulated buy/sell accounting | `db.py` + `polymarket_bot/paper_wallet.py`; the dashboard reads and renders virtual equity in `polymarket_exec/ops/dashboard/panels/` |
| Execution gates, live CLOB executor, connectors, dashboard, recorder, backtest harness | **`polymarket_exec/`** — `execution/gate.py:RiskGate`, `execution/live.py:LiveExecutor` |
| Config, DB schema, logging (foundation; imported by both, imports neither) | top-level **`config.py` / `db.py` / `logging_setup.py`** |

They are **bidirectionally coupled**: the FastAPI dashboard imports `polymarket_bot.*`; `polymarket_bot` imports back into `polymarket_exec.{execution,connectors}`.

## "I want to change X → edit Y"

| Change | File |
|---|---|
| Plug in a **new strategy** (the loop's entry decision) | `polymarket_bot/paper.py:_build_snapshot` — the `NO_STRATEGY_REASON` block |
| Change virtual paper-wallet accounting | `polymarket_bot/paper_wallet.py` and the paper entry/close paths in `polymarket_bot/paper.py` |
| Practice balance switch (new starting balance, % kept) | `polymarket_bot/paper_wallet.py` (`rescale`, `scale_for_txn`), `POST /api/simple/wallet` in `polymarket_exec/ops/dashboard/app.py`, scaling in `simple_view.py` |
| Shared pricing math (fair value, sigma) used by shadow/daily/backtests | `polymarket_bot/strategy.py` (NOT `polymarket_exec/strategy/` — that only feeds backtests) |
| Risk limits / kill-switch / daily-loss halt | `polymarket_exec/execution/gate.py` |
| Live order placement | `polymarket_exec/execution/live.py` |
| Add/modify a market or price feed | `polymarket_exec/connectors/` |
| Dashboard panel / UI (advanced console at `/advanced`) | `polymarket_exec/ops/dashboard/panels/` |
| Simple paper screen at `/` (wording, numbers, layout) | `polymarket_exec/ops/dashboard/simple_view.py` (read-only data + plain-English decisions), `templates/simple.html`, `static/simple.{js,css}` |
| Market regime overview (vol / volume / book feasibility, advisory; feeds a future router) | `polymarket_bot/regime/` — see `docs/REGIME_OVERVIEW.md`; the card is `panels/regime.py` |
| An env knob / default | `config.py` + document in `.env.example` |
| A new DB column | `db.py` migration dict (NOT the `SCHEMA` literal) |
| Start/Stop behavior | `polymarket_bot/controller.py` |

## Runtime flow

```
main.py ─ singleton lock + init_db ─▶ uvicorn ─▶ polymarket_exec/ops/dashboard/app.py (FastAPI :7860)
   operator ▶ Start ─▶ polymarket_bot/controller.py:request_start ─(daemon thread)─▶ polymarket_bot/paper.py:run_paper_loop
       DISCOVER BTC 5m/15m (paper) or BTC 5m (live) → FEED → SIGNAL (paper edge thresholds only)
       → RISK (polymarket_exec/execution/gate.py:RiskGate) → EXECUTE (paper sim | live.py) → STORE (db.py)
   DASHBOARD reads DB read-only via polymarket_exec/ops/dashboard/execution_view.py → panels/
   always-on (dashboard lifespan, no Start/Stop): polymarket_bot/daily/scanner.py (paper) and
   polymarket_bot/regime/monitor.py (advisory regime snapshots → regime_snapshots)
```

`main.py` takes a singleton `fcntl` lock on `data/bot.lock`, runs `init_db`, then serves the FastAPI app via uvicorn. The Gradio `dashboard.py` branch is a fallback that **never executes** — `HAS_NEW_DASHBOARD` is always true.

## Dual-fork warnings (same logic in both trees — change the LIVE one)

- `sigma_per_second` / `fair_up_probability` / `signal_from_edge` exist in BOTH `polymarket_bot/strategy.py` (live) and `polymarket_exec/strategy/*` (backtest/tests). Editing the `polymarket_exec` copy does **not** change live behavior.
- `RiskGate` (`polymarket_exec/execution/gate.py`, LIVE) vs `RiskService` (`polymarket_exec/execution/risk.py`, DEAD on the live path).

## WIRED in the table ≠ live on the trading path

The generated inventory below counts **direct non-test importers**. A non-zero count means "something imports this," not "this runs when the bot trades." Several modules import-resolve but are dead on the live path. Edit them only if you mean to touch backtests/tests — never expecting a runtime trading effect:

| Module | Table says | Reality |
|---|---|---|
| `dashboard.py` | WIRED (imported by `main.py`) | Never-taken Gradio fallback. The live UI is the FastAPI app. |
| `polymarket_exec/connectors/registry.py` | WIRED | Built, but the live loop **bypasses** the registry/ABC architecture; the live feed is `connectors/chainlink_settlement.py` only. Its importer is the dead controller. |
| `polymarket_exec/connectors/{base,binance,chainlink,polymarket}.py` | DEAD? | The ABC connectors behind the unused registry. Not on the live path. |
| `polymarket_exec/execution/risk.py` (`RiskService`) | WIRED | Only importer is the **dead** `polymarket_exec/ops/controller.py`. The LIVE risk check is `execution/gate.py:RiskGate`. |
| `polymarket_exec/execution/paper.py` (`PaperExecutionManager`) | WIRED | Live paper fills are journaled **inline in `polymarket_bot/paper.py`**, not via this class. |
| `polymarket_exec/ops/controller.py` (`BotController`) | DEAD? | The live controller is `polymarket_bot/controller.py`. |

Genuine **DEAD?** (no importers at all): `polymarket_exec/backtest/{conditional,harness}.py`, `connectors/{base,binance,chainlink,polymarket}.py`, `ops/controller.py`, `ops/dashboard/panels/_shared.py`, `storage/replay.py`, `strategy/signal.py`, `polymarket_bot/chronos_signal.py`.

## Live trading is built and gated

Live exists (`execution/live.py:LiveExecutor`). It activates ONLY when the operator clicks LIVE in the dashboard (the consent — no env phrase) AND a private key AND a coherent wallet AND a clean config parse. **Agents never flip the gate. The operator launches.**

Env knobs: `BTC_TRADE_*` are canonical; `BTC_LIVE_*` are deprecated read-aliases.

## Module status (generated)

> The inventory `Status`/`Importers` columns are **mechanical** (direct non-test importer
> count) — read the "WIRED ≠ live" callouts above for semantic truth. `pkg` (package marker)
> and `cli` (entrypoint script) statuses with zero importers are normal, not dead.

<!-- BEGIN GENERATED:summary -->
- **Trees:** `polymarket_bot/` = live loop + signal math; `polymarket_exec/` = execution/connectors/dashboard/backtest; top-level `config.py`/`db.py`/`logging_setup.py` = foundation. Both ACTIVE, bidirectionally coupled.
- **Entry:** `python main.py` → FastAPI `polymarket_exec/ops/dashboard/app.py`; loop starts on operator ▶ Start → `polymarket_bot/controller.py:request_start`.
- **Tests:** 1316.
- **Built-but-dead (do not edit expecting runtime effect):** `polymarket_bot/chronos_signal.py`, `polymarket_exec/backtest/conditional.py`, `polymarket_exec/backtest/harness.py`, `polymarket_exec/connectors/base.py`, `polymarket_exec/connectors/binance.py`, `polymarket_exec/connectors/chainlink.py`, `polymarket_exec/connectors/polymarket.py`, `polymarket_exec/ops/controller.py`, `polymarket_exec/ops/dashboard/panels/_shared.py`, `polymarket_exec/storage/replay.py`, `polymarket_exec/strategy/signal.py`.
<!-- END GENERATED:summary -->

<!-- BEGIN GENERATED:inventory -->
| Module | Status | Importers | Role |
|---|---|---|---|
| `config.py` | WIRED | 30 | Configuration for the local Polymarket crypto trading lab. |
| `dashboard.py` | WIRED | 1 | Local Gradio dashboard for BTC 5-minute paper trading. |
| `db.py` | WIRED | 24 | SQLite storage for the local Polymarket crypto trading lab. |
| `logging_setup.py` | WIRED | 13 | Structured JSON logging with structlog. Module + trade_id context. |
| `main.py` | cli | 0 | Entrypoint for the BTC 5-minute paper trading system. |
| `polymarket_bot/__init__.py` | pkg | 18 | BTC 5-minute paper-trading package. |
| `polymarket_bot/backtest.py` | WIRED | 4 | Backtest and optimize the BTC 5-minute binary strategy on local history. |
| `polymarket_bot/chronos_signal.py` | DEAD? | 0 | Layer 3 — Chronos time-series ensemble (stub). |
| `polymarket_bot/clob_ws.py` | WIRED | 1 | Live order books from the Polymarket CLOB market WebSocket (paper only). |
| `polymarket_bot/controller.py` | WIRED | 2 | Start/stop controller for the BTC 5-minute trader (paper default, live opt-in). |
| `polymarket_bot/daily/__init__.py` | pkg | 1 | Daily (24h-window) altcoin Up/Down shadow strategy (issue #185). |
| `polymarket_bot/daily/ledger.py` | WIRED | 1 | Persistence for the daily altcoin scanner's shadow positions. |
| `polymarket_bot/daily/market.py` | WIRED | 2 | Daily Up/Down market discovery and per-asset price/spot resolution. |
| `polymarket_bot/daily/scanner.py` | WIRED | 1 | The daily altcoin scanner's tick loop (issue #185). |
| `polymarket_bot/daily/signal.py` | WIRED | 1 | Fair-value scoring for the daily altcoin scanner. |
| `polymarket_bot/daily/types.py` | WIRED | 3 | Shared data contracts for the daily altcoin scanner. |
| `polymarket_bot/history.py` | WIRED | 3 | Load the user's exported Polymarket history for BTC sizing context. |
| `polymarket_bot/keep_awake.py` | WIRED | 1 | Keep the PC awake while the paper bot should be running (Windows only). |
| `polymarket_bot/learning.py` | WIRED | 6 | Learned chances: the paper bot corrects its own chances from its results. |
| `polymarket_bot/market_selection.py` | WIRED | 6 | Operator market selection: which crypto asset + window timeframe to trade. |
| `polymarket_bot/pairarb/__init__.py` | pkg | 1 | Two-sided maker quoting on 5-minute Up/Down markets — shadow only (#182). |
| `polymarket_bot/pairarb/feed.py` | WIRED | 1 | Fill feed for the copier — one interface, two transports (#182). |
| `polymarket_bot/pairarb/fills.py` | WIRED | 1 | Back-of-queue maker fill simulation and window settlement (#182). |
| `polymarket_bot/pairarb/ledger.py` | WIRED | 1 | Persistence for the two-sided pair shadow tester (#182). |
| `polymarket_bot/pairarb/market_index.py` | WIRED | 2 | Outcome-token -> market metadata resolver for the 5m Up/Down family (#182). |
| `polymarket_bot/pairarb/mirror.py` | WIRED | 2 | Copy-trade mirror — what following a target wallet would actually cost (#182). |
| `polymarket_bot/pairarb/onchain.py` | WIRED | 2 | On-chain fill detection via Polygon ``OrderFilled`` logs (#182). |
| `polymarket_bot/pairarb/quoter.py` | WIRED | 1 | Two-sided quote placement for the 5m Up/Down pair strategy (#182). |
| `polymarket_bot/pairarb/types.py` | WIRED | 3 | Shared data contracts for the two-sided pair quoter (#182). |
| `polymarket_bot/paper.py` | WIRED | 6 | BTC 5-minute trading engine (paper by default, live opt-in). |
| `polymarket_bot/paper_wallet.py` | WIRED | 3 | Persistent simulated cash ledger for BTC paper trades. |
| `polymarket_bot/regime/__init__.py` | pkg | 2 | Market regime overview: volatility, volume, move, jumps, book, session — advisory only. |
| `polymarket_bot/regime/classify.py` | WIRED | 2 | A-priori regime bands and the advisory strategy-feasibility table. |
| `polymarket_bot/regime/features.py` | WIRED | 3 | Pure regime feature math over :class:`~polymarket_bot.regime.types.Bar` lists. |
| `polymarket_bot/regime/ledger.py` | WIRED | 2 | Persistence for regime snapshots (``regime_snapshots``) and threshold versions. |
| `polymarket_bot/regime/monitor.py` | WIRED | 1 | The regime monitor's scan loop: fetch → features → bands → fits → journal. |
| `polymarket_bot/regime/sources.py` | WIRED | 1 | I/O fetchers for the regime monitor: Binance spot klines, Gamma markets, tick book. |
| `polymarket_bot/regime/types.py` | WIRED | 5 | Shared data contracts for the market regime overview. |
| `polymarket_bot/runtime_knobs.py` | WIRED | 10 | Operator runtime knobs: single dashboard-editable source of truth (#206). |
| `polymarket_bot/shadow/__init__.py` | pkg | 4 | Shadow forward-tester: candidate strategies logged and settled net of fees. |
| `polymarket_bot/shadow/fees.py` | WIRED | 14 | Polymarket taker-fee math for the shadow forward-tester. |
| `polymarket_bot/shadow/followups.py` | WIRED | 1 | Shadow candidates from the 2026-11-23 review (paper only, fixed specs). |
| `polymarket_bot/shadow/learned.py` | WIRED | 2 | Shadow candidates that trade on the bot's learned chances (paper only). |
| `polymarket_bot/shadow/ledger.py` | WIRED | 3 | Persistence for the shadow forward-tester's would-be trades. |
| `polymarket_bot/shadow/maker.py` | WIRED | 1 | Limit-order (maker) shadow candidate: buy at the bid instead of the ask. |
| `polymarket_bot/shadow/runner.py` | WIRED | 2 | Shadow forward-tester runner. |
| `polymarket_bot/shadow/signals.py` | WIRED | 2 | Candidate strategies for the shadow forward-tester. |
| `polymarket_bot/shadow/types.py` | WIRED | 5 | Shared data contracts for the shadow forward-tester. |
| `polymarket_bot/strategy.py` | WIRED | 12 | Shared BTC 5-minute binary strategy math. |
| `polymarket_bot/strategy_lab.py` | WIRED | 2 | Strategy Lab: replay the paper bot's recorded history under other rules. |
| `polymarket_bot/uptime.py` | WIRED | 1 | Uptime record for the paper bot: PC sleep detection and a screen summary. |
| `polymarket_bot/us_venue.py` | WIRED | 1 | Read-only Polymarket US price log for the BTC 5-minute windows (2026-12-08). |
| `polymarket_exec/__init__.py` | pkg | 0 | BTC 5m Binary Pricing Model trading system. |
| `polymarket_exec/backtest/__init__.py` | pkg | 0 | Backtesting harness and metrics. |
| `polymarket_exec/backtest/conditional.py` | DEAD? | 0 | Conditional backtest — evaluates strategy on historical user trades. |
| `polymarket_exec/backtest/harness.py` | DEAD? | 0 | Full-market backtest harness. |
| `polymarket_exec/backtest/metrics.py` | WIRED | 1 | Backtest metrics, friction models, and reporting data classes. |
| `polymarket_exec/connectors/__init__.py` | pkg | 0 | Exchange and data connectors. |
| `polymarket_exec/connectors/base.py` | DEAD? | 0 | Re-export abstract base classes and exceptions for connector authors. |
| `polymarket_exec/connectors/binance.py` | DEAD? | 0 | Binance connector — BTC spot price and recent close history. |
| `polymarket_exec/connectors/chainlink.py` | DEAD? | 0 | Chainlink Data Streams connector stub. |
| `polymarket_exec/connectors/chainlink_settlement.py` | WIRED | 2 | Settlement-aligned Chainlink BTC/USD feed via Polymarket endpoints (issue #21). |
| `polymarket_exec/connectors/polymarket.py` | DEAD? | 0 | Polymarket connector — discovers the current BTC 5-minute binary market window. |
| `polymarket_exec/connectors/registry.py` | WIRED | 1 | Connector registry — manages the lifecycle and discovery of all connectors. |
| `polymarket_exec/core/__init__.py` | pkg | 0 | Core domain types, interfaces, and exceptions. |
| `polymarket_exec/core/exceptions.py` | WIRED | 4 | Custom exception hierarchy for the BTC 5m Binary Pricing Model trading system. |
| `polymarket_exec/core/interfaces.py` | WIRED | 10 | Abstract base classes for all pluggable system components. |
| `polymarket_exec/core/types.py` | WIRED | 10 | All domain types and enums for the BTC 5m Binary Pricing Model trading system. |
| `polymarket_exec/execution/__init__.py` | pkg | 0 | Paper and live execution managers. |
| `polymarket_exec/execution/gate.py` | WIRED | 4 | Venue-independent pre-trade risk gate (issue #64). |
| `polymarket_exec/execution/live.py` | WIRED | 7 | Live execution on the Polymarket CLOB via py-clob-client. |
| `polymarket_exec/execution/paper.py` | WIRED | 1 | Paper execution manager — explicit order lifecycle with SQLite persistence. |
| `polymarket_exec/execution/risk.py` | WIRED | 1 | Venue-independent risk service — pre-trade and post-trade risk controls. |
| `polymarket_exec/ops/__init__.py` | pkg | 0 | Operator controls and telemetry. |
| `polymarket_exec/ops/controller.py` | DEAD? | 0 | Unified bot controller — tick loop using execution manager + risk service. |
| `polymarket_exec/ops/dashboard/__init__.py` | pkg | 2 | FastAPI dashboard for BTC 5m Binary Pricing Model trading system. |
| `polymarket_exec/ops/dashboard/app.py` | WIRED | 2 | FastAPI dashboard for the local Polymarket crypto trading lab. |
| `polymarket_exec/ops/dashboard/checkin.py` | WIRED | 1 | Daily check-in summary for the paper bot (``GET /api/checkin``, 2026-12-08). |
| `polymarket_exec/ops/dashboard/execution_view.py` | WIRED | 1 | Execution view orchestrator (#37). |
| `polymarket_exec/ops/dashboard/panels/__init__.py` | pkg | 2 | Dashboard panels. |
| `polymarket_exec/ops/dashboard/panels/_data.py` | WIRED | 2 | Read-only SQLite loaders for dashboard panels. |
| `polymarket_exec/ops/dashboard/panels/_shared.py` | DEAD? | 0 | Shared rendering primitives for dashboard panels. |
| `polymarket_exec/ops/dashboard/panels/_wallet.py` | WIRED | 1 | Polymarket wallet size for the EMS ribbon: cash + open positions value. |
| `polymarket_exec/ops/dashboard/panels/blotter.py` | WIRED | 1 | Trade blotter: open positions on top, last 12 closed below, mode chip per row. |
| `polymarket_exec/ops/dashboard/panels/controls.py` | WIRED | 1 | Operator runtime controls (#50, #89): live-editable risk knobs. |
| `polymarket_exec/ops/dashboard/panels/daily_altcoin.py` | WIRED | 1 | Daily altcoin Up/Down scanner panel (issue #185). |
| `polymarket_exec/ops/dashboard/panels/decision_engine.py` | WIRED | 1 | Decision engine panel: inputs → computation → final banner + tail. |
| `polymarket_exec/ops/dashboard/panels/market.py` | WIRED | 1 | Live market panel: probability gauge, UP/DOWN book, basis. |
| `polymarket_exec/ops/dashboard/panels/market_selector.py` | WIRED | 1 | Topbar market selector: asset buttons over timeframe buttons. |
| `polymarket_exec/ops/dashboard/panels/performance.py` | WIRED | 1 | Performance / alpha panel: combined equity curve + LIVE/PAPER mini-cards. |
| `polymarket_exec/ops/dashboard/panels/regime.py` | WIRED | 1 | Market regime panel: band chips, a few key numbers, strategy feasibility. |
| `polymarket_exec/ops/dashboard/panels/ribbon.py` | WIRED | 1 | Top status ribbon: wallet, P&L, open-position (live) P&L, loss-halt control, |
| `polymarket_exec/ops/dashboard/panels/settings.py` | WIRED | 1 | Settings panel: every dashboard-editable runtime knob (#206). |
| `polymarket_exec/ops/dashboard/panels/tca.py` | WIRED | 1 | TCA panel: quoted spread, half-spread, edge capture, Brier calibration. |
| `polymarket_exec/ops/dashboard/self_restart.py` | WIRED | 1 | Restart the local paper app by itself after its code changes on disk. |
| `polymarket_exec/ops/dashboard/simple_view.py` | WIRED | 2 | Data for the simple paper-trading screen (``GET /`` and ``GET /api/simple``). |
| `polymarket_exec/ops/incidents.py` | WIRED | 1 | Incident state machine and operator runbooks for the BTC 5m pricing-model system. |
| `polymarket_exec/ops/telemetry.py` | WIRED | 1 | Feed health telemetry and latency tracking for the BTC 5m pricing-model system. |
| `polymarket_exec/storage/__init__.py` | pkg | 0 | Persistence layer — database, recording, and replay. |
| `polymarket_exec/storage/recorder.py` | WIRED | 2 | Market data recorder — persists raw market snapshots to SQLite for deterministic replay. |
| `polymarket_exec/storage/replay.py` | DEAD? | 0 | Deterministic replay — feed recorded market data through a signal generator. |
| `polymarket_exec/strategy/__init__.py` | pkg | 0 | Signal generation module — pricing model, sizing, and signal composition. |
| `polymarket_exec/strategy/pricing_model.py` | WIRED | 2 | Pricing-model probability and volatility estimation. |
| `polymarket_exec/strategy/signal.py` | DEAD? | 0 | Signal composition — bridge raw edge into a fully typed :class:`Signal`. |
| `polymarket_exec/strategy/sizing.py` | WIRED | 1 | Position sizing derived from signal confidence and strategy parameters. |
| `tools/backtest_btc_strategy.py` | cli | 0 | Run the BTC strategy backtest and parameter optimizer. |
| `tools/chainlink_lead_lag.py` | cli | 0 | Chainlink-vs-Binance BTC lead-lag analysis (issue #57). |
| `tools/copytrade_dashboard.py` | cli | 0 | Dashboard for the copy-trade shadow ledgers (#182). |
| `tools/copytrade_live.py` | cli | 0 | LIVE copy-trade executor — mirrors a target wallet with real funds (#182). |
| `tools/copytrade_onchain.py` | cli | 0 | Real-time on-chain fill listener for a target wallet (#182). |
| `tools/copytrade_shadow.py` | cli | 0 | Live copy-trade shadow — mirror a target wallet, priced honestly (#182). |
| `tools/demo_snapshot.py` | cli | 0 | Print a BTC paper trading snapshot. |
| `tools/fetch_polymarket_trades.py` | cli | 0 | Pull this account's Polymarket trade history via the CLOB API → CSV. |
| `tools/forecast_journal.py` | cli | 0 | Slow-market forecasting-skill pilot: journal + scoring (issue #162). |
| `tools/gen_docs.py` | cli | 0 | Generate the machine-derived sections of the agent docs. |
| `tools/live_detect_wallet.py` | cli | 0 | Find your MetaMask Polymarket wallet and write it into .env (#34). |
| `tools/live_preflight.py` | cli | 0 | Live-launch preflight: verify the .env wallet config end to end (issue #32). |
| `tools/offline_replay.py` | cli | 0 | Offline replay of the BTC 5-m pricing-model strategy on HF Polymarket data. |
| `tools/pairarb_report.py` | cli | 0 | Report on the two-sided pair shadow ledger (#182). |
| `tools/pairarb_shadow.py` | cli | 0 | Live shadow runner for two-sided maker quoting on 5m Up/Down markets (#182). |
| `tools/race_status.py` | cli | 0 | One-shot fee-true race standings + deploy-bar tracker (issue #150). |
| `tools/reconcile_live_ledger.py` | cli | 0 | Reconcile the live paper-ledger against the REAL Polymarket account (issue #102). |
| `tools/regime_attribution.py` | cli | 0 | Regime-attribution instrument for the shadow forward-tester (issue #120). |
| `tools/replay_race.py` | cli | 0 | Tick-replay backtest for the shadow roster over the FULL quote history (#144). |
| `tools/run_paper_trials.py` | cli | 0 | Provision a local test environment and run deterministic BTC paper trials. |
| `tools/shadow_performance.py` | cli | 1 | Per-model performance comparison for the shadow forward-tester. |
| `tools/venue_recorder.py` | cli | 1 | Venue recorder — the research program's one blocking build item (C17). |
| `tools/windows_paper_startup.py` | cli | 0 | Install and launch the user-scoped Windows paper-trading dashboard. |
<!-- END GENERATED:inventory -->

See `docs/FILE_MAP.md` for the full generated index.
