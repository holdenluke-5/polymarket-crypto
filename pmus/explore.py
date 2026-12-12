"""Exploration simulations (Luke, 2026-12-12). Nothing here trades.

Runs in its own background thread with its own connections, so a problem here
can't slow down or stop real trading. It never touches the exchange account:
it only reads public prices (Polymarket US's gateway and Kalshi's public market
data) and writes to its own table, ``explore_trades``.

The ideas, as numbered on the Simulations tab:

- 23 ``pm_pair``: buy Up AND Down on Polymarket US when both together cost
  under $1 after fees. On Polymarket US both sides are one contract (Down
  costs 1 - the Yes bid), so Up + Down always costs $1 + the spread and this
  can never happen. The row records the cheapest pair seen, as proof.
- 24 ``x_pair``: the same across two exchanges, on 15-minute windows: Up on
  one of Polymarket US / Kalshi and Down on the other, when the pair costs
  under $1 after both fees (at least 1¢ locked in). Both settle on the CF
  Benchmarks Bitcoin index averaged over the last minute, but each from its
  own start price, so a pair loses if the final average lands between the two
  start prices. The note shows how often the start prices differ.
- 25 ``k_signal``: Kalshi's 15-minute market (much more traded) as the chance,
  moved from Kalshi's start price to Polymarket US's with the bot's model;
  buy that side on Polymarket US 15m when the chance beats the ask plus the
  fee by 4¢ (50-95¢, 60+ s left, one per window).
- 26 ``mm2``: two-sided resting orders on Polymarket US 5m: wait to buy Up at
  the Up bid and Down at the Down bid (no fee for resting orders). Once one
  side fills, the other side waits only at a price that keeps the pair at 99¢
  or less. A waiting order fills only when the other side's price is seen
  below it. Gone with under 60 s left.
- 27 ``own15``: the bot's own chances with its normal rules (4¢ edge after
  the fee, 50-95¢, 60+ s left) on Polymarket US 15-minute windows.

Fills assume the quoted prices, so real results would be somewhat worse.
``PMUS_EXPLORE=off`` in config.env turns all of this off.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from statistics import NormalDist
from typing import Any

from pmus import clock, fees, model, strategy
from pmus.gateway import Gateway, Quote
from pmus.http import Client, HttpError

log = logging.getLogger("pmus.explore")

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
KALSHI_SERIES = "KXBTC15M"
KALSHI_TAKER_RATE = 0.07
LOOP_SECONDS = 2.0
KALSHI_EVERY = 3.0
SETTLE_EVERY = 30.0
SETTLE_DELAY = 20.0
FRESH_SECONDS = 5.0
MIN_TAU = 60.0
PAIR_MIN_PROFIT = 0.01      # x_pair: at least 1¢ a pair locked in after fees
MM_STOP_TAU = 60.0          # mm2: waiting orders gone with under this left
MM_PAIR_MAX = 0.99          # mm2: second leg only at a price keeping the pair at or under this
K_MAX_SPREAD = 0.06         # k_signal: Kalshi bid/ask this wide or wider isn't trusted
W5, W15 = 300, 900

RULES: dict[str, tuple[str, str]] = {
    "pm_pair": ("23", "Buy Up and Down together on Polymarket US for under $1"),
    "x_pair": ("24", "Up on one exchange + Down on the other (Polymarket US + Kalshi, 15m) for under $1"),
    "k_signal": ("25", "Use Kalshi's 15m price as the chance, buy on Polymarket US 15m"),
    "mm2": ("26", "Two-sided resting orders: wait at both bids (Polymarket US 5m)"),
    "own15": ("27", "The bot's own chances on 15-minute windows (Polymarket US)"),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS explore_trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  rule TEXT NOT NULL,
  window_key TEXT NOT NULL,
  venue TEXT NOT NULL,          -- pm or kalshi
  timeframe TEXT NOT NULL,      -- 5m or 15m
  window_start INTEGER NOT NULL,
  window_end INTEGER NOT NULL,
  market_ref TEXT,              -- Polymarket US market slug or Kalshi ticker
  side TEXT NOT NULL,           -- Up or Down
  qty REAL NOT NULL,
  price REAL NOT NULL,
  fee_usd REAL NOT NULL,
  state TEXT NOT NULL,          -- waiting / filled / gone
  how TEXT,                     -- taker / maker
  posted_ts REAL NOT NULL,
  ts REAL,
  tau REAL,
  note TEXT,
  outcome TEXT,
  pnl_usd REAL,
  UNIQUE(rule, window_key, venue, side)
);
CREATE INDEX IF NOT EXISTS idx_explore_rule ON explore_trades(rule);
"""


# -- helpers --------------------------------------------------------------------
def kalshi_fee_usd(contracts: float, price: float, rate: float = KALSHI_TAKER_RATE) -> float:
    """Kalshi's general taker fee: rate x C x P x (1 - P), rounded up to the next cent."""
    exact = Decimal(str(rate)) * Decimal(str(contracts)) * Decimal(str(price)) * (1 - Decimal(str(price)))
    return float(exact.quantize(Decimal("0.01"), rounding=ROUND_CEILING))


def _f(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _ts(v: Any) -> float | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _kprice(m: dict[str, Any], name: str) -> float | None:
    """A Kalshi price in dollars: ``<name>_dollars`` ("0.5600"), else the older cents field."""
    v = _f(m.get(f"{name}_dollars"))
    if v is not None:
        return v
    c = _f(m.get(name))
    return None if c is None else c / 100.0


class KQuote:
    """One Kalshi market, read at ``read_at``. Yes = Bitcoin finishes at or above the strike (Up)."""

    def __init__(self, m: dict[str, Any], read_at: float) -> None:
        self.ticker = str(m.get("ticker") or "")
        self.close_ts = _ts(m.get("close_time"))
        self.open_ts = _ts(m.get("open_time"))
        self.strike = _f(m.get("floor_strike"))
        self.status = str(m.get("status") or "")
        self.yes_bid = _kprice(m, "yes_bid")
        self.yes_ask = _kprice(m, "yes_ask")
        self.no_ask = _kprice(m, "no_ask")
        if self.no_ask is None and self.yes_bid is not None:
            self.no_ask = round(1.0 - self.yes_bid, 4)
        self.result = str(m.get("result") or "").lower()
        self.read_at = read_at

    @staticmethod
    def _ok(p: float | None) -> bool:
        return p is not None and 0.0 < p < 1.0

    @property
    def up_ask(self) -> float | None:
        return self.yes_ask if self._ok(self.yes_ask) else None

    @property
    def down_ask(self) -> float | None:
        return self.no_ask if self._ok(self.no_ask) else None

    @property
    def outcome(self) -> str | None:
        return {"yes": "Up", "no": "Down"}.get(self.result)


def parse_kalshi_markets(payload: Any, now: float) -> list[KQuote]:
    markets = payload.get("markets") if isinstance(payload, dict) else None
    return [KQuote(m, now) for m in markets or [] if isinstance(m, dict)]


def pm_cost(side_ask: float, qty: float, rate: float) -> float:
    return side_ask + fees.fee_per_share(qty, side_ask, rate)


def k_cost(side_ask: float, qty: float) -> float:
    return side_ask + kalshi_fee_usd(qty, side_ask) / qty


def shift_chance(p_up: float, strike_from: float, strike_to: float, sigma: float, tau: float) -> float | None:
    """A chance of finishing above ``strike_from`` turned into one for ``strike_to``,
    with the bot's random-walk model of Bitcoin over ``tau`` seconds."""
    var = model.settle_variance(sigma, tau)
    if var <= 0 or strike_from <= 0 or strike_to <= 0 or not 0.0 < p_up < 1.0:
        return None
    sd = math.sqrt(var)
    z = NormalDist().inv_cdf(p_up) + math.log(strike_from / strike_to) / sd
    return min(0.995, max(0.005, NormalDist().cdf(z)))


def _fresh(q, now: float) -> bool:
    return q is not None and now - float(q.read_at) <= FRESH_SECONDS


def _round_down(p: float, tick: float = 0.01) -> float:
    return round(math.floor(p / tick + 1e-9) * tick, 4)


# -- storage --------------------------------------------------------------------
class Store:
    def __init__(self, ledger) -> None:
        self.ledger = ledger
        with ledger._db() as db:  # noqa: SLF001 - same database file, own table
            db.executescript(SCHEMA)

    def rows(self, rule: str | None = None, window_key: str | None = None) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM explore_trades WHERE 1=1", []
        if rule is not None:
            q += " AND rule = ?"
            args.append(rule)
        if window_key is not None:
            q += " AND window_key = ?"
            args.append(window_key)
        with self.ledger._db() as db:  # noqa: SLF001
            return [dict(r) for r in db.execute(q + " ORDER BY id", args).fetchall()]

    def insert(self, **row: Any) -> None:
        cols = tuple(row)
        with self.ledger._db() as db:  # noqa: SLF001
            db.execute(f"INSERT OR IGNORE INTO explore_trades({', '.join(cols)}) "
                       f"VALUES ({', '.join('?' for _ in cols)})", tuple(row.values()))

    _COLS = frozenset({"state", "how", "price", "fee_usd", "ts", "tau", "note"})

    def update(self, row_id: int, **changes: Any) -> None:
        bad = set(changes) - self._COLS
        if bad:
            raise ValueError(f"not an explore column: {sorted(bad)}")
        sets = ", ".join(f"{k} = ?" for k in changes)
        with self.ledger._db() as db:  # noqa: SLF001
            db.execute(f"UPDATE explore_trades SET {sets} WHERE id = ?", (*changes.values(), row_id))

    def unsettled(self, before: float) -> list[dict[str, Any]]:
        with self.ledger._db() as db:  # noqa: SLF001
            return [dict(r) for r in db.execute(
                "SELECT * FROM explore_trades WHERE state = 'filled' AND pnl_usd IS NULL AND window_end < ?",
                (before,)).fetchall()]

    def expire_waiting(self, before_end: float) -> None:
        with self.ledger._db() as db:  # noqa: SLF001
            db.execute("UPDATE explore_trades SET state = 'gone' WHERE state = 'waiting' AND window_end <= ?",
                       (before_end,))

    def settle(self, row_id: int, outcome: str) -> None:
        with self.ledger._db() as db:  # noqa: SLF001
            r = db.execute("SELECT side, qty, price, fee_usd FROM explore_trades WHERE id = ?", (row_id,)).fetchone()
            if r is None:
                return
            q = float(r["qty"])
            pnl = (q if outcome == r["side"] else 0.0) - q * float(r["price"]) - float(r["fee_usd"])
            db.execute("UPDATE explore_trades SET outcome = ?, pnl_usd = ? WHERE id = ?",
                       (outcome, round(pnl, 4), row_id))


# -- the explorer -----------------------------------------------------------------
class Explorer:
    def __init__(self, ledger, settings, spot, *, http: Client | None = None, clock_fn=time.time,
                 gw5: Gateway | None = None, gw15: Gateway | None = None) -> None:
        self.s = settings
        self.spot = spot
        self.store = Store(ledger)
        self.ledger = ledger
        self.http = http or Client(timeout=4.0, retries=0)
        self._now = clock_fn
        self.gw = {"5m": gw5 or Gateway(self.http, "5m", W5, clock_fn=clock_fn),
                   "15m": gw15 or Gateway(self.http, "15m", W15, clock_fn=clock_fn)}
        self.kalshi: dict[int, KQuote] = {}   # by close time
        self._k_at = -1e18
        self._settle_at = -1e18
        self.status: dict[str, Any] = {"running": False, "kalshi": None, "kalshi_error": None,
                                       "pm_error": None, "error": None, "last_cycle": None}
        self.pm_pair = dict(ledger.get("explore_pm_pair") or {"seen": 0, "min_cost": None, "under_1": 0})
        self._pair_saved = 0.0

    # -- reading prices --------------------------------------------------------
    def _pm(self, tf: str, start: int):
        gw = self.gw[tf]
        try:
            market = gw.market(start)
            if market is None or not market.open or market.price_to_beat is None:
                return market, None
            return market, gw.quote(market.slug)
        except (HttpError, OSError, ValueError) as exc:
            self.status["pm_error"] = f"{tf}: {str(exc)[:120]}"
            return None, None

    def _refresh_kalshi(self, now: float) -> None:
        if now - self._k_at < KALSHI_EVERY:
            return
        self._k_at = now
        try:
            payload = self.http.get_json(f"{KALSHI}/markets?series_ticker={KALSHI_SERIES}&status=open&limit=20")
        except (HttpError, OSError, ValueError) as exc:
            self.status["kalshi_error"] = str(exc)[:160]
            return
        quotes = parse_kalshi_markets(payload, now)
        for k in quotes:
            if k.close_ts is not None:
                self.kalshi[int(round(k.close_ts))] = k
        for key in [k for k in self.kalshi if k < now - 3600]:
            self.kalshi.pop(key, None)
        self.status["kalshi"] = {"markets": len(quotes), "read_at": now}
        self.status["kalshi_error"] = None

    # -- one cycle ----------------------------------------------------------------
    def cycle(self) -> None:
        now = self._now()
        rate = self.s.fee_rate
        # 5-minute window: two-sided resting orders, and the single-book pair check.
        s5 = clock.window_start(now, W5)
        m5, q5 = self._pm("5m", s5)
        if m5 is not None and _fresh(q5, now):
            self._note_pm_pair(q5, rate, now)
            self.mm_step(f"5m:{s5}", m5.slug, s5, s5 + W5 - now, q5, now)
        # 15-minute window: own chances, Kalshi signal, cross-exchange pair.
        s15 = clock.window_start(now, W15)
        m15, q15 = self._pm("15m", s15)
        self._refresh_kalshi(now)
        k = self.kalshi.get(s15 + W15)
        tau15 = s15 + W15 - now
        if m15 is not None and _fresh(q15, now):
            self._note_pm_pair(q15, rate, now)
            self.own15_step(f"15m:{s15}", m15, s15, tau15, q15, now)
            if k is not None and _fresh(k, now):
                self.k_signal_step(f"15m:{s15}", m15, s15, tau15, q15, k, now)
                self.x_pair_step(f"15m:{s15}", m15, s15, tau15, q15, k, now)
        self.store.expire_waiting(now)
        if now - self._settle_at >= SETTLE_EVERY:
            self._settle_at = now
            self.settle(now)
        self.status["last_cycle"] = now

    # -- idea 23 ----------------------------------------------------------------
    def _note_pm_pair(self, q: Quote, rate: float, now: float) -> None:
        if q.up_ask is None or q.down_ask is None:
            return
        qty = float(self.s.shares)
        cost = pm_cost(q.up_ask, qty, rate) + pm_cost(q.down_ask, qty, rate)
        p = self.pm_pair
        p["seen"] = int(p.get("seen") or 0) + 1
        if p.get("min_cost") is None or cost < p["min_cost"]:
            p["min_cost"] = round(cost, 4)
        if cost < 1.0:
            p["under_1"] = int(p.get("under_1") or 0) + 1
        if now - self._pair_saved > 60:
            self._pair_saved = now
            self.ledger.set("explore_pm_pair", p)

    # -- idea 27 ----------------------------------------------------------------
    def _chance_up(self, market, tau: float) -> float | None:
        reading = self.spot.read()
        sigma = self.spot.sigma()
        if reading is None or reading.price is None or sigma is None or market.price_to_beat is None:
            return None
        basis = self.s.basis_usd + max(0.0, (reading.spread or 0.0) - 30.0) / 2.0
        return model.up_chance(reading.price, market.price_to_beat, sigma, tau, basis)

    def _buy(self, rule: str, key: str, venue: str, tf: str, start: int, ref: str, side: str, price: float,
             qty: float, fee: float, now: float, tau: float, note: str = "", how: str = "taker",
             state: str = "filled") -> None:
        self.store.insert(rule=rule, window_key=key, venue=venue, timeframe=tf, window_start=start,
                          window_end=start + (W15 if tf == "15m" else W5), market_ref=ref, side=side,
                          qty=qty, price=price, fee_usd=fee, state=state, how=how, posted_ts=now,
                          ts=now if state == "filled" else None, tau=round(tau, 1), note=note)

    def _qty(self, price: float) -> float:
        qty = float(self.s.shares)
        if price * qty > self.s.max_trade_usd:
            qty = float(int(self.s.max_trade_usd / price))
        return qty

    def own15_step(self, key: str, market, start: int, tau: float, q: Quote, now: float) -> None:
        if tau < MIN_TAU or self.store.rows("own15", key):
            return
        p = self._chance_up(market, tau)
        if p is None:
            return
        d = strategy.decide(up_chance=p, quote=q, tau=tau, settings=self.s, shares=self.s.shares,
                            fee_rate=self.s.fee_rate, tick=market.tick)
        if d.action != "buy" or d.price is None:
            return
        qty = self._qty(d.price)
        if qty < 1:
            return
        self._buy("own15", key, "pm", "15m", start, market.slug, d.side, d.price, qty,
                  fees.taker_fee_usd(qty, d.price, self.s.fee_rate), now, tau,
                  note=f"chance {d.chance * 100:.1f}%")

    # -- idea 25 ----------------------------------------------------------------
    def k_signal_step(self, key: str, market, start: int, tau: float, q: Quote, k: KQuote, now: float) -> None:
        if tau < MIN_TAU or self.store.rows("k_signal", key):
            return
        if k.yes_bid is None or k.yes_ask is None or not 0 < k.yes_bid < k.yes_ask < 1:
            return
        if k.yes_ask - k.yes_bid >= K_MAX_SPREAD or k.strike is None or market.price_to_beat is None:
            return
        sigma = self.spot.sigma()
        if sigma is None:
            return
        k_up = (k.yes_bid + k.yes_ask) / 2.0
        p = shift_chance(k_up, k.strike, market.price_to_beat, sigma, tau)
        if p is None:
            return
        d = strategy.decide(up_chance=p, quote=q, tau=tau, settings=self.s, shares=self.s.shares,
                            fee_rate=self.s.fee_rate, tick=market.tick)
        if d.action != "buy" or d.price is None:
            return
        qty = self._qty(d.price)
        if qty < 1:
            return
        self._buy("k_signal", key, "pm", "15m", start, market.slug, d.side, d.price, qty,
                  fees.taker_fee_usd(qty, d.price, self.s.fee_rate), now, tau,
                  note=f"Kalshi {k_up * 100:.1f}% at ${k.strike:,.2f} -> {p * 100:.1f}% at "
                       f"${market.price_to_beat:,.2f}")

    # -- ideas 1 + 2 = 24 -----------------------------------------------------------
    def x_pair_step(self, key: str, market, start: int, tau: float, q: Quote, k: KQuote, now: float) -> None:
        if tau < MIN_TAU or self.store.rows("x_pair", key):
            return
        rate = self.s.fee_rate
        options = []
        if q.up_ask is not None and k.down_ask is not None:
            options.append((("pm", "Up", q.up_ask), ("kalshi", "Down", k.down_ask)))
        if k.up_ask is not None and q.down_ask is not None:
            options.append((("kalshi", "Up", k.up_ask), ("pm", "Down", q.down_ask)))
        qty = float(self.s.shares)
        best = None
        for legs in options:
            cost = sum(pm_cost(p, qty, rate) if v == "pm" else k_cost(p, qty) for v, _, p in legs)
            if best is None or cost < best[0]:
                best = (cost, legs)
        if best is None or best[0] > 1.0 - PAIR_MIN_PROFIT + 1e-9:
            return
        gap = None if k.strike is None or market.price_to_beat is None else k.strike - market.price_to_beat
        note = (f"pair {best[0] * 100:.1f}¢" + (f"; Kalshi start ${gap:+,.2f} vs Polymarket US" if gap is not None
                                                 else ""))
        for venue, side, price in best[1]:
            fee = fees.taker_fee_usd(qty, price, rate) if venue == "pm" else kalshi_fee_usd(qty, price)
            self._buy("x_pair", key, venue, "15m", start, market.slug if venue == "pm" else k.ticker, side,
                      price, qty, fee, now, tau, note=note)

    # -- idea 26 ----------------------------------------------------------------
    def mm_step(self, key: str, market_slug: str, start: int, tau: float, q: Quote, now: float) -> None:
        legs = {r["side"]: r for r in self.store.rows("mm2", key)}
        bids = {"Up": q.yes_bid, "Down": None if q.yes_ask is None else round(1.0 - q.yes_ask, 4)}
        asks = {"Up": q.up_ask, "Down": q.down_ask}
        qty = float(self.s.shares)
        # 1. Fills: a waiting buy fills when that side's ask is seen below it.
        for side, r in legs.items():
            if r["state"] == "waiting" and asks[side] is not None and asks[side] < float(r["price"]) - 1e-9 \
                    and tau >= 10:
                self.store.update(r["id"], state="filled", how="maker", ts=now, tau=round(tau, 1))
                r["state"] = "filled"
        if tau < MM_STOP_TAU:
            for r in legs.values():
                if r["state"] == "waiting":
                    self.store.update(r["id"], state="gone", ts=now, tau=round(tau, 1))
            return
        filled = {s: float(r["price"]) for s, r in legs.items() if r["state"] == "filled"}
        # 2. Post or move each side's waiting order to that side's bid.
        for side in ("Up", "Down"):
            if side in filled:
                continue
            target = bids[side]
            if target is None or not 0.0 < target < 1.0:
                continue
            other = "Down" if side == "Up" else "Up"
            if other in filled:
                target = min(target, _round_down(MM_PAIR_MAX - filled[other]))
                if target <= 0:
                    continue
            r = legs.get(side)
            if r is None:
                self._buy("mm2", key, "pm", "5m", start, market_slug, side, target, qty, 0.0, now, tau,
                          how="maker", state="waiting")
            elif r["state"] == "waiting" and abs(float(r["price"]) - target) > 1e-9:
                self.store.update(r["id"], price=target)

    # -- settling -------------------------------------------------------------------
    def settle(self, now: float) -> None:
        rows = self.store.unsettled(now - SETTLE_DELAY)
        pm_done: dict[tuple[str, int], str | None] = {}
        k_done: dict[str, str | None] = {}
        for r in rows:
            if r["venue"] == "pm":
                key = (r["timeframe"], int(r["window_start"]))
                if key not in pm_done:
                    try:
                        m = self.gw[r["timeframe"]].market(int(r["window_start"]), refresh=True)
                        pm_done[key] = m.outcome if m is not None else None
                    except (HttpError, OSError, ValueError):
                        pm_done[key] = None
                outcome = pm_done[key]
            else:
                t = r["market_ref"]
                if t not in k_done:
                    try:
                        payload = self.http.get_json(f"{KALSHI}/markets/{t}")
                        m = payload.get("market") if isinstance(payload, dict) else None
                        k_done[t] = KQuote(m, now).outcome if isinstance(m, dict) else None
                    except (HttpError, OSError, ValueError):
                        k_done[t] = None
                outcome = k_done[t]
            if outcome in ("Up", "Down"):
                self.store.settle(r["id"], outcome)

    # -- thread -------------------------------------------------------------------
    def run_forever(self, stop: threading.Event) -> None:
        self.status["running"] = True
        while not stop.is_set():
            t0 = time.monotonic()
            try:
                self.cycle()
                self.status["error"] = None
            except Exception as exc:  # noqa: BLE001 - never let this thread die
                self.status["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
                log.exception("explore cycle failed")
            stop.wait(max(0.2, LOOP_SECONDS - (time.monotonic() - t0)))


def enabled(home=None, environ=None) -> bool:
    from pmus import config

    env = dict(config.read_env_file((home or config.app_home()) / "config.env"))
    env.update({k: v for k, v in (environ if environ is not None else os.environ).items() if k == "PMUS_EXPLORE"})
    return env.get("PMUS_EXPLORE", "on").strip().lower() not in ("0", "false", "no", "off")


def start(ledger, settings, spot) -> Explorer | None:
    if not enabled():
        return None
    ex = Explorer(ledger, settings, spot)
    stop = threading.Event()
    ex._stop = stop  # noqa: SLF001
    threading.Thread(target=ex.run_forever, args=(stop,), name="explore", daemon=True).start()
    return ex


# -- the Simulations tab ----------------------------------------------------------
def table_rows(ledger, explorer: Explorer | None = None) -> list[dict[str, Any]]:
    from pmus import sims

    store = Store(ledger)
    out: list[dict[str, Any]] = []
    kind = "Explore (simulated)"

    # 23: proof it can't happen on one book.
    p = dict(ledger.get("explore_pm_pair") or {})
    if explorer is not None:
        p = dict(explorer.pm_pair)
    seen, mn, under = int(p.get("seen") or 0), p.get("min_cost"), int(p.get("under_1") or 0)
    idea, name = RULES["pm_pair"]
    out.append({"key": "pm_pair", "idea": idea, "name": name, "kind": kind,
                "note": (f"checked {seen:,} times; cheapest pair ${mn:.3f}, under $1 {under} times "
                         "(one contract: Up + Down = $1 + the spread)") if seen else "waiting for prices",
                "n": 0, "won": None, "avg_price": None, "break_even": None, "pnl_usd": 0.0, "per_trade": None,
                "z": None, "open": 0, "ready": False, "verdict": "impossible" if seen else "starting"})

    def pair_score(rule: str, note_fn) -> dict[str, Any]:
        rows = [r for r in store.rows(rule) if r["state"] == "filled"]
        by: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by.setdefault(r["window_key"], []).append(r)
        done = {k: v for k, v in by.items() if all(r["pnl_usd"] is not None for r in v)}
        pnls = [sum(float(r["pnl_usd"]) for r in v) for v in done.values()]
        wins = sum(1 for x in pnls if x > 0)
        sc = sims._score(pnls, wins, 0.0, 0.0, len(by) - len(done))  # noqa: SLF001
        idea, name = RULES[rule]
        return {"key": rule, "idea": idea, "name": name, "kind": kind, "note": note_fn(by, done),
                "break_even": None, **sc, "avg_price": None}

    def xnote(by, done):
        if not by:
            k_ok = explorer is None or explorer.status.get("kalshi_error") is None
            return "no pair under $1 yet" + ("" if k_ok else " (Kalshi unreachable)")
        split = sum(1 for v in done.values() if sum(float(r["pnl_usd"]) for r in v) < 0)
        return f"{len(by)} pairs; {split} lost because the two start prices split the result"

    out.append(pair_score("x_pair", xnote))

    def single(rule: str) -> dict[str, Any]:
        rows = [r for r in store.rows(rule) if r["state"] == "filled"]
        settled = [r for r in rows if r["pnl_usd"] is not None]
        sc = sims._rows_score(settled, len(rows) - len(settled))  # noqa: SLF001
        idea, name = RULES[rule]
        note = ""
        if rule == "k_signal" and explorer is not None and explorer.status.get("kalshi_error"):
            note = "Kalshi unreachable: " + explorer.status["kalshi_error"][:60]
        return {"key": rule, "idea": idea, "name": name, "kind": kind, "note": note, **sc}

    out.append(single("k_signal"))

    def mm_note(by, done):
        both = sum(1 for v in by.values() if len(v) == 2)
        return f"filled in {len(by)} windows; both sides in {both}" if by else "no fills yet"

    out.append(pair_score("mm2", mm_note))
    out.append(single("own15"))
    return out
