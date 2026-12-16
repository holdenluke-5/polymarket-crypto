"""Strategy 24, traded: Up on one exchange + Down on the other (owner, 2026-12-15).

Polymarket US and Kalshi both list 15-minute Bitcoin up/down markets that
settle on the CF Benchmarks index averaged over the last minute, each from its
own start price. When Up on one and Down on the other cost under $1 together
after both fees, one of the two pays $1 (unless the final average lands
between the two start prices, when both can lose or both can win).

How a pair is placed (the six fill-rate changes from the 2026-12-15 review, plus
room for Polymarket US's price to move: it may pay up to half the leftover profit):
1. Both orders go out at the same moment, from two threads
   (``PMUS_XPAIR_ORDER=together``; ``pm_first`` sends Polymarket US first).
2. Polymarket US, the side that missed more often, is bought at its ask; with
   ``pm_first`` it goes first and Kalshi only if it filled.
3. The Kalshi side may pay up to the pair's leftover profit: the highest price
   at which the pair still clears $1 minus ``xpair_min_profit`` after both
   fees. With ``pm_first`` that's worked out from what Polymarket US really
   charged.
4. A pair starts only when both books show at least ``xpair_min_depth``
   contracts (and at least the pair's size) at the prices used.
5. If one side fills and the other doesn't, the missing side is tried once
   more at the leftover-profit price; if it still misses, the side that filled
   is sold within ``xpair_unwind_seconds``, at no less than its bid minus
   ``xpair_unwind_slip``. If no one will buy at that price it's held to the end.
6. Fills are read from each exchange's own order reply: Kalshi's
   immediate-or-cancel reply carries the fill; Polymarket US's synchronous
   order is read back at once (every 0.1 s, not 0.5 s). Both are then checked
   against the account's position, as the rest of the bot does.

Before any of that, the pair must hold (2026-12-15): it's bought only after it
has cleared every check for ``xpair_hold_seconds``. Kalshi moves first and
Polymarket US follows within a second, so most cheap pairs were an old price
about to go: all 9 first pairs missed on Polymarket US. Pairs that vanish while
waiting are counted, not traded.

Modes (``PMUS_XPAIR``): off; dry_run (default): the same decisions, with each
"order" filled only if a fresh read of that exchange's book, taken after the
decision, still shows the price with enough contracts, so misses are counted
the way they'd happen; live: real orders, only when the main bot is live and
armed, the Kalshi key works, and the owner also ran ``arm-xpair``.

Any order whose result can't be confirmed, or a position that doesn't match,
halts all trading (the main bot's halt; the owner checks both apps and runs
``resume``). One pair per 15-minute window. Own daily loss limit and count.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from pmus import clock, fees
from pmus.executor import LiveExecutor, SafetyStop
from pmus.exchange import Exchange, order_fill, position_cost, position_qty
from pmus.gateway import Gateway, Market, Quote
from pmus.http import Client, HttpError
from pmus.kalshi import Book, KalshiExchange, PublicKalshi, fee_usd as k_fee_usd, ioc_result
from pmus.strategy import Decision

log = logging.getLogger("pmus.xpair")

W15 = 900
FRESH_SECONDS = 3.0
LOOP_SECONDS = 1.0
HOLD_LOOP_SECONDS = 0.3   # how often a pair is checked while it has to hold
HOLD_KEY = "xpair_hold_counts"
SETTLE_DELAY = 30.0
ARMED_KEY = "xpair_armed"
ONE_SIDED_STOP = 3   # real pairs in a row with only one side filled -> halt

SCHEMA = """
CREATE TABLE IF NOT EXISTS xpair_pairs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  mode TEXT NOT NULL,              -- dry_run or live
  window_start INTEGER NOT NULL,
  window_end INTEGER NOT NULL,
  pm_slug TEXT, k_ticker TEXT,
  pm_side TEXT NOT NULL, k_side TEXT NOT NULL,
  qty REAL NOT NULL,
  pm_quote REAL, k_quote REAL, pm_limit REAL, k_limit REAL,
  pm_depth REAL, k_depth REAL,
  plan_cost REAL,                  -- per pair, both fees included
  order_style TEXT,
  status TEXT NOT NULL,            -- sending / both / missed / unwound / held_one / uncertain
  note TEXT,
  opened_ts REAL NOT NULL,
  send_ms REAL,                    -- time from decision to both answers
  pm_outcome TEXT, k_outcome TEXT,
  pnl_usd REAL,
  UNIQUE(mode, window_start)
);
CREATE TABLE IF NOT EXISTS xpair_legs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  pair_id INTEGER NOT NULL,
  venue TEXT NOT NULL,             -- pm or kalshi
  side TEXT NOT NULL,              -- Up or Down
  action TEXT NOT NULL,            -- buy or sell
  try_no INTEGER NOT NULL,
  wanted REAL NOT NULL,
  filled REAL NOT NULL,
  price REAL,                      -- per contract, side terms
  limit_price REAL,
  fee_usd REAL NOT NULL,
  order_id TEXT,
  ts REAL NOT NULL,
  ms REAL,
  note TEXT
);
CREATE INDEX IF NOT EXISTS idx_xpair_legs_pair ON xpair_legs(pair_id);
"""


# -- plain data ---------------------------------------------------------------------
@dataclass
class LegFill:
    filled: float
    price: float | None        # per contract of the side, without the fee
    fee: float
    order_id: str = ""
    note: str = ""
    ms: float = 0.0


@dataclass(frozen=True)
class Plan:
    pm_side: str
    k_side: str
    qty: float
    pm_price: float
    k_price: float
    pm_limit: float
    k_limit: float
    pm_depth: float
    k_depth: float
    cost: float                 # per pair at the quotes, both fees included

    @property
    def profit(self) -> float:
        return 1.0 - self.cost


def pm_unit_cost(price: float, qty: float, rate: float) -> float:
    return price + fees.fee_per_share(qty, price, rate)


def k_unit_cost(price: float, qty: float, rate: float) -> float:
    return price + k_fee_usd(qty, price, rate) / qty


def k_cap(pm_unit: float, qty: float, k_rate: float, min_profit: float, tick: float = 0.01) -> float | None:
    """Change 3: the most the Kalshi side may pay (in ticks, at most 99¢) so the
    pair still clears $1 minus ``min_profit`` after both fees."""
    budget = 1.0 - min_profit - pm_unit
    best = None
    steps = int(round(0.99 / tick))
    for k in range(1, steps + 1):
        p = round(k * tick, 4)
        if k_unit_cost(p, qty, k_rate) <= budget + 1e-9:
            best = p
        else:
            break
    return best


def plan_pair(pm: Book, kb: Book, qty: float, *, pm_rate: float, k_rate: float, min_profit: float,
              min_depth: float) -> tuple[Plan | None, str]:
    """The cheaper of the two pairs, if it clears the profit and depth rules."""
    need = max(min_depth, qty)
    best: Plan | None = None
    cheapest: float | None = None
    thin = ""
    for pm_side, k_side in (("Up", "Down"), ("Down", "Up")):
        pm_ask, pm_qty = pm.ask(pm_side)
        k_ask, kq = kb.ask(k_side)
        if pm_ask is None or k_ask is None:
            continue
        cost = pm_unit_cost(pm_ask, qty, pm_rate) + k_unit_cost(k_ask, qty, k_rate)
        cheapest = cost if cheapest is None else min(cheapest, cost)
        if cost > 1.0 - min_profit + 1e-9:
            continue
        if pm_qty < need or kq < need:   # change 4
            thin = (f"pair {cost * 100:.1f}¢ but only {pm_qty:g} on Polymarket US / {kq:g} on Kalshi "
                    f"at the price (need {need:g})")
            continue
        # Polymarket US prices move 1-3¢ a second, so an order at exactly the
        # ask often arrives after it has ticked up and misses. It may pay up to
        # half of the pair's leftover profit; Kalshi gets the rest (change 3),
        # so the pair still clears $1 - min_profit if both fill at their limits.
        leftover = 1.0 - min_profit - cost
        pm_limit = min(0.99, round(math.floor((pm_ask + leftover / 2) * 100 + 1e-9) / 100, 2))
        pm_limit = max(pm_ask, pm_limit)
        cap = k_cap(pm_unit_cost(pm_limit, qty, pm_rate), qty, k_rate, min_profit)
        while (cap is None or cap < k_ask - 1e-9) and pm_limit > pm_ask + 1e-9:
            pm_limit = round(pm_limit - 0.01, 2)
            cap = k_cap(pm_unit_cost(pm_limit, qty, pm_rate), qty, k_rate, min_profit)
        if cap is None or cap < k_ask - 1e-9:
            continue
        p = Plan(pm_side, k_side, qty, pm_ask, k_ask, pm_limit, cap, pm_qty, kq, round(cost, 6))
        if best is None or p.cost < best.cost:
            best = p
    if best is not None:
        return best, ""
    if thin:
        return None, thin
    if cheapest is None:
        return None, "no prices on one of the books"
    return None, f"cheapest pair costs {cheapest * 100:.1f}¢ after fees"


# -- venues: where orders go ------------------------------------------------------------
class Venue:
    name = ""

    def buy(self, ref: str, side: str, limit: float, qty: float, market: Any = None) -> LegFill:
        raise NotImplementedError

    def sell(self, ref: str, side: str, floor: float, qty: float, market: Any = None) -> LegFill:
        raise NotImplementedError

    def bid(self, ref: str, side: str, market: Any = None) -> float | None:
        raise NotImplementedError


class SimVenue(Venue):
    """Dry run: an order fills only as far as a fresh read of the book, taken
    after the decision, still allows: the misses are real, the money isn't."""

    def __init__(self, name: str, read: Callable[[str, Any], Book | None], fee: Callable[[float, float], float],
                 clock_fn=time.time) -> None:
        self.name = name
        self._read = read
        self._fee = fee
        self._now = clock_fn

    def _book(self, ref: str, market: Any) -> Book | None:
        try:
            return self._read(ref, market)
        except (HttpError, OSError, ValueError):
            return None

    def buy(self, ref: str, side: str, limit: float, qty: float, market: Any = None) -> LegFill:
        t0 = self._now()
        b = self._book(ref, market)
        ms = (self._now() - t0) * 1000
        if b is None:
            return LegFill(0.0, None, 0.0, note="simulated: book unreadable", ms=ms)
        ask, size = b.ask(side)
        if ask is None or ask > limit + 1e-9:
            return LegFill(0.0, None, 0.0, note=f"simulated miss: ask {ask} above {limit}", ms=ms)
        got = min(qty, size)
        return LegFill(got, ask, self._fee(got, ask) if got else 0.0, note="simulated fill", ms=ms)

    def sell(self, ref: str, side: str, floor: float, qty: float, market: Any = None) -> LegFill:
        b = self._book(ref, market)
        if b is None:
            return LegFill(0.0, None, 0.0, note="simulated: book unreadable")
        bid, size = b.bid(side)
        if bid is None or bid < floor - 1e-9:
            return LegFill(0.0, None, 0.0, note=f"simulated: bid {bid} below {floor}")
        got = min(qty, size)
        return LegFill(got, bid, self._fee(got, bid) if got else 0.0, note="simulated sale")

    def bid(self, ref: str, side: str, market: Any = None) -> float | None:
        b = self._book(ref, market)
        return None if b is None else b.bid(side)[0]


class PMLiveVenue(Venue):
    """Real Polymarket US orders, through the bot's own checked executor."""
    name = "pm"

    def __init__(self, exchange: Exchange, gateway: Gateway, clock_fn=time.time) -> None:
        self.ex = exchange
        self.gw = gateway
        self.exec = LiveExecutor(exchange, poll_seconds=0.1, poll_limit=40)  # change 6: read back fast
        self._now = clock_fn
        self._touched: set[str] = set()

    def buy(self, ref: str, side: str, limit: float, qty: float, market: Market | None = None) -> LegFill:
        t0 = self._now()
        d = Decision(action="buy", reason="strategy 24", side=side, price=limit, limit=limit,
                     yes_price=limit if side == "Up" else round(1.0 - limit, 6),
                     book_side="BID" if side == "Up" else "ASK",
                     yes_limit=limit if side == "Up" else None)
        prior_qty = prior_cost = 0.0
        if ref in self._touched:
            # A second buy in the same market (the retry): the checks must
            # look at this order's part of the position only.
            try:
                pos = self.ex.position(ref)
            except HttpError as exc:
                raise SafetyStop(f"couldn't read the Polymarket US position before a retry: {exc}") from exc
            prior_qty, prior_cost = abs(position_qty(pos)), (position_cost(pos) or 0.0)
        self._touched.add(ref)
        f = self.exec.buy(d, market, qty, f"xpair-{ref}-{side}-{int(t0 * 1000)}",
                          prior_qty=prior_qty, prior_cost=prior_cost)
        return LegFill(f.filled, f.avg_price, f.fee_usd, f.order_id or "", f.note,
                       (self._now() - t0) * 1000)

    def sell(self, ref: str, side: str, floor: float, qty: float, market: Market | None = None) -> LegFill:
        t0 = self._now()
        tick = market.tick if market is not None else 0.01
        try:
            before = position_qty(self.ex.position(ref))
            created = (self.ex.create_sell_yes_ioc(ref, floor, qty, tick=tick) if side == "Up"
                       else self.ex.create_sell_no_ioc(ref, floor, qty, tick=tick))
        except HttpError as exc:
            if exc.status is not None and 400 <= exc.status < 500 and exc.status != 429:
                return LegFill(0.0, None, 0.0, note=f"sale refused: {exc}", ms=(self._now() - t0) * 1000)
            raise SafetyStop(f"Polymarket US sale of {side} in {ref} not confirmed: {exc}") from exc
        oid = str(created.get("id") or "")
        order = self.exec._wait_final(oid) if oid else {}
        try:
            after = position_qty(self.ex.position(ref))
        except HttpError as exc:
            raise SafetyStop(f"couldn't read the Polymarket US position after a sale: {exc}") from exc
        sold = round(abs(before) - abs(after), 6)
        if sold < -1e-9 or (side == "Up" and after < -1e-9) or (side == "Down" and after > 1e-9):
            raise SafetyStop(f"after selling {side} in {ref} the position went {before:+g} -> {after:+g}")
        _, avg, fee = order_fill(order) if order else (0.0, None, 0.0)
        price = None
        if sold > 0:
            # v1 prices are on the Yes book; a No sale's average may be either form.
            price = avg if side == "Up" else (None if avg is None else (round(1.0 - avg, 6)
                                                                         if avg <= 1.0 - floor + 1e-9 else avg))
            if price is None or price < floor - 0.005:
                price = floor  # the order couldn't fill below its floor
        return LegFill(max(0.0, sold), price, fee if sold > 0 else 0.0, oid,
                       "" if sold > 0 else "nothing bought it at that price", (self._now() - t0) * 1000)

    def bid(self, ref: str, side: str, market: Any = None) -> float | None:
        q = self.gw.quote(ref)
        if q is None:
            return None
        return q.yes_bid if side == "Up" else (None if q.yes_ask is None else round(1.0 - q.yes_ask, 4))


class KalshiLiveVenue(Venue):
    """Real Kalshi orders. The immediate-or-cancel reply says what filled
    (change 6); the account's position must then agree."""
    name = "kalshi"

    def __init__(self, exchange: KalshiExchange, public: PublicKalshi, fee_rate: float,
                 clock_fn=time.time, sleep=time.sleep) -> None:
        self.ex = exchange
        self.pub = public
        self.fee_rate = fee_rate
        self._now = clock_fn
        self._sleep = sleep
        self._known: dict[str, float] = {}   # position after this venue's last confirmed order

    def _confirm(self, ticker: str, why: str, before: float) -> LegFill:
        self._sleep(1.0)
        try:
            now_qty, _ = self.ex.position(ticker)
        except HttpError as exc:
            raise SafetyStop(f"Kalshi: {why}; and the position couldn't be read: {exc}") from exc
        if abs(now_qty - before) < 1e-9:
            return LegFill(0.0, None, 0.0, note=f"{why}; the position didn't change, so nothing filled")
        raise SafetyStop(f"Kalshi: {why}; the position in {ticker} is now {now_qty:+g}. "
                         "Check the Kalshi app before resuming.")

    def buy(self, ref: str, side: str, limit: float, qty: float, market: Any = None) -> LegFill:
        t0 = self._now()
        yes_price = limit if side == "Up" else round(1.0 - limit, 4)
        try:
            reply = self.ex.order_ioc(ref, "bid" if side == "Up" else "ask", yes_price, qty)
        except HttpError as exc:
            if exc.status is not None and 400 <= exc.status < 500 and exc.status != 429:
                return LegFill(0.0, None, 0.0, note=f"Kalshi refused the order: {exc}",
                               ms=(self._now() - t0) * 1000)
            return self._confirm(ref, f"order not confirmed: {exc}", self._known.get(ref, 0.0))
        ms = (self._now() - t0) * 1000
        filled, avg_yes, fee_each, oid = ioc_result(reply)
        if filled <= 0:
            return LegFill(0.0, None, 0.0, oid, "nothing available at that price", ms)
        price = None if avg_yes is None else (avg_yes if side == "Up" else round(1.0 - avg_yes, 6))
        # Trust the account: right side, and no more than the limit a contract.
        try:
            pos, exposure = self.ex.position(ref)
        except HttpError as exc:
            raise SafetyStop(f"couldn't read the Kalshi position after a fill: {exc}") from exc
        self._known[ref] = pos
        if (side == "Up" and pos <= 0) or (side == "Down" and pos >= 0):
            raise SafetyStop(f"after buying {side} on Kalshi, the position in {ref} is {pos:+g}, the wrong side")
        if exposure is not None and abs(pos) > 0:
            per = exposure / abs(pos)
            if per > limit + 0.02:  # exposure may or may not include the fee
                raise SafetyStop(f"Kalshi: paid {per:.4f} a {side} contract, above the {limit:.2f} limit "
                                 f"(order {oid})")
            if price is None or price > limit + 1e-9:
                price = round(min(per, limit), 6)
        if price is None or price > limit + 1e-9:
            raise SafetyStop(f"Kalshi order {oid} filled {filled:g} {side} at a price that couldn't be "
                             f"checked against the {limit:.2f} limit")
        fee = round(fee_each * filled, 4) if fee_each is not None else k_fee_usd(filled, price, self.fee_rate)
        return LegFill(filled, price, fee, oid, "", ms)

    def sell(self, ref: str, side: str, floor: float, qty: float, market: Any = None) -> LegFill:
        t0 = self._now()
        yes_price = floor if side == "Up" else round(1.0 - floor, 4)
        try:
            before, _ = self.ex.position(ref)
            reply = self.ex.order_ioc(ref, "ask" if side == "Up" else "bid", yes_price, qty, reduce_only=True)
        except HttpError as exc:
            if exc.status is not None and 400 <= exc.status < 500 and exc.status != 429:
                return LegFill(0.0, None, 0.0, note=f"Kalshi refused the sale: {exc}",
                               ms=(self._now() - t0) * 1000)
            raise SafetyStop(f"Kalshi sale of {side} in {ref} not confirmed: {exc}") from exc
        filled, avg_yes, fee_each, oid = ioc_result(reply)
        ms = (self._now() - t0) * 1000
        if filled <= 0:
            return LegFill(0.0, None, 0.0, oid, "nothing bought it at that price", ms)
        try:
            after, _ = self.ex.position(ref)
        except HttpError as exc:
            raise SafetyStop(f"couldn't read the Kalshi position after a sale: {exc}") from exc
        self._known[ref] = after
        if abs(after) > abs(before) + 1e-9 or (before > 0 > after) or (before < 0 < after):
            raise SafetyStop(f"after selling {side} on Kalshi the position went {before:+g} -> {after:+g}")
        price = None if avg_yes is None else (avg_yes if side == "Up" else round(1.0 - avg_yes, 6))
        if price is None or price < floor - 1e-9:
            price = floor
        fee = round(fee_each * filled, 4) if fee_each is not None else k_fee_usd(filled, price, self.fee_rate)
        return LegFill(filled, price, fee, oid, "", ms)

    def bid(self, ref: str, side: str, market: Any = None) -> float | None:
        b = self.pub.book(ref)
        return None if b is None else b.bid(side)[0]


# -- storage ---------------------------------------------------------------------------
class Store:
    def __init__(self, ledger) -> None:
        self.ledger = ledger
        with ledger._db() as db:  # noqa: SLF001 - same database file, own tables
            db.executescript(SCHEMA)

    def _q(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        with self.ledger._db() as db:  # noqa: SLF001
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    def pair_for(self, mode: str, start: int) -> dict[str, Any] | None:
        rows = self._q("SELECT * FROM xpair_pairs WHERE mode = ? AND window_start = ?", (mode, start))
        return rows[0] if rows else None

    def new_pair(self, **row: Any) -> int:
        cols = tuple(row)
        with self.ledger._db() as db:  # noqa: SLF001
            cur = db.execute(f"INSERT INTO xpair_pairs({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                             tuple(row.values()))
            return int(cur.lastrowid)

    _PAIR_COLS = frozenset({"status", "note", "send_ms", "pm_outcome", "k_outcome", "pnl_usd"})

    def update_pair(self, pid: int, **changes: Any) -> None:
        bad = set(changes) - self._PAIR_COLS
        if bad:
            raise ValueError(f"not an xpair column: {sorted(bad)}")
        with self.ledger._db() as db:  # noqa: SLF001
            db.execute(f"UPDATE xpair_pairs SET {', '.join(f'{k} = ?' for k in changes)} WHERE id = ?",
                       (*changes.values(), pid))

    def add_leg(self, pair_id: int, venue: str, side: str, action: str, try_no: int, wanted: float,
                limit: float | None, f: LegFill, ts: float) -> None:
        with self.ledger._db() as db:  # noqa: SLF001
            db.execute("INSERT INTO xpair_legs(pair_id, venue, side, action, try_no, wanted, filled, price, "
                       "limit_price, fee_usd, order_id, ts, ms, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (pair_id, venue, side, action, try_no, wanted, f.filled, f.price, limit,
                        round(f.fee, 4), f.order_id, ts, round(f.ms, 1), f.note))

    def legs(self, pair_id: int) -> list[dict[str, Any]]:
        return self._q("SELECT * FROM xpair_legs WHERE pair_id = ? ORDER BY id", (pair_id,))

    def unsettled(self, before: float) -> list[dict[str, Any]]:
        return self._q("SELECT * FROM xpair_pairs WHERE pnl_usd IS NULL AND window_end < ? "
                       "AND status NOT IN ('sending', 'uncertain')", (before,))

    def pairs(self, mode: str, since: float = 0.0) -> list[dict[str, Any]]:
        return self._q("SELECT * FROM xpair_pairs WHERE mode = ? AND opened_ts >= ? ORDER BY id", (mode, since))

    def stuck(self) -> list[dict[str, Any]]:
        return self._q("SELECT * FROM xpair_pairs WHERE mode = 'live' AND status = 'sending'")


def pair_pnl(pair: dict[str, Any], legs: list[dict[str, Any]], pm_outcome: str | None,
             k_outcome: str | None) -> float | None:
    """Money in and out of every leg, plus $1 a contract still held on the side that won."""
    cash, held = 0.0, {}
    for lg in legs:
        q = float(lg["filled"] or 0.0)
        if q <= 0:
            continue
        px = float(lg["price"] or 0.0)
        cash -= float(lg["fee_usd"] or 0.0)
        key = (lg["venue"], lg["side"])
        if lg["action"] == "buy":
            cash -= q * px
            held[key] = held.get(key, 0.0) + q
        else:
            cash += q * px
            held[key] = held.get(key, 0.0) - q
    for (venue, side), q in held.items():
        if q <= 1e-9:
            continue
        outcome = pm_outcome if venue == "pm" else k_outcome
        if outcome is None:
            return None
        cash += q if outcome == side else 0.0
    return round(cash, 4)


# -- the trader -------------------------------------------------------------------------
@dataclass
class Live:
    pm: PMLiveVenue
    kalshi: KalshiLiveVenue
    kalshi_ex: KalshiExchange


class XPairTrader:
    def __init__(self, settings, ledger, *, bot=None, http: Client | None = None, clock_fn=time.time,
                 gateway: Gateway | None = None, public: PublicKalshi | None = None,
                 live: Live | None = None, sleep=time.sleep) -> None:
        self.s = settings
        self.ledger = ledger
        self.bot = bot
        self.store = Store(ledger)
        self._now = clock_fn
        self._sleep = sleep
        self.http = http or Client(timeout=3.0, retries=0)
        self.gw = gateway or Gateway(self.http, "15m", W15, clock_fn=clock_fn)
        self.pub = public or PublicKalshi(self.http, clock_fn=clock_fn)
        self.live = live
        self.live_allowed = False
        self._settle_at = -1e18
        self._market: Market | None = None
        self.view: dict[str, Any] | None = None
        # A cheap pair being watched: (window, Polymarket US side, Kalshi side), seen since.
        self._hold: tuple[tuple[int, str, str], float] | None = None
        self._hold_passed = False
        self.status: dict[str, Any] = {"mode": settings.xpair, "running": False, "last": None,
                                       "last_ts": None, "error": None, "live_check": None}
        pm_read = lambda ref, market: self._pm_book(ref)  # noqa: E731
        k_read = lambda ref, market: self.pub.book(ref)  # noqa: E731
        self.sim_pm = SimVenue("pm", pm_read, lambda q, p: fees.taker_fee_usd(q, p, self._pm_rate()), clock_fn)
        self.sim_k = SimVenue("kalshi", k_read, lambda q, p: k_fee_usd(q, p, self.s.kalshi_fee_rate), clock_fn)

    # -- mode --------------------------------------------------------------------------
    def armed(self) -> bool:
        return bool(self.ledger.get(ARMED_KEY))

    def mode(self) -> str:
        if self.s.xpair == "off":
            return "off"
        if (self.s.xpair == "live" and self.live is not None and self.live_allowed and self.armed()
                and self.bot is not None and self.bot.effective_mode() == "live"
                and not self.s.xpair_clash):
            return "live"
        return "dry_run"

    def mode_text(self) -> str:
        m = self.mode()
        if m == "off":
            return "Off (PMUS_XPAIR=off)"
        if m == "live":
            return "LIVE: real orders on Polymarket US and Kalshi"
        if self.s.xpair != "live":
            return "Dry run: real order books, simulated orders"
        if self.s.xpair_clash:
            return ("Dry run (the main bot trades 15-minute windows too; set PMUS_MAIN_TRADES=off or "
                    "PMUS_TIMEFRAME=5m for strategy 24 live)")
        if self.live is None:
            return "Dry run (no working Kalshi key, or PMUS_MODE isn't live)"
        if not self.live_allowed:
            return f"Dry run (Kalshi start check failed: {self.status.get('live_check')})"
        if not self.armed():
            return "Dry run (run 'arm-xpair' to allow real strategy 24 orders)"
        return "Dry run (the main bot isn't live and armed)"

    def startup(self) -> None:
        for p in self.store.stuck():
            self.store.update_pair(p["id"], status="uncertain", note=(p.get("note") or "") +
                                   " | the app stopped while placing this pair")
            self._halt("A strategy 24 pair was being placed when the app stopped. Check Polymarket US and "
                       "Kalshi for that window, then resume.")
        if self.live is None:
            return
        try:
            bal = self.live.kalshi_ex.balance_usd()
            server = self.live.kalshi_ex.last_server_time
            skew = self._now() - server if server else 0.0
            if abs(skew) > 15:
                raise HttpError(f"this PC's clock is {skew:+.0f}s off Kalshi's")
            self.live_allowed = True
            self.status["live_check"] = f"Kalshi balance ${bal:.2f}" if bal is not None else "ok"
        except HttpError as exc:
            self.status["live_check"] = str(exc)[:160]
            self.ledger.event("xpair", f"Strategy 24 live start refused: {exc}", level="error")

    # -- helpers -------------------------------------------------------------------------
    def _pm_rate(self) -> float:
        """Plan with the main bot's rule: the higher of the API rate and the
        market's published coefficient (0.11) until a fill shows the API rate."""
        m = self._market
        if self.bot is not None:
            try:
                return float(self.bot.fee_rate_for(m))
            except Exception:  # noqa: BLE001
                pass
        coef = getattr(m, "fee_coef", None) or 0.0
        return max(float(self.s.fee_rate), coef if coef < 0.5 else 0.0)

    def _pm_book(self, slug: str) -> Book | None:
        q = self.gw.book_quote(slug)
        return None if q is None else pm_book(q, slug)

    def _halt(self, why: str) -> None:
        if self.bot is not None:
            self.bot.risk.halt(why)
        else:
            self.ledger.event("xpair", f"Halt: {why}", level="error")
        self.status["error"] = why

    def _halted(self) -> str | None:
        return self.bot.risk.halted() if self.bot is not None else None

    def _skip(self, why: str) -> None:
        self.status["last"] = why
        self.status["last_ts"] = self._now()

    def _today(self, mode: str) -> tuple[int, float]:
        start = clock.next_utc_midnight(self._now()) - 86_400.0
        rows = self.store.pairs(mode, start)
        return len(rows), sum(float(r["pnl_usd"] or 0.0) for r in rows if r["pnl_usd"] is not None)

    # -- the pair must hold ----------------------------------------------------------------
    def hold_counts(self) -> dict[str, int]:
        return {"seen": 0, "gone": 0, "held": 0, **(self.ledger.get(HOLD_KEY) or {})}

    def _count_hold(self, name: str) -> None:
        counts = self.hold_counts()
        counts[name] += 1
        self.ledger.set(HOLD_KEY, counts)

    def _has_held(self, plan: Plan, start: int, pm: Book, kb: Book,
                  before: tuple[tuple[int, str, str], float] | None) -> bool:
        """True once this pair has been cheap on every check for long enough."""
        need = float(self.s.xpair_hold_seconds)
        if need <= 0:
            return True
        key = (start, plan.pm_side, plan.k_side)
        if before is None or before[0] != key:
            self._count_hold("seen")
            self._hold = (key, max(pm.read_at, kb.read_at))
        else:
            self._hold = before
        # From the newest price of the first check to the oldest of this one.
        held = min(pm.read_at, kb.read_at) - self._hold[1]
        if held >= need - 1e-9:
            return True
        self._skip(f"pair at {plan.cost * 100:.1f}¢: waiting to see if the price holds "
                   f"({max(0.0, held):.1f} of {need:g} s)")
        return False

    # -- one cycle -----------------------------------------------------------------------
    def cycle(self) -> None:
        before, self._hold, self._hold_passed = self._hold, None, False
        try:
            self._cycle(before)
        finally:
            # Any check that doesn't confirm the pair (too dear, too thin, a
            # failed read, the other pair instead) ends the wait.
            if before is not None and not self._hold_passed and (self._hold is None or self._hold[0] != before[0]):
                self._count_hold("gone")

    def _cycle(self, before: tuple[tuple[int, str, str], float] | None) -> None:
        now = self._now()
        if now - self._settle_at >= 30:
            self._settle_at = now
            self.settle_due()
        mode = self.mode()
        if mode == "off":
            return
        start = clock.window_start(now, W15)
        end = start + W15
        # Both books are read every cycle, traded or not, so the Pairs tab
        # shows the two exchanges side by side all window long.
        try:
            market = self.gw.market(start)
            if market is None or not market.open or market.price_to_beat is None:
                self.view = None
                return self._skip("Polymarket US 15m market not open yet")
            self._market = market
            ticker = self.pub.ticker_for_close(end)
            if not ticker:
                self.view = None
                return self._skip("no Kalshi market for this window")
            pm = self._pm_book(market.slug)
            kb = self.pub.book(ticker)
        except (HttpError, OSError, ValueError) as exc:
            self.status["error"] = str(exc)[:160]
            return self._skip("couldn't read a book")
        now = self._now()
        tau = end - now
        self._update_view(start, end, market.slug, ticker, pm, kb)
        if tau < max(60.0, self.s.min_seconds_left):
            return self._skip("too close to the end of the window")
        if self.store.pair_for(mode, start) is not None:
            return self._skip("already traded this window")
        halted = self._halted()
        if halted and mode == "live":
            return self._skip(f"halted: {halted}")
        if mode == "live":
            seen = int(self.ledger.get("xpair_one_sided_seen") or 0)   # pairs before the last stop don't count
            last = self.store._q("SELECT id, status FROM xpair_pairs WHERE mode = 'live' AND id > ? "  # noqa: SLF001
                                 "ORDER BY id DESC LIMIT ?", (seen, ONE_SIDED_STOP))
            if len(last) == ONE_SIDED_STOP and all(r["status"] in ("unwound", "held_one") for r in last):
                self.ledger.set("xpair_one_sided_seen", max(r["id"] for r in last))
                self._halt(f"Strategy 24: only one side filled on the last {ONE_SIDED_STOP} real pairs, so each "
                           "one cost fees for nothing. Check the Pairs tab for why the other side missed; "
                           "resume when it's fixed (or set PMUS_XPAIR=dry_run).")
                return self._skip("halted: one side only, several pairs in a row")
        count, pnl = self._today(mode)
        if count >= self.s.xpair_max_pairs_per_day:
            return self._skip("today's pair limit reached")
        if mode == "live" and pnl <= -self.s.xpair_daily_loss_usd:
            return self._skip(f"today's strategy 24 loss limit reached ({pnl:+.2f})")
        if mode == "live" and any(t["mode"] == "live" and t["market_slug"] == market.slug
                                  for t in self.ledger.open_trades()):
            # Left from before the main strategy was turned off: the
            # position checks couldn't tell the two apart.
            return self._skip("the main bot still has a real trade in this market")
        if pm is None or kb is None or now - pm.read_at > FRESH_SECONDS or now - kb.read_at > FRESH_SECONDS:
            return self._skip("no fresh prices on both exchanges")
        qty = float(self.s.xpair_contracts)
        plan, why = plan_pair(pm, kb, qty, pm_rate=self._pm_rate(), k_rate=self.s.kalshi_fee_rate,
                              min_profit=self.s.xpair_min_profit, min_depth=self.s.xpair_min_depth)
        if plan is None:
            return self._skip(why)
        if qty * (plan.pm_price + plan.k_limit) > self.s.xpair_max_pair_usd + 1e-9:
            qty = float(int(self.s.xpair_max_pair_usd / (plan.pm_price + plan.k_limit)))
            if qty < 1:
                return self._skip("a pair costs more than PMUS_XPAIR_MAX_PAIR_USD")
            plan, why = plan_pair(pm, kb, qty, pm_rate=self._pm_rate(), k_rate=self.s.kalshi_fee_rate,
                                  min_profit=self.s.xpair_min_profit, min_depth=self.s.xpair_min_depth)
            if plan is None:
                return self._skip(why)
        if not self._has_held(plan, start, pm, kb, before):
            return
        self._hold, self._hold_passed = None, True
        if self.s.xpair_hold_seconds > 0:
            self._count_hold("held")
        if mode == "live" and not self._funds_ok(plan):
            return self._skip("not enough buying power on one of the exchanges")
        self.place(plan, mode, market, ticker, start)

    def _funds_ok(self, plan: Plan) -> bool:
        need_pm = plan.qty * plan.pm_limit * 1.2 + self.s.min_cash_reserve_usd
        bal = getattr(self.bot, "balance", None) or {}
        bp = bal.get("buying_power_usd") if isinstance(bal, dict) else None
        if bp is None or float(bp) < need_pm:
            return False
        try:
            k = self.live.kalshi_ex.balance_usd()
        except HttpError:
            return False
        return k is not None and k >= plan.qty * plan.k_limit * 1.2

    # -- placing a pair ------------------------------------------------------------------
    def place(self, plan: Plan, mode: str, market: Market, ticker: str, start: int) -> dict[str, Any]:
        pmv, kv = (self.live.pm, self.live.kalshi) if mode == "live" else (self.sim_pm, self.sim_k)
        t0 = self._now()
        pid = self.store.new_pair(
            mode=mode, window_start=start, window_end=start + W15, pm_slug=market.slug, k_ticker=ticker,
            pm_side=plan.pm_side, k_side=plan.k_side, qty=plan.qty, pm_quote=plan.pm_price,
            k_quote=plan.k_price, pm_limit=plan.pm_limit, k_limit=plan.k_limit, pm_depth=plan.pm_depth,
            k_depth=plan.k_depth, plan_cost=plan.cost, order_style=self.s.xpair_order, status="sending",
            opened_ts=t0)
        legs = {"pm": [], "kalshi": []}

        def record(venue: str, side: str, action: str, try_no: int, wanted: float, limit, f: LegFill) -> LegFill:
            self.store.add_leg(pid, venue, side, action, try_no, wanted, limit, f, self._now())
            legs[venue].append((action, f))
            return f

        try:
            pm_f, k_f, k_limit = self._send_both(plan, pmv, kv, market, ticker)
            # Record whatever did fill before acting on a failure of the other side.
            for venue, side, limit, res in (("pm", plan.pm_side, plan.pm_limit, pm_f),
                                            ("kalshi", plan.k_side, k_limit, k_f)):
                if isinstance(res, LegFill):
                    record(venue, side, "buy", 1, plan.qty, limit, res)
            for res in (pm_f, k_f):
                if isinstance(res, BaseException):
                    raise res if isinstance(res, SafetyStop) else SafetyStop(str(res))
            k_fill = k_f
            send_ms = (self._now() - t0) * 1000
            got_pm, got_k = pm_f.filled, k_fill.filled
            note = []
            # Change 5: one side short -> try it once more at the leftover-profit price, then sell the extra.
            if got_pm > got_k + 1e-9 and pm_f.price is not None:
                missing = round(got_pm - got_k, 6)
                cap = k_cap(pm_unit_cost(pm_f.price, plan.qty, self._pm_rate()), plan.qty,
                            self.s.kalshi_fee_rate, self.s.xpair_min_profit)
                if cap is not None and self._now() - t0 < self.s.xpair_unwind_seconds:
                    f = record("kalshi", plan.k_side, "buy", 2, missing, cap,
                               kv.buy(ticker, plan.k_side, cap, missing))
                    got_k += f.filled
                    note.append(f"Kalshi retry at {cap:.2f}: {f.filled:g}")
            elif got_k > got_pm + 1e-9 and k_fill.price is not None:
                missing = round(got_k - got_pm, 6)
                cap = self._pm_cap(k_fill.price, plan.qty)
                if cap is not None and self._now() - t0 < self.s.xpair_unwind_seconds:
                    f = record("pm", plan.pm_side, "buy", 2, missing, cap,
                               pmv.buy(market.slug, plan.pm_side, cap, missing, market))
                    got_pm += f.filled
                    note.append(f"Polymarket US retry at {cap:.2f}: {f.filled:g}")
            status = "both" if got_pm > 0 and abs(got_pm - got_k) < 1e-9 else ("missed" if got_pm + got_k == 0
                                                                               else "one_side")
            if status == "one_side":
                venue, side, extra, ref, v = (("pm", plan.pm_side, got_pm - got_k, market.slug, pmv)
                                              if got_pm > got_k else
                                              ("kalshi", plan.k_side, got_k - got_pm, ticker, kv))
                left = self._unwind(v, venue, side, ref, round(extra, 6), market, t0, record)
                status = "unwound" if left <= 1e-9 else "held_one"
                note.append("sold the extra side" if left <= 1e-9 else
                            f"couldn't sell {left:g} {side} on {'Polymarket US' if venue == 'pm' else 'Kalshi'}; "
                            "held to the end")
                if left > 1e-9 and mode == "live":
                    self.ledger.event("xpair", f"Strategy 24 holds {left:g} {side} unpaired in {ref}",
                                      level="warning")
            self.store.update_pair(pid, status=status, send_ms=round(send_ms, 1), note="; ".join(note))
            self._skip(f"pair sent: {status}")
            if mode == "live":
                self.ledger.event("xpair", f"Strategy 24 pair {plan.pm_side} PM US {plan.pm_price:.2f} + "
                                  f"{plan.k_side} Kalshi {plan.k_price:.2f}: {status}", level="warning")
            return {"id": pid, "status": status}
        except SafetyStop as exc:
            self.store.update_pair(pid, status="uncertain", note=str(exc)[:300])
            self._halt(f"Strategy 24: {exc}")
            return {"id": pid, "status": "uncertain"}
        except Exception as exc:  # noqa: BLE001 - an unknown failure mid-pair is never ignored
            self.store.update_pair(pid, status="uncertain", note=f"error: {exc}"[:300])
            if mode == "live":
                self._halt(f"Strategy 24 failed mid-pair ({exc}). Check Polymarket US and Kalshi, then resume.")
            log.exception("xpair place")
            return {"id": pid, "status": "uncertain"}

    def _pm_cap(self, k_price: float, qty: float, tick: float = 0.01) -> float | None:
        budget = 1.0 - self.s.xpair_min_profit - k_unit_cost(k_price, qty, self.s.kalshi_fee_rate)
        best = None
        for k in range(1, 100):
            p = round(k * tick, 4)
            if pm_unit_cost(p, qty, self._pm_rate()) <= budget + 1e-9:
                best = p
            else:
                break
        return best

    def _send_both(self, plan: Plan, pmv: Venue, kv: Venue, market: Market, ticker: str):
        """Changes 1-3. Returns (Polymarket US result, Kalshi result, the Kalshi
        limit used); a result is a LegFill, or the exception that order raised."""
        if self.s.xpair_order == "pm_first":
            pm_f = pmv.buy(market.slug, plan.pm_side, plan.pm_limit, plan.qty, market)
            if pm_f.filled <= 0 or pm_f.price is None:
                return pm_f, LegFill(0.0, None, 0.0, note="not sent: Polymarket US missed"), plan.k_limit
            cap = k_cap(pm_unit_cost(pm_f.price, plan.qty, self._pm_rate()), plan.qty,
                        self.s.kalshi_fee_rate, self.s.xpair_min_profit) or plan.k_limit
            try:
                return pm_f, kv.buy(ticker, plan.k_side, cap, pm_f.filled), cap
            except Exception as exc:  # noqa: BLE001 - the Polymarket US fill is recorded first
                return pm_f, exc, cap
        out: dict[str, Any] = {}

        def run(name: str, fn) -> None:
            try:
                out[name] = fn()
            except BaseException as exc:  # noqa: BLE001 - carried back to this thread
                out[name] = exc

        threads = [threading.Thread(target=run, args=("pm", lambda: pmv.buy(market.slug, plan.pm_side,
                                                                              plan.pm_limit, plan.qty, market))),
                   threading.Thread(target=run, args=("k", lambda: kv.buy(ticker, plan.k_side, plan.k_limit,
                                                                            plan.qty)))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        for name in ("pm", "k"):
            if name not in out:
                out[name] = SafetyStop(f"the {'Polymarket US' if name == 'pm' else 'Kalshi'} order never answered")
        return out["pm"], out["k"], plan.k_limit

    def _unwind(self, v: Venue, venue: str, side: str, ref: str, qty: float, market: Market, t0: float,
                record) -> float:
        """Change 5: sell what has no partner, within xpair_unwind_seconds, at no
        less than the bid minus the slip. Returns what's still held."""
        left = qty
        tries = 0
        while left > 1e-9 and tries < 3:
            tries += 1
            try:
                bid = v.bid(ref, side, market)
            except (HttpError, OSError, ValueError):
                bid = None
            if bid is None or bid <= 0.01:
                break
            floor = max(0.01, round(math.floor((bid - self.s.xpair_unwind_slip) * 100 + 1e-9) / 100, 2))
            f = record(venue, side, "sell", tries, left, floor, v.sell(ref, side, floor, left, market))
            left = round(left - f.filled, 6)
            if left <= 1e-9 or self._now() - t0 > self.s.xpair_unwind_seconds + 5:
                break
            self._sleep(0.5)
        return max(0.0, left)

    # -- settling ------------------------------------------------------------------------
    def settle_due(self) -> None:
        for p in self.store.unsettled(self._now() - SETTLE_DELAY):
            try:
                legs = self.store.legs(p["id"])
                if not any(float(lg["filled"] or 0) > 0 for lg in legs):
                    self.store.update_pair(p["id"], pnl_usd=0.0)
                    continue
                pm_out = p.get("pm_outcome")
                if pm_out is None:
                    m = self.gw.market(int(p["window_start"]), refresh=True)
                    pm_out = m.outcome if m is not None else None
                k_out = p.get("k_outcome") or (self.pub.outcome(p["k_ticker"]) if p.get("k_ticker") else None)
                pnl = pair_pnl(p, legs, pm_out, k_out)
                changes: dict[str, Any] = {}
                if pm_out:
                    changes["pm_outcome"] = pm_out
                if k_out:
                    changes["k_outcome"] = k_out
                if pnl is not None:
                    changes["pnl_usd"] = pnl
                if changes:
                    self.store.update_pair(p["id"], **changes)
            except (HttpError, OSError, ValueError) as exc:
                self.status["error"] = f"settle: {exc}"[:160]

    # -- for the status page -------------------------------------------------------------
    def _update_view(self, start: int, end: int, slug: str, ticker: str, pm: Book | None,
                     kb: Book | None) -> None:
        """What the Pairs tab shows live: both books and what each pair costs now."""
        qty = float(self.s.xpair_contracts)

        def side(b: Book | None) -> dict[str, Any] | None:
            if b is None:
                return None
            return {"up_ask": b.up_ask, "up_qty": b.up_ask_qty, "down_ask": b.down_ask,
                    "down_qty": b.down_ask_qty, "age_s": round(max(0.0, self._now() - b.read_at), 1)}

        combos = []
        if pm is not None and kb is not None:
            need = max(self.s.xpair_min_depth, qty)
            for pm_side, k_side in (("Up", "Down"), ("Down", "Up")):
                pa, pq = pm.ask(pm_side)
                ka, kq = kb.ask(k_side)
                if pa is None or ka is None:
                    combos.append({"pm_side": pm_side, "k_side": k_side, "cost": None})
                    continue
                cost = pm_unit_cost(pa, qty, self._pm_rate()) + k_unit_cost(ka, qty, self.s.kalshi_fee_rate)
                combos.append({"pm_side": pm_side, "k_side": k_side, "pm_ask": pa, "k_ask": ka,
                               "cost": round(cost, 4), "profit": round(1.0 - cost, 4),
                               "deep_enough": pq >= need and kq >= need,
                               "clears": cost <= 1.0 - self.s.xpair_min_profit + 1e-9})
        self.view = {"window_start": start, "window_end": end, "pm_slug": slug, "k_ticker": ticker,
                     "pm": side(pm), "kalshi": side(kb), "pairs": combos, "read_at": self._now(),
                     "min_profit": self.s.xpair_min_profit, "qty": qty}

    def recent(self, n: int = 25) -> list[dict[str, Any]]:
        """The newest pairs, real and dry run, each with every order on both exchanges."""
        rows = self.store._q("SELECT * FROM xpair_pairs ORDER BY id DESC LIMIT ?", (n,))  # noqa: SLF001
        out = []
        for r in rows:
            legs = [{k: lg[k] for k in ("venue", "side", "action", "try_no", "wanted", "filled", "price",
                                        "limit_price", "fee_usd", "note")} for lg in self.store.legs(r["id"])]
            paid = sum(float(lg["filled"]) * float(lg["price"] or 0) + float(lg["fee_usd"] or 0)
                       for lg in legs if lg["action"] == "buy" and float(lg["filled"]) > 0)
            out.append({k: r[k] for k in ("id", "mode", "window_start", "window_end", "pm_side", "k_side", "qty",
                                           "pm_quote", "k_quote", "plan_cost", "status", "note", "opened_ts",
                                           "send_ms", "pm_outcome", "k_outcome", "pnl_usd")} |
                       {"legs": legs, "paid_usd": round(paid, 4)})
        return out

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {"mode": self.mode(), "mode_text": self.mode_text(), "last": self.status.get("last"),
                               "error": self.status.get("error"), "order_style": self.s.xpair_order,
                               "view": self.view, "recent": self.recent(),
                               "hold_seconds": self.s.xpair_hold_seconds, "hold": self.hold_counts()}
        for mode in ("dry_run", "live"):
            rows = self.store.pairs(mode)
            if not rows:
                continue
            by = {}
            for r in rows:
                by[r["status"]] = by.get(r["status"], 0) + 1
            settled = [r for r in rows if r["pnl_usd"] is not None]
            legs = [lg for r in rows for lg in self.store.legs(r["id"]) if lg["action"] == "buy" and lg["try_no"] == 1]
            fill = {}
            for v in ("pm", "kalshi"):
                vs = [lg for lg in legs if lg["venue"] == v]
                fill[v] = (sum(1 for lg in vs if float(lg["filled"]) > 0) / len(vs)) if vs else None
            split = sum(1 for r in settled if r["pm_outcome"] and r["k_outcome"]
                        and r["status"] == "both" and r["pm_side"] != r["k_side"]
                        and ((r["pm_outcome"] == r["pm_side"]) == (r["k_outcome"] == r["k_side"])))
            out[mode] = {"pairs": len(rows), "by_status": by, "settled": len(settled),
                         "pnl_usd": round(sum(float(r["pnl_usd"]) for r in settled), 2),
                         "first_try_fill_rate": fill, "both_or_neither_won": split,
                         "avg_send_ms": round(sum(float(r["send_ms"] or 0) for r in rows) / len(rows), 1)}
        return out

    # -- the loop ------------------------------------------------------------------------
    def run(self, stop: threading.Event | None = None) -> None:
        self.status["running"] = True
        while stop is None or not stop.is_set():
            t0 = time.monotonic()
            try:
                self.cycle()
            except Exception as exc:  # noqa: BLE001 - this thread must keep going
                self.status["error"] = str(exc)[:160]
                log.exception("xpair cycle")
            spent = time.monotonic() - t0
            if self._hold is not None:
                self._sleep(max(0.05, HOLD_LOOP_SECONDS - spent))
            else:
                self._sleep(max(0.2, LOOP_SECONDS - spent))


def pm_book(q: Quote, slug: str) -> Book:
    """A Polymarket US quote as a Book. One Yes contract: Down's ask is 1 - the
    Yes bid (with the bid's size) and Down's bid is 1 - the Yes ask."""
    return Book(
        ref=slug,
        up_ask=q.yes_ask, up_ask_qty=float(q.ask_shares or 0.0),
        down_ask=None if q.yes_bid is None else round(1.0 - q.yes_bid, 4), down_ask_qty=float(q.bid_shares or 0.0),
        up_bid=q.yes_bid, up_bid_qty=float(q.bid_shares or 0.0),
        down_bid=None if q.yes_ask is None else round(1.0 - q.yes_ask, 4), down_bid_qty=float(q.ask_shares or 0.0),
        read_at=q.read_at,
    )


def build_live(settings, ledger, gateway: Gateway, pm_exchange: Exchange | None,
               clock_fn=time.time) -> tuple[Live | None, str | None]:
    """The real-order venues, when everything they need is there."""
    if settings.xpair != "live" or not settings.live:
        return None, None
    if pm_exchange is None:
        return None, "no working Polymarket US key"
    if not settings.has_kalshi_keys:
        return None, "no Kalshi key in secrets.env"
    from pmus.kalshi import KalshiAuthError, KalshiSigner

    try:
        signer = KalshiSigner.from_file(settings.kalshi_key_id, settings.kalshi_key_file, clock_fn)
    except KalshiAuthError as exc:
        return None, str(exc)
    http = Client(timeout=4.0, retries=0)
    kex = KalshiExchange(http, signer)
    pub = PublicKalshi(Client(timeout=3.0, retries=0), clock_fn=clock_fn)
    return Live(PMLiveVenue(pm_exchange, gateway, clock_fn),
                KalshiLiveVenue(kex, pub, settings.kalshi_fee_rate, clock_fn), kex), None


def start(settings, ledger, bot, pm_exchange: Exchange | None) -> XPairTrader | None:
    if settings.xpair == "off":
        return None
    http = Client(timeout=3.0, retries=0)
    gw = Gateway(http, "15m", W15)
    live, problem = build_live(settings, ledger, gw, pm_exchange)
    if problem:
        ledger.event("xpair", f"Strategy 24 stays a dry run: {problem}", level="warning")
    trader = XPairTrader(settings, ledger, bot=bot, http=http, gateway=gw, live=live)
    trader.status["live_problem"] = problem
    trader.startup()
    threading.Thread(target=trader.run, name="xpair", daemon=True).start()
    return trader
