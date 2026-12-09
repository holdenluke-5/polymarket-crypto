# Polymarket US Bitcoin bot (beta)

A separate program from the Polymarket paper trader. It trades the Bitcoin
5-minute (or 15-minute) Up/Down markets on **Polymarket US**, the
CFTC-regulated exchange that's legal to use from the United States, through
its official API.

**It starts in DRY RUN.** It reads real Polymarket US prices and the real
Bitcoin price, decides exactly as it would with money, and records the trades
it *would* make, with Polymarket US's real fee. No orders, no account needed.
Run it like this for at least a week or two before thinking about real money.

## Install (Windows, no Git needed)

1. Double-click `install_us_bot.bat`. It downloads the bot, gives it its own
   Python environment in `%LOCALAPPDATA%\PolymarketUSBot`, runs a read-only
   connection check, and starts the bot in dry run.
2. Desktop shortcuts: **Polymarket US Bot** (start) and **Polymarket US Bot - Stop**.
3. Status page: http://127.0.0.1:7870 (this PC only).

Run the installer again any time to update; your settings, keys and history are kept.

## How it decides

Every 2 seconds, for the current window:

1. Reads the window's **price to beat** from Polymarket US (a one-minute
   average of CF Benchmarks' BRTI Bitcoin index) and the Up price (Yes ask)
   and Down price (1 − Yes bid).
2. Reads Bitcoin's price from Coinbase, Kraken, Bitstamp and Gemini (the
   exchanges BRTI is built from) and uses the median. If fewer than two answer,
   or they disagree by more than $30, it doesn't trade.
3. Works out the chance of Up: a random-walk model with volatility from the
   last hour of one-minute candles, allowing for the settlement being a
   one-minute average and for the gap between its price and BRTI.
4. Edge = chance − price − fee (Polymarket US: 0.0695 × contracts × p × (1 − p),
   rounded to the cent). It buys the better side only when the edge is
   **at least 4¢**, the price is 50¢–95¢, and at least 60 seconds are left.
   **One trade per window**, held until the window settles.

These are the rules of the paper trader's best per-trade strategy so far
("Learning, 4¢ edge, 1 trade a window"), minus the learned correction, which
needs this exchange's own history first.

## Real money (only when you decide)

Real orders need **all** of these, and none of them can be done by the bot,
the status page, or an AI assistant:

1. A funded Polymarket US account and API keys from https://polymarket.us/developer.
2. The keys in `%LOCALAPPDATA%\PolymarketUSBot\secrets.env` (shortcut: **Add API keys**).
3. `PMUS_MODE=live` in `config.env` (shortcut: **Edit settings**).
4. The **Arm real money** shortcut, where you type `ARM` after reading the limits.
5. A restart of the bot. It cancels any leftover orders, checks your balance
   and the PC's clock, and only then places real orders.

Every real order is an immediate-or-cancel limit order at the quoted price, so
it can never pay more than the price the bot decided on. After each fill the
bot reads the order and your position back from the exchange; if anything
doesn't add up (a worse price, the wrong side, an order it can't confirm) it
stops trading until you check and run **Resume trading**.

**Hard limits (all modes):** 5 contracts and $5 a trade by default (ceiling 50
contracts / $50); stops for the UTC day after losing $15 (ceiling $200), 6
losses in a row, or 60 trades; counts money still at stake in an unsettled
trade as lost before it opens another; keeps $20 of buying power in reserve.

**Turning it off:** the Stop / Disarm buttons on the status page, the
**Polymarket US Bot - Stop** shortcut, **Disarm real money**, or just closing
its window.

Real trading can lose money. Practice results don't guarantee profit, and
nothing here is financial advice.

## Files

| Path | What |
|---|---|
| `pmus/gateway.py` | Public Polymarket US market data (no account) |
| `pmus/spot.py` | Bitcoin price from four exchanges, volatility |
| `pmus/model.py` | Chance of Up |
| `pmus/strategy.py` | Entry rule |
| `pmus/risk.py` | Hard limits and halts |
| `pmus/auth.py`, `pmus/exchange.py` | Signed account API (live mode only) |
| `pmus/executor.py` | Dry-run and live order handling |
| `pmus/ledger.py` | SQLite record (`data\pmus.db`) |
| `pmus/runner.py` | The loop |
| `pmus/status_server.py` | Status page |
| `pmus/cli.py` | `python -m pmus run / check / arm / disarm / resume / stop / report` |
| `tools/windows/` | Installer and shortcuts |

Tests: `python -m pytest tests` (standard library + `cryptography`).

## Known gaps in this beta

- Live orders: Up = v2 BID at the Yes ask. Down = v1 "buy No"
  (ORDER_INTENT_BUY_SHORT) at the No price: on 2026-12-08 three v2 ASK orders
  meant to buy No were accepted but never filled. The docs don't say whether a
  buy-No price is the No or the Yes price; sending the No price can't overpay
  either way because the bot only buys at 50¢ or more, and every fill is
  checked against the account's position and cost before it's trusted.
- Dry-run fills assume the whole order fills at the quoted price; real
  immediate-or-cancel orders can fill partly or not at all.
- The market data API publishes the fee as 0.0695 (schedule of 2026-10-19),
  while the market listing shows `feeCoefficient` 0.11 for these markets. The
  bot uses 0.0695 for decisions and the exchange's reported fee for real fills.
- Bitcoin's price comes from public exchange prices, a stand-in for BRTI.
