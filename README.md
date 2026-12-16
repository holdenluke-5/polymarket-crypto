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

Every second, for the current window:

1. Reads the window's **price to beat** from Polymarket US (a one-minute
   average of CF Benchmarks' BRTI Bitcoin index) and the Up price (Yes ask)
   and Down price (1 − Yes bid).
2. Reads Bitcoin's price from Coinbase, Kraken, Bitstamp and Gemini (the
   exchanges BRTI is built from), each at the middle of its best bid and ask,
   and uses the median. Since 2026-12-09 these are kept current in the
   background (`pmus/spot.py`, `LiveSpotFeed`): Coinbase and Kraken stream
   every change over their public WebSocket feeds, Bitstamp and Gemini are
   read once a second, and a stream that drops is covered by once-a-second
   reads until it's back. Reading the price costs nothing, so it's read
   right after Polymarket US's quote (both equally fresh) and again just
   before an order goes out. Prices more than 3 seconds old aren't used, and
   it doesn't decide unless the newest is at most 2 seconds old (ages are
   measured on a clock that Windows time corrections can't move).
   One exchange more than $50 from the rest is ignored; if fewer than two
   remain, it doesn't trade. (`PMUS_PRICE_STREAMS=off`: the four exchanges
   are read every cycle instead, and cycles slow to every 2 seconds.)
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
5. **Last look:** just before the order goes out, the chance is worked out
   again with Bitcoin's newest price. If the edge no longer clears 4¢, the
   order isn't sent ("Bitcoin moved against Up while deciding"); if it still
   clears but by less, the order's limit is lowered to match.

Why the last look and the live prices: the first real fills (2026-12-08)
landed 4–5¢ below the quote and lost. That's the pattern of buying just as
the market moved against the bet, which a bot whose Bitcoin price is a
couple of seconds old does: makers have already repriced. The 2¢ slippage
allowance is kept on purpose: without it the bot could only ever fill when
the price moved its way *less*, never more, which makes the bias worse.

These are the rules of the paper trader's best per-trade strategy so far
("Learning, 4¢ edge, 1 trade a window"). Its learned correction (the bot's
chance blended with the market's price, `pmus/learning.py`) is fitted on this
bot's own Polymarket US windows, refitted hourly, and used only once it has
100 finished windows and beats the bot's own chances on the newest 20% of
them. Until then the bot trades on its own chances. The status page's
`learning` section says which.

**Copy Terry (default since 2026-12-10, `PMUS_STRATEGY=copy_terry`):** the bot
buys terrycalls.com's first call for each 5-minute window at the ask (50-95¢,
limit 2¢ above). Since 2026-12-12 (`PMUS_TERRY_NEED_MOVE=on`) it buys only if
Bitcoin moved Terry's way in the 30 seconds before the call was seen, judged
once per window; with no price history it skips. `off` copies every call.

**Copy the practice bot (`PMUS_STRATEGY=copy_paper`, the default 2026-12-08 to 12-10):** the bot
buys only what the practice bot on this PC (http://127.0.0.1:7860) bought in
the same window, using the practice bot's chance for that side, and only if
Polymarket US's own price still leaves the 4¢ edge after the fee. The practice
bot watches the Chainlink price its markets settle on and has learned chances
fitted on thousands of windows. No pick, a stale practice bot or a different
window: no trade (`PMUS_COPY_FALLBACK=own` uses the bot's own model instead).
`PMUS_STRATEGY=own` turns copy mode off. The bot's own chance is still worked
out and logged every cycle, so its calibration and learning keep building.

The practice bot's chance can be several seconds old (it reads every 5
seconds, and readings up to 20 seconds old are accepted). Since 2026-12-09
the bot takes off however much Bitcoin's move since that reading has cost
the copied side by its own model, using its own record of Bitcoin's price
at the time of the practice bot's reading. A move in the side's favour is
not added. So a pick whose price is falling isn't bought on a stale chance.
If that move can't be measured (no price record from then) and the reading
is more than 2 seconds old, the pick isn't bought.

## Resting orders (hybrid entry, off unless you turn it on)

Polymarket US charges its fee only to the order that takes liquidity;
resting orders that someone else fills ("makers") pay nothing at the base
tier (docs.polymarket.us/fees). With `PMUS_ENTRY=hybrid` the bot, while more
than 90 seconds are left (`PMUS_MAKER_TAKE_SECONDS`), rests one buy at the
side's best bid when the chance beats the bid by at least 4¢
(`PMUS_MAKER_EDGE_MIN`), cancels it if that edge goes, moves it up if
outbid, and with 90 seconds left cancels what's left and buys the rest at
the ask only if the normal edge after the fee still clears. Real resting
orders are maker-only (`participateDontInitiate`) and good-till-date: they
expire on their own a minute before the window ends even if the bot stops.
Stopping, disarming or a halt cancels them at once, and so does any cycle
that can't read the prices it needs to judge one. If an order's placement
can't be confirmed, or anything about a fill doesn't add up, the bot cancels
every order in that market, keeps cancelling every 5 seconds until the window
ends, and stops trading until you check the app and resume.

It's off by default because resting orders fill mostly when the market moves
against them: the practice bot's resting-order shadow lost $22.85 (its fills
won 53% at 55¢) by 2026-12-08. The bot simulates the hybrid rule on every
window anyway (a simulated bid fills only when the ask trades below it) and
shows it next to its real trades on the status page, "Resting orders vs
buying at the ask". Turn it on only if that comparison favours it over a
few hundred windows. If the exchange refuses three resting orders in a row,
the bot goes back to buying at the ask until it's restarted.

## Status page extras (2026-12-09)

- **Ready to trade bigger?** Four checks on the real trades: 300+ settled,
  profit after fees above zero, profit per trade clearly above zero (z ≥ 2),
  and a win rate above the break-even rate for the prices paid. Advice only:
  the size is always `PMUS_SHARES`. The `arm` command prints the same checks.
- **Fees and fills:** how many real fills were charged the API rate (0.0695)
  vs the app rate (0.11), whether a Down order has filled yet, and results
  by the price paid against the win rate needed to break even.
- **Bitcoin prices:** which exchanges are live streams and how old each is.

If the four exchanges' Bitcoin prices are more than $30 apart, half the extra
is added to the model's uncertainty; above $50 (`PMUS_MAX_SPOT_SPREAD_USD`)
it doesn't trade.

## Desktop app and exploration simulations (2026-12-12)

**Desktop app.** The installer puts a **Polymarket Bot** shortcut (Bitcoin
icon) on the desktop and in the Start menu. It opens the status page in its own
window (Microsoft Edge app mode: no tabs or address bar, its own taskbar entry)
and starts the bot first, minimized, if it isn't running. Closing the window
doesn't stop the bot. Starting the bot any other way also opens this window
instead of a browser tab. Files: `tools/windows/desktop_app/`, copied to
`%LOCALAPPDATA%\PolymarketUSBot\desktop_app\`; the page's icon is served from
there (`/favicon.ico`).

**Ideas 23-27 (`pmus/explore.py`).** Simulations only: a separate thread with
its own connections that reads public prices (the Polymarket US gateway and
Kalshi's public market data, read-only; no Kalshi account or orders) and writes
to its own table, `explore_trades`. It can't place orders or slow real trading.
Rows on the Simulations tab:

- 23: Up + Down together on Polymarket US for under $1. Impossible on one book
  (Down = 1 - the Yes bid, so a pair costs $1 + the spread); the row shows the
  cheapest pair seen.
- 24: Up on one of Polymarket US / Kalshi and Down on the other, 15-minute
  windows, when the pair costs under $1 after both fees. Both settle on the CF
  Benchmarks index's last-minute average but from different start prices, so a
  pair can lose if the result lands between them.
- 25: Kalshi's 15m price (moved to Polymarket US's start price with the bot's
  model) as the chance; buy on Polymarket US 15m at a 4¢ edge after the fee.
- 26: two-sided resting orders on 5m: wait at both bids (no fee); after one
  side fills the other waits only where the pair stays at or under 99¢.
- 27: the bot's own chances with its normal rules on 15-minute windows.

`PMUS_EXPLORE=off` in config.env turns it off.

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

**Strategy 24 on its own:** `PMUS_MAIN_TRADES=off` in `config.env` stops the
main strategy from opening any trade, real or simulated. Strategy 24 can then
trade live without it, with either `PMUS_TIMEFRAME`. It still needs
`PMUS_MODE=live`, `PMUS_XPAIR=live`, a Kalshi key, both arm steps (**Arm real
money** and **Arm strategy 24**) and a restart. Trades already open still
settle, and the account floor and every halt still apply. The setting is read
when the bot starts. An older `config.env` doesn't have the line: add it.

**Strategy 24 waits for the price to hold:** a pair is bought only after it has
stayed cheap for `PMUS_XPAIR_HOLD_SECONDS` (default 1; 0 turns the wait off),
checked about three times a second. Shorter gaps were Polymarket US lagging
Kalshi, and its side never filled. The Simulations tab counts how many cheap
pairs vanished and how many held.

**Turning it off:** the Stop / Disarm buttons on the status page, the
**Polymarket US Bot - Stop** shortcut, **Disarm real money**, or just closing
its window.

Real trading can lose money. Practice results don't guarantee profit, and
nothing here is financial advice.

## Files

| Path | What |
|---|---|
| `pmus/gateway.py` | Public Polymarket US market data (no account) |
| `pmus/spot.py` | Bitcoin price from four exchanges (live streams + REST), volatility |
| `pmus/ws.py` | Small WebSocket client (standard library) for the price streams |
| `pmus/hybrid.py` | Resting orders: the hybrid rule, its simulation, real resting orders |
| `pmus/model.py` | Chance of Up |
| `pmus/strategy.py` | Entry rule |
| `pmus/risk.py` | Hard limits and halts |
| `pmus/auth.py`, `pmus/exchange.py` | Signed account API (live mode only) |
| `pmus/executor.py` | Dry-run and live order handling |
| `pmus/ledger.py` | SQLite record (`data\pmus.db`) |
| `pmus/runner.py` | The loop |
| `pmus/runlock.py` | Only one running copy per app folder |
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
- The WebSocket feeds (Coinbase `ticker`, Kraken v2 `ticker` with
  `event_trigger: bbo`) were written from their documentation and tested
  against a local server, not yet against the exchanges themselves: the
  `check` command reports whether they connect on this PC, and the bot falls
  back to once-a-second reads for any that don't.
- Real resting orders (`PMUS_ENTRY=hybrid`) follow the documented v1 order
  fields (`TIME_IN_FORCE_GOOD_TILL_DATE`, `goodTillTime` as RFC 3339 UTC,
  `participateDontInitiate`, `POST /v1/order/{id}/cancel`) but haven't been
  placed for real yet.
