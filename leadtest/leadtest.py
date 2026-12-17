"""Kalshi lead test (the owner asked for it on 2026-12-16). It cannot trade.

The idea: on 15-minute Bitcoin windows Kalshi's price moves first. When Up on
one exchange plus Down on the other costs under $1 after fees, the two disagree,
and Kalshi's side may be the right one. This simulates buying only that side.

The rule is fixed before the test starts:
- One try per window: the first time the pair costs 99 cents or less after both
  fees, with at least 60 s left.
- It waits 0.5 s (a normal order delay), reads Kalshi's order book again, and
  "buys" 4 contracts only if that fresh book has them at no more than 1 cent
  above the price first seen. Otherwise the try is a miss and costs nothing.
- Kalshi's taker fee is included. Results come from Kalshi's own settlement.
- The verdict uses the first 300 settled buys, once. PASS needs a t-score of at
  least 2 and a profit in both halves. Anything else is FAIL.

Public prices only: no keys, no settings file, no account, and only GET requests
to the two hosts in ``HOSTS``. Standard library only; shares no code with the bot.

Run: python leadtest.py    Results page: http://127.0.0.1:7871
"""

from __future__ import annotations

import argparse
import html
import http.client
import json
import math
import sqlite3
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_HALF_EVEN, Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PM_HOST = "gateway.polymarket.us"
K_HOST = "api.elections.kalshi.com"
HOSTS = frozenset({PM_HOST, K_HOST})
PORT = 7871
WINDOW = 900

# The fixed rule. Changing any of these needs a new, empty data folder.
RULE: dict[str, float] = {
    "contracts": 4, "max_pair_cost": 0.99, "order_delay_s": 0.5, "max_slip": 0.01, "min_seconds_left": 60,
    "max_quote_age_s": 2.0, "pm_fee_rate": 0.0695, "kalshi_fee_rate": 0.07, "verdict_at": 300, "min_t": 2.0,
}
LOOP_SECONDS = 1.0
SETTLE_EVERY = 20.0
SETTLE_DELAY = 20.0
GIVE_UP_AFTER = 86400.0   # no result from Kalshi a day later: left out

SCHEMA = """
CREATE TABLE IF NOT EXISTS tries (
  window_start INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL,
  side TEXT NOT NULL,
  seen_ts REAL NOT NULL,
  seconds_left REAL NOT NULL,
  pair_cost REAL NOT NULL,
  pm_ask REAL NOT NULL,
  k_ask REAL NOT NULL,
  state TEXT NOT NULL,       -- pending, filled, missed, interrupted or void
  fresh_ask REAL,
  price REAL,
  fee_usd REAL,
  outcome TEXT,
  pnl_usd REAL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


# -- prices ------------------------------------------------------------------------
class Reader:
    """GET-only JSON reader with one kept-open connection."""

    def __init__(self, host: str) -> None:
        if host not in HOSTS:
            raise ValueError(f"not an allowed host: {host}")
        self.host = host
        self._conn: http.client.HTTPSConnection | None = None

    def get(self, path: str) -> tuple[Any, float]:
        """(answer, when its prices are from). Cached answers are back-dated."""
        for attempt in (0, 1):
            try:
                if self._conn is None:
                    self._conn = http.client.HTTPSConnection(self.host, timeout=4)
                asked = time.time()
                self._conn.request("GET", path, headers={"Accept": "application/json", "User-Agent": "lead-test/1"})
                resp = self._conn.getresponse()
                raw = resp.read()
                if resp.status != 200:
                    raise ValueError(f"HTTP {resp.status} from {self.host}")
                try:
                    age = max(0.0, float(resp.getheader("Age") or 0))
                except ValueError:
                    age = 0.0
                return json.loads(raw), asked - age
            except (OSError, http.client.HTTPException):
                if self._conn is not None:
                    self._conn.close()
                self._conn = None
                if attempt:
                    raise
        raise OSError("unreachable")


@dataclass(frozen=True)
class Book:
    """What can be bought now: (price, size) per side, cheapest first."""
    up: tuple[tuple[float, float], ...]
    down: tuple[tuple[float, float], ...]
    read_at: float

    def asks(self, side: str) -> tuple[tuple[float, float], ...]:
        return self.up if side == "Up" else self.down


def _levels(rows: list[tuple[float, float]], flip: bool) -> tuple[tuple[float, float], ...]:
    out = [(round(1.0 - p, 4) if flip else p, q) for p, q in rows if q > 0]
    return tuple(sorted((p, q) for p, q in out if 0.0 < p < 1.0))


def parse_pm(payload: Any, read_at: float) -> Book:
    data = payload.get("marketData") or {}

    def rows(name: str) -> list[tuple[float, float]]:
        return [(float(x["px"]["value"]), float(x["qty"])) for x in data.get(name) or []]

    if data.get("state") != "MARKET_STATE_OPEN":
        return Book((), (), read_at)
    return Book(_levels(rows("offers"), False), _levels(rows("bids"), True), read_at)


def parse_kalshi(payload: Any, read_at: float) -> Book:
    """Kalshi lists bids only: buying Up takes a No bid, buying Down takes a Yes bid."""
    data = payload["orderbook_fp"]

    def rows(name: str) -> list[tuple[float, float]]:
        return [(float(p), float(q)) for p, q in data.get(name) or []]

    return Book(_levels(rows("no_dollars"), True), _levels(rows("yes_dollars"), True), read_at)


class Feed:
    """The two exchanges' public prices for one 15-minute window."""

    def __init__(self) -> None:
        self._pm, self._k = Reader(PM_HOST), Reader(K_HOST)
        self._pool = ThreadPoolExecutor(max_workers=1)
        self._markets: dict[int, tuple[str, str]] = {}

    def market(self, start: int) -> tuple[str, str] | None:
        if start in self._markets:
            return self._markets[start]
        name = time.strftime("%Y-%m-%d-%H%Mz", time.gmtime(start))
        event, _ = self._pm.get(f"/v1/events/slug/btc-updown-15m-{name}?fresh={int(time.time() * 1000)}")
        found = event["event"]["markets"]
        listed, _ = self._k.get("/trade-api/v2/markets?series_ticker=KXBTC15M&status=open&limit=20")
        for m in listed["markets"]:
            close = datetime.fromisoformat(m["close_time"].replace("Z", "+00:00")).timestamp()
            if int(close) == start + WINDOW and found:
                self._markets = {start: (found[0]["slug"], m["ticker"])}
                return self._markets[start]
        return None

    def kalshi(self, ticker: str) -> Book:
        payload, at = self._k.get(f"/trade-api/v2/markets/{ticker}/orderbook?depth=20")
        return parse_kalshi(payload, at)

    def both(self, slug: str, ticker: str) -> tuple[Book, Book]:
        pm = self._pool.submit(self._pm.get, f"/v1/markets/{slug}/book?fresh={int(time.time() * 1000)}")
        try:
            kb = self.kalshi(ticker)
        finally:
            pm.exception()   # never leave it running on the shared connection
        return parse_pm(*pm.result()), kb

    def result(self, ticker: str) -> str | None:
        payload, _ = self._k.get(f"/trade-api/v2/markets/{ticker}")
        return {"yes": "Up", "no": "Down"}.get(str(payload["market"].get("result") or "").lower())


# -- costs ---------------------------------------------------------------------------
def fee_usd(contracts: float, price: float, rate: float, rounding: str) -> float:
    p = Decimal(str(price))
    return float((Decimal(str(rate)) * Decimal(str(contracts)) * p * (1 - p)).quantize(Decimal("0.01"), rounding))


def kalshi_fee(contracts: float, price: float) -> float:
    return fee_usd(contracts, price, RULE["kalshi_fee_rate"], ROUND_CEILING)


def take(levels: tuple[tuple[float, float], ...], qty: float, limit: float) -> float | None:
    """The average price of buying all of ``qty`` at or under ``limit``, or None."""
    left, paid = qty, 0.0
    for price, size in levels:
        if price > limit + 1e-9:
            break
        n = min(left, size)
        paid += n * price
        left -= n
        if left <= 1e-9:
            return round(paid / qty, 6)
    return None


def find_signal(pm: Book, kb: Book) -> dict[str, Any] | None:
    """The cheaper pair, if it's cheap enough: which Kalshi side to buy."""
    qty, best = RULE["contracts"], None
    for side, other in (("Up", "Down"), ("Down", "Up")):
        if not kb.asks(side) or not pm.asks(other):
            continue
        k, p = kb.asks(side)[0][0], pm.asks(other)[0][0]
        cost = k + p + (kalshi_fee(qty, k) + fee_usd(qty, p, RULE["pm_fee_rate"], ROUND_HALF_EVEN)) / qty
        if best is None or cost < best["pair_cost"]:
            best = {"side": side, "k_ask": k, "pm_ask": p, "pair_cost": round(cost, 6)}
    return best if best is not None and best["pair_cost"] <= RULE["max_pair_cost"] + 1e-9 else None


# -- records --------------------------------------------------------------------------
class Store:
    def __init__(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / "leadtest.db"
        with closing(self._db()) as db, db:
            db.executescript(SCHEMA)
            rule = json.dumps(RULE, sort_keys=True)
            db.execute("INSERT OR IGNORE INTO meta VALUES ('rule', ?)", (rule,))
            saved = db.execute("SELECT value FROM meta WHERE key = 'rule'").fetchone()["value"]
            if saved != rule:
                raise SystemExit("These results were recorded under a different rule. Use a new data folder.")

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def rows(self, where: str = "1=1", args: tuple = ()) -> list[dict[str, Any]]:
        with closing(self._db()) as db:
            return [dict(r) for r in db.execute(f"SELECT * FROM tries WHERE {where} ORDER BY window_start", args)]

    def add(self, **row: Any) -> None:
        with closing(self._db()) as db, db:
            db.execute(f"INSERT INTO tries ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                       tuple(row.values()))

    def change(self, start: int, **row: Any) -> None:
        with closing(self._db()) as db, db:
            db.execute(f"UPDATE tries SET {', '.join(f'{k} = ?' for k in row)} WHERE window_start = ?",
                       (*row.values(), start))


def t_score(pnls: list[float]) -> float | None:
    if len(pnls) < 2:
        return None
    sd = statistics.stdev(pnls)
    return statistics.mean(pnls) / (sd / math.sqrt(len(pnls))) if sd > 0 else None


def verdict(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Scored on the first 300 buys only, so waiting for a lucky stretch can't pass it."""
    need = int(RULE["verdict_at"])
    counted = [r for r in rows if r["state"] == "filled"][:need]
    pnls = [float(r["pnl_usd"]) for r in counted if r["pnl_usd"] is not None]
    t = t_score(pnls)
    out: dict[str, Any] = {"settled": len(pnls), "need": need, "pnl": round(sum(pnls), 2), "t": t,
                           "wins": sum(1 for r in counted if r["pnl_usd"] is not None and r["outcome"] == r["side"]),
                           "result": "TOO EARLY"}
    if len(pnls) >= need:
        first, second = sum(pnls[:need // 2]), sum(pnls[need // 2:])
        out.update(first_half=round(first, 2), second_half=round(second, 2))
        out["result"] = "PASS" if t is not None and t >= RULE["min_t"] and first > 0 and second > 0 else "FAIL"
    return out


# -- the test ------------------------------------------------------------------------------
class LeadTest:
    def __init__(self, store: Store, feed: Any = None, *, now=time.time, sleep=time.sleep) -> None:
        self.store, self.feed = store, feed or Feed()
        self._now, self._sleep = now, sleep
        self._settle_at = 0.0
        self.status: dict[str, Any] = {"last": "starting", "ts": None, "error": None}
        # Stopped between seeing a price and reading the fresh one: not counted.
        for r in store.rows("state = 'pending'"):
            store.change(r["window_start"], state="interrupted")

    def cycle(self) -> None:
        now = self._now()
        if now >= self._settle_at:
            self._settle_at = now + SETTLE_EVERY
            self.settle()
        self.status["last"] = self._look()
        self.status["ts"] = self._now()

    def _look(self) -> str:
        now = self._now()
        start = int(now // WINDOW * WINDOW)
        if start + WINDOW - now < RULE["min_seconds_left"]:
            return "too close to the end of the window"
        if self.store.rows("window_start = ?", (start,)):
            return "already tried this window"
        market = self.feed.market(start)
        if market is None:
            return "waiting for both markets to open"
        slug, ticker = market
        pm, kb = self.feed.both(slug, ticker)
        now = self._now()
        left = start + WINDOW - now
        if left < RULE["min_seconds_left"]:
            return "too close to the end of the window"
        if now - min(pm.read_at, kb.read_at) > RULE["max_quote_age_s"]:
            return "prices were too old"
        signal = find_signal(pm, kb)
        if signal is None:
            return "watching: the exchanges agree"
        self.store.add(window_start=start, ticker=ticker, seen_ts=now, seconds_left=round(left, 1),
                       state="pending", **signal)
        self._sleep(RULE["order_delay_s"])
        try:
            fresh = self.feed.kalshi(ticker)
        except Exception:
            self.store.change(start, state="interrupted")
            raise
        if self._now() - fresh.read_at > RULE["max_quote_age_s"]:
            self.store.change(start, state="interrupted")
            return "the second price was too old"
        levels = fresh.asks(signal["side"])
        top = levels[0][0] if levels else None
        price = take(levels, RULE["contracts"], signal["k_ask"] + RULE["max_slip"])
        if price is None:
            self.store.change(start, state="missed", fresh_ask=top)
            return f"missed {signal['side']}: the price moved"
        self.store.change(start, state="filled", fresh_ask=top, price=price,
                          fee_usd=kalshi_fee(RULE["contracts"], price))
        return f"simulated buy: {signal['side']} at {price * 100:.1f}¢"

    def settle(self) -> None:
        now = self._now()
        for r in self.store.rows("state IN ('filled', 'missed') AND outcome IS NULL AND window_start < ?",
                                 (now - WINDOW - SETTLE_DELAY,)):
            outcome = self.feed.result(r["ticker"])
            if outcome is None:
                if now - r["window_start"] > GIVE_UP_AFTER:
                    self.store.change(r["window_start"], state="void")
                continue
            pnl = None
            if r["state"] == "filled":
                won = RULE["contracts"] if outcome == r["side"] else 0.0
                pnl = round(won - RULE["contracts"] * r["price"] - r["fee_usd"], 4)
            self.store.change(r["window_start"], outcome=outcome, pnl_usd=pnl)

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            began = time.monotonic()
            try:
                self.cycle()
                self.status["error"] = None
            except Exception as exc:  # noqa: BLE001 - a bad read must not end a multi-day test
                self.status["error"] = f"{type(exc).__name__}: {exc}"[:200]
                stop.wait(2.0)
            stop.wait(max(0.1, LOOP_SECONDS - (time.monotonic() - began)))


# -- the results page (read-only) --------------------------------------------------------------
def page(test: LeadTest) -> str:
    rows = test.store.rows()
    v = verdict(rows)
    count = {s: sum(1 for r in rows if r["state"] == s) for s in ("filled", "missed", "interrupted", "void")}
    money = lambda x: f"{'-' if x < 0 else '+'}${abs(x):.2f}"  # noqa: E731
    cents = lambda x: "" if x is None else f"{x * 100:.1f}¢"  # noqa: E731
    clock = lambda t: time.strftime("%b %d %H:%M:%S", time.localtime(t))  # noqa: E731
    t = "not enough data" if v["t"] is None else f"{v['t']:.2f}"
    wins = f"{v['wins'] / v['settled'] * 100:.0f}%" if v["settled"] else "none yet"
    ts = test.status["ts"]
    body = "".join(
        f"<tr><td>{clock(r['seen_ts'])}</td><td>{html.escape(r['side'])}</td><td>{cents(r['k_ask'])}</td>"
        f"<td>{cents(r['price'])}</td><td>{html.escape(r['state'])}</td><td>{html.escape(r['outcome'] or '')}</td>"
        f"<td>{'' if r['pnl_usd'] is None else money(r['pnl_usd'])}</td></tr>" for r in reversed(rows[-50:]))
    error = f"<p><b>Last problem:</b> {html.escape(test.status['error'])}</p>" if test.status["error"] else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="refresh" content="10">
<meta name="viewport" content="width=device-width"><title>Kalshi lead test</title><style>
:root{{color-scheme:light dark}} body{{font:16px system-ui;max-width:820px;margin:32px auto;padding:0 16px}}
table{{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}}
td,th{{text-align:left;padding:6px 8px;border-bottom:1px solid #8885}} .big{{font-size:28px;font-weight:600}}
.wrap{{overflow-x:auto}}</style></head><body>
<h1>Kalshi lead test</h1><p>Simulation only. This program has no keys and cannot place an order.</p>
<p class="big">{v['result']}: {v['settled']} of {v['need']} buys settled</p>
<table><tr><th>Simulated profit after fees</th><td>{money(v['pnl'])}</td></tr>
<tr><th>Won</th><td>{wins}</td></tr>
<tr><th>t-score (needs {RULE['min_t']:g} or more at {v['need']})</th><td>{t}</td></tr>
<tr><th>Tries</th><td>{count['filled']} bought, {count['missed']} missed, {count['interrupted']} interrupted, \
{count['void']} without a result</td></tr>
<tr><th>Now</th><td>{html.escape(test.status['last'])}{'' if ts is None else ' (' + clock(ts) + ')'}</td></tr></table>
{error}<p>Ignore the profit until all {v['need']} are in: early results are mostly luck.</p>
<h2>Latest tries</h2><div class="wrap"><table><tr><th>Seen</th><th>Side</th><th>Price seen</th><th>Paid</th><th>State</th>
<th>Result</th><th>Profit</th></tr>{body}</table></div></body></html>"""


class _Server(ThreadingHTTPServer):
    allow_reuse_address = False   # a second copy can't take the same port, so only one runs
    daemon_threads = True


def serve(test_ref: dict[str, LeadTest], port: int) -> _Server:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            test = test_ref.get("test")
            ok = self.path == "/" and test is not None
            data = (page(test) if ok else "not found").encode("utf-8")
            self.send_response(200 if ok else 404)
            self.send_header("Content-Type", f"text/{'html' if ok else 'plain'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_: Any) -> None:
            pass

    return _Server(("127.0.0.1", port), Handler)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Simulates buying Kalshi's side when the exchanges disagree.")
    ap.add_argument("--data", type=Path, default=Path(__file__).resolve().parent / "data")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--seconds", type=float, default=None, help="stop after this long")
    args = ap.parse_args(argv)
    ref: dict[str, LeadTest] = {}
    try:
        server = serve(ref, args.port)   # first: it is also the one-copy lock
    except OSError:
        print(f"The test is already running: http://127.0.0.1:{args.port}")
        return 3
    test = ref["test"] = LeadTest(Store(args.data))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stop = threading.Event()
    if args.seconds is not None:
        threading.Timer(args.seconds, stop.set).start()
    print(f"Simulation only, no real orders. Results: http://127.0.0.1:{args.port}  (Ctrl+C stops it)", flush=True)
    try:
        test.run(stop)
    except KeyboardInterrupt:
        pass
    server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
