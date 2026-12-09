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
   exchanges BRTI is built from), each at the middle of its best bid and ask,
   and uses the median. One exchange more than $30 from the rest is ignored;
   if fewer than two remain, or they disagree by more than $30, it doesn't trade.
   (Polymarket US's price is read last, so it's the freshest number when an
   order goes out.)
3. Works out the chance of Up: a random-walk model with volatility from the
   last hour of one-minute candles, allowing for the settlement being a
   one-minute average and for the gap between its price and BRTI.
4. Edge = chance − price − fee (Polymarket US: rate × contracts × p × (1 − p),
   rounded to the cent; rate 0.0695 for orders from a program, 0.11 for app
   orders). It plans with 0.11 until a real fill shows the 0.0695 rate was
   charged. It buys the better side only when the edge is **at least 4¢**, the
   price is 50¢–95¢, and at least 60 seconds are left. The order may pay up
   to 2¢ above the quote (`PMUS_SLIPPAGE`), but only as far as the edge still
   clears 4¢ at that price. **One trade per window**, held until it settles.

These are the rules of the paper trader's best per-trade strategy so far
("Learning, 4¢ edge, 1 trade a window"). Its learned correction (the bot's
chance blended with the market's price, `pmus/learning.py`) is fitted on this
bot's own Polymarket US windows, refitted hourly, and used only once it has
100 finished windows and beats the bot's own chances on the newest 20% of
them. Until then the bot trades on its own chances. The status page's
`learning` section says which.

**Copy mode (default since 2026-12-08, `PMUS_STRATEGY=copy_paper`):** the bot
buys only what the practice bot on this PC (http://127.0.0.1:7860) bought in
the same window, using the practice bot's chance for that side, and only if
Polymarket US's own price still leaves the 4¢ edge after the fee. The practice
bot watches the Chainlink price its markets settle on and has learned chances
fitted on thousands of windows. No pick, a stale practice bot or a different
window: no trade (`PMUS_COPY_FALLBACK=own` uses the bot's own model instead).
`PMUS_STRATEGY=own` turns copy mode off. The bot's own chance is still worked
out and logged every cycle, so its calibration and learning keep building.

If the four exchanges' Bitcoin prices are more than $30 apart, half the extra
is added to the model's uncertainty; above $50 (`PMUS_MAX_SPOT_SPREAD_USD`)
it doesn't trade.

## Real money (only when you decide)

Real orders need **all** of these, and none of them can be done by the bot,
the status page, or an AI assistant:

1. A funded Polymarket US account and API keys from https://polymarket.us/developer.
2. The keys in `%LOCALAPPDATA%\PolymarketUSBot\secrets.env` (shortcut: **Add API keys**).
3. `PMUS_MODE=live` in `config.env` (shortcut: **Edit settings**).
4. The **Arm real money** shortcut, where you type `ARM` after reading the limits.
5. A restart of the bot. It cancels any leftover orders, checks your balance
   and the PC's clock, and only then places real orders.

Every real order is an immediate-or-cancel limit order at the bot's limit, so
it can never pay more than the price the bot decided on. After each fill the
bot reads the order and your position back from the exchange; if anything
doesn't add up (a worse price, the wrong side, an order it can't confirm) it
stops trading until you check and run **Resume trading**.

**Hard limits (all modes):** 5 contracts and $5 a trade by default (ceiling 50
contracts / $50); stops for the UTC day after losing $15 (ceiling $200), 6
losses in a row, or 60 trades; counts money still at stake in an unsettled
trade as lost before it opens another; keeps $5 of buying power in reserve (`PMUS_MIN_CASH_RESERVE_USD`; $20 until
2026-12-08).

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

- Live orders go through v1 marked as automated: Up = ORDER_INTENT_BUY_LONG
  at the Yes price, Down = ORDER_INTENT_BUY_SHORT at the Yes price
  1 − (No limit): Polymarket US prices every order in Yes terms ("buy NO at
  $0.40 = sell YES at $0.60", docs.polymarket.us/concepts/orders). Until
  2026-12-08 the No price itself was sent, so no Down order ever filled.
  Every fill is checked against the account's position and cost before it's
  trusted. If v1 refuses an Up order outright, it's sent once as a v2 BID.
- Dry-run fills assume the whole order fills at the quoted price; real
  immediate-or-cancel orders can fill partly or not at all.
- Fees: Polymarket US charges API taker trades 0.0695 (and rebates 70% of it
  daily through 2026-12-31) but app orders 0.11, fixed when the order is
  placed. The first real fill (a v2 order, which can't say it's automated)
  was charged the app rate. Each fill's note says which rate it was charged;
  the 70% rebate isn't counted in the bot's results.
- Bitcoin's price comes from public exchange prices, a stand-in for BRTI.
