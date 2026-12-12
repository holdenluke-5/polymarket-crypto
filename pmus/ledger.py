"""SQLite record of everything the bot decides and does (data\\pmus.db).

One connection per call keeps it safe to read from the status page's thread.
``trades.window_slug`` is UNIQUE: the database itself refuses a second trade in
a window, even across a restart or a bug elsewhere.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from pmus import clock



SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
  key TEXT PRIMARY KEY,
  value TEXT,
  updated_ts REAL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  level TEXT NOT NULL,
  kind TEXT NOT NULL,
  message TEXT NOT NULL,
  data TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  window_slug TEXT NOT NULL,
  tau REAL,
  spot REAL,
  price_to_beat REAL,
  sigma REAL,
  up_chance REAL,
  yes_bid REAL,
  yes_ask REAL,
  side TEXT,
  price REAL,
  edge REAL,
  action TEXT NOT NULL,
  reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_decisions_window ON decisions(window_slug, ts);
CREATE INDEX IF NOT EXISTS idx_decisions_ts ON decisions(ts);
CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  window_slug TEXT NOT NULL UNIQUE,
  market_slug TEXT NOT NULL,
  window_start INTEGER NOT NULL,
  window_end INTEGER NOT NULL,
  mode TEXT NOT NULL,
  side TEXT NOT NULL,
  book_side TEXT NOT NULL,
  limit_price REAL NOT NULL,
  yes_price REAL NOT NULL,
  chance REAL,
  edge REAL,
  qty_requested REAL NOT NULL,
  qty_filled REAL,
  avg_price REAL,
  fee_usd REAL,
  cost_usd REAL,
  order_id TEXT,
  idempotency_key TEXT,
  status TEXT NOT NULL,
  outcome TEXT,
  payout_usd REAL,
  pnl_usd REAL,
  opened_ts REAL NOT NULL,
  settled_ts REAL,
  note TEXT
);
CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
-- Every window the bot looked at, once its result is published: lets the
-- status page check the bot's chances against what actually happened.
CREATE TABLE IF NOT EXISTS window_outcomes (
  window_slug TEXT PRIMARY KEY,
  start_ts INTEGER NOT NULL,
  outcome TEXT,
  price_to_beat REAL,
  settle_price REAL,
  recorded_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS balances (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  current_usd REAL,
  buying_power_usd REAL
);
-- The hybrid (resting-order) rule simulated on every window, whatever the
-- bot really did (hybrid.HybridShadow). No money involved.
CREATE TABLE IF NOT EXISTS shadow_orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  window_slug TEXT NOT NULL UNIQUE,
  window_start INTEGER NOT NULL,
  side TEXT NOT NULL,
  qty REAL NOT NULL,
  price REAL NOT NULL,
  chance REAL,
  posted_ts REAL NOT NULL,
  moves INTEGER DEFAULT 0,
  state TEXT NOT NULL,
  how TEXT,
  fill_price REAL,
  fee_usd REAL,
  fill_ts REAL,
  chance_at_fill REAL,
  outcome TEXT,
  pnl_usd REAL,
  settled_ts REAL,
  note TEXT
);
-- Price-band rules simulated on every window (bands.py). No money involved.
CREATE TABLE IF NOT EXISTS band_trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  window_slug TEXT NOT NULL,
  window_start INTEGER NOT NULL,
  rule TEXT NOT NULL,
  side TEXT NOT NULL,
  qty REAL NOT NULL,
  price REAL NOT NULL,
  fee_usd REAL NOT NULL,
  chance REAL,
  ts REAL NOT NULL,
  outcome TEXT,
  pnl_usd REAL,
  UNIQUE(window_slug, rule)
);
-- terrycalls.com's published calls, one row per settled window (terry.py).
CREATE TABLE IF NOT EXISTS terry_windows (
  slug TEXT PRIMARY KEY,
  h TEXT,
  ts REAL,
  result TEXT,
  first TEXT,
  first_p REAL,
  first_ask REAL,
  first_left REAL,
  first_right INTEGER,
  last TEXT,
  last_p REAL,
  last_right INTEGER,
  lock TEXT,
  lock_p REAL,
  lock_right INTEGER,
  seen_ts REAL
);
-- Simulated 50% stop-loss on real trades (stopsim.py). No money involved.
CREATE TABLE IF NOT EXISTS stop_sims (
  trade_id INTEGER PRIMARY KEY,
  window_slug TEXT NOT NULL,
  bid REAL NOT NULL,
  ts REAL NOT NULL,
  tau REAL
);
-- Simulated copies of Terry's first 5-minute call (terry.py).
CREATE TABLE IF NOT EXISTS terry_sims (
  market_slug TEXT PRIMARY KEY,
  window_slug TEXT NOT NULL,
  side TEXT NOT NULL,
  seen_at REAL,
  ts REAL NOT NULL,
  tau REAL,
  price REAL,
  qty REAL NOT NULL,
  fee_usd REAL NOT NULL,
  bought INTEGER NOT NULL,
  outcome TEXT,
  pnl_usd REAL
);
-- More simulated strategies, run live (sims.py). No money involved.
CREATE TABLE IF NOT EXISTS sim_trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  rule TEXT NOT NULL,
  window_slug TEXT NOT NULL,
  market_slug TEXT,
  window_start INTEGER,
  side TEXT NOT NULL,
  qty REAL NOT NULL,
  price REAL NOT NULL,
  fee_usd REAL NOT NULL,
  state TEXT NOT NULL,
  how TEXT,
  posted_ts REAL NOT NULL,
  ts REAL,
  tau REAL,
  outcome TEXT,
  pnl_usd REAL,
  UNIQUE(window_slug, rule)
);
"""

# Columns added after the first release (added to old databases at start).
MIGRATIONS = {
    "trades": {"entry_how": "TEXT"},  # taker / maker / maker+taker
    # own_chance: the bot's own chance for Terry's side then; move30: Bitcoin's
    # move in dollars over the 30 s before the copy, in Terry's direction (idea 22).
    # move5 ... move25: the same over 5-25 s (idea 22 variants, 2026-12-12).
    "terry_sims": {"own_chance": "REAL", "move30": "REAL", "move5": "REAL", "move10": "REAL",
                   "move15": "REAL", "move20": "REAL", "move25": "REAL"},
}

# Trade status: pending (being placed) -> open (filled, waiting to settle) ->
# settled; or unfilled (IOC found nothing) / failed / uncertain (needs a look).
# Hybrid entry: resting (a buy is, or may again be, resting on the book) ->
# open / unfilled.
OPEN_STATUSES = ("pending", "open", "uncertain", "resting")


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            for table, cols in MIGRATIONS.items():
                have = {r["name"] for r in db.execute(f"PRAGMA table_info({table})").fetchall()}
                for col, kind in cols.items():
                    if col not in have:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        finally:
            db.close()

    # -- state ---------------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        with self._db() as db:
            row = db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        if row is None or row["value"] is None:
            return default
        try:
            return json.loads(row["value"])
        except ValueError:
            return row["value"]

    def set(self, key: str, value: Any) -> None:
        with self._db() as db:
            db.execute(
                "INSERT INTO state(key, value, updated_ts) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_ts = excluded.updated_ts",
                (key, json.dumps(value), time.time()),
            )

    # -- events / decisions ----------------------------------------------------
    def event(self, kind: str, message: str, level: str = "info", data: Any = None) -> None:
        with self._db() as db:
            db.execute(
                "INSERT INTO events(ts, level, kind, message, data) VALUES (?, ?, ?, ?, ?)",
                (time.time(), level, kind, message, None if data is None else json.dumps(data)),
            )

    def recent_events(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT ts, level, kind, message FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def decision(self, **row: Any) -> None:
        cols = ("ts", "window_slug", "tau", "spot", "price_to_beat", "sigma", "up_chance",
                "yes_bid", "yes_ask", "side", "price", "edge", "action", "reason")
        with self._db() as db:
            db.execute(
                f"INSERT INTO decisions({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                tuple(row.get(c) for c in cols),
            )

    # -- trades ----------------------------------------------------------------
    def begin_trade(self, **row: Any) -> int | None:
        """Insert a 'pending' trade; None if this window already has one."""
        cols = ("window_slug", "market_slug", "window_start", "window_end", "mode", "side",
                "book_side", "limit_price", "yes_price", "chance", "edge", "qty_requested",
                "idempotency_key", "status", "opened_ts")
        row = {**row, "status": "pending", "opened_ts": row.get("opened_ts", time.time())}
        try:
            with self._db() as db:
                cur = db.execute(
                    f"INSERT INTO trades({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                    tuple(row.get(c) for c in cols),
                )
                return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            return None

    def discard_pending(self, trade_id: int) -> None:
        """Remove a trade that never got an order onto the exchange."""
        with self._db() as db:
            db.execute("DELETE FROM trades WHERE id = ? AND status = 'pending' AND order_id IS NULL", (trade_id,))

    def update_trade(self, trade_id: int, **fields: Any) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self._db() as db:
            db.execute(f"UPDATE trades SET {sets} WHERE id = ?", (*fields.values(), trade_id))

    def trade_for_window(self, window_slug: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM trades WHERE window_slug = ?", (window_slug,)).fetchone()
        return dict(row) if row else None

    def open_trades(self) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                f"SELECT * FROM trades WHERE status IN ({', '.join('?' for _ in OPEN_STATUSES)}) "
                "ORDER BY opened_ts", OPEN_STATUSES,
            ).fetchall()
        return [dict(r) for r in rows]

    def recent_trades(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM trades ORDER BY opened_ts DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def day_stats(self, day: str, mode: str) -> dict[str, Any]:
        """Trades opened and profit settled on a UTC day (YYYY-MM-DD) in one mode."""
        start = _day_ts(day)
        end = start + 86_400
        with self._db() as db:
            opened = db.execute(
                "SELECT COUNT(*) AS n FROM trades WHERE mode = ? AND opened_ts >= ? AND opened_ts < ? "
                "AND status NOT IN ('unfilled', 'failed')", (mode, start, end),
            ).fetchone()["n"]
            settled = db.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(pnl_usd), 0) AS pnl, "
                "SUM(CASE WHEN pnl_usd > 0 THEN 1 ELSE 0 END) AS wins FROM trades "
                "WHERE mode = ? AND status = 'settled' AND settled_ts >= ? AND settled_ts < ?",
                (mode, start, end),
            ).fetchone()
        return {"opened": int(opened), "settled": int(settled["n"]),
                "wins": int(settled["wins"] or 0), "pnl_usd": float(settled["pnl"])}

    def totals(self, mode: str) -> dict[str, Any]:
        with self._db() as db:
            row = db.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(pnl_usd), 0) AS pnl, COALESCE(SUM(fee_usd), 0) AS fees, "
                "SUM(CASE WHEN pnl_usd > 0 THEN 1 ELSE 0 END) AS wins FROM trades "
                "WHERE mode = ? AND status = 'settled'", (mode,),
            ).fetchone()
            held = db.execute(
                "SELECT COALESCE(SUM(cost_usd + COALESCE(fee_usd, 0)), 0) AS c FROM trades "
                "WHERE mode = ? AND status IN ('open', 'uncertain')", (mode,),
            ).fetchone()["c"]
        return {"settled": int(row["n"]), "wins": int(row["wins"] or 0),
                "pnl_usd": float(row["pnl"]), "fees_usd": float(row["fees"]),
                "open_cost_usd": float(held)}

    def consecutive_losses(self, mode: str) -> int:
        with self._db() as db:
            rows = db.execute(
                "SELECT pnl_usd FROM trades WHERE mode = ? AND status = 'settled' "
                "ORDER BY settled_ts DESC LIMIT 100", (mode,),
            ).fetchall()
        n = 0
        for r in rows:
            if (r["pnl_usd"] or 0) < 0:
                n += 1
            else:
                break
        return n

    # -- outcomes and calibration ------------------------------------------------
    def windows_needing_outcome(self, now: float, window_seconds: int, delay: float, since: float,
                                limit: int = 3) -> list[str]:
        """Windows with logged decisions that ended at least ``delay`` s ago and
        have no recorded result yet (newest first)."""
        with self._db() as db:
            rows = db.execute(
                "SELECT window_slug, MAX(ts) AS last_ts FROM decisions "
                "WHERE window_slug NOT IN (SELECT window_slug FROM window_outcomes) "
                "AND ts >= ? GROUP BY window_slug ORDER BY last_ts DESC", (since,),
            ).fetchall()
        out = []
        for r in rows:
            start = clock.slug_start(r["window_slug"])
            if start is not None and start + window_seconds + delay <= now:
                out.append(r["window_slug"])
        return out[:limit]

    def record_outcome(self, window_slug: str, start_ts: int, outcome: str | None,
                       price_to_beat: float | None, settle_price: float | None) -> None:
        with self._db() as db:
            db.execute(
                "INSERT OR REPLACE INTO window_outcomes(window_slug, start_ts, outcome, price_to_beat, "
                "settle_price, recorded_ts) VALUES (?, ?, ?, ?, ?, ?)",
                (window_slug, start_ts, outcome, price_to_beat, settle_price, time.time()),
            )

    def learning_rows(self, min_tau: float = 60.0, since: float = 0.0) -> list[Any]:
        """Decision samples with a result, for learned chances (learning.py)."""
        with self._db() as db:
            return db.execute(
                "SELECT d.window_slug, o.start_ts, d.up_chance, d.yes_bid, d.yes_ask, o.outcome "
                "FROM decisions d JOIN window_outcomes o ON o.window_slug = d.window_slug "
                "WHERE d.up_chance IS NOT NULL AND d.yes_bid IS NOT NULL AND d.yes_ask IS NOT NULL "
                "AND o.outcome IN ('Up', 'Down') AND d.tau >= ? AND d.ts >= ?", (min_tau, since),
            ).fetchall()

    def calibration(self, min_tau: float = 60.0, since: float = 0.0) -> dict[str, Any]:
        """The bot's chance of Up vs the market's price, scored on settled windows.

        Brier score = average of (forecast - result)^2, lower is better. The
        market's forecast is the middle of its Yes bid and ask. Checks are the
        decision samples (every ~15 s while the bot watches a window).
        """
        with self._db() as db:
            rows = db.execute(
                "SELECT d.window_slug, d.up_chance, d.yes_bid, d.yes_ask, o.outcome FROM decisions d "
                "JOIN window_outcomes o ON o.window_slug = d.window_slug "
                "WHERE d.up_chance IS NOT NULL AND d.yes_bid IS NOT NULL AND d.yes_ask IS NOT NULL "
                "AND o.outcome IN ('Up', 'Down') AND d.tau >= ? AND d.ts >= ?", (min_tau, since),
            ).fetchall()
            trades = db.execute(
                "SELECT chance, avg_price, side, outcome FROM trades WHERE status = 'settled' "
                "AND chance IS NOT NULL AND avg_price IS NOT NULL AND opened_ts >= ?", (since,),
            ).fetchall()
        bands = [(0.0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.8), (0.8, 1.0001)]
        acc = [{"low": lo, "high": min(hi, 1.0), "n": 0, "model": 0.0, "market": 0.0, "up": 0}
               for lo, hi in bands]
        bm = bk = 0.0
        windows = set()
        for r in rows:
            y = 1.0 if r["outcome"] == "Up" else 0.0
            p = float(r["up_chance"])
            m = (float(r["yes_bid"]) + float(r["yes_ask"])) / 2.0
            bm += (p - y) ** 2
            bk += (m - y) ** 2
            windows.add(r["window_slug"])
            for b, (lo, hi) in zip(acc, bands):
                if lo <= p < hi:
                    b["n"] += 1
                    b["model"] += p
                    b["market"] += m
                    b["up"] += int(y)
                    break
        n = len(rows)
        for b in acc:
            k = b["n"]
            b["model"] = round(b["model"] / k, 4) if k else None
            b["market"] = round(b["market"] / k, 4) if k else None
            b["up_rate"] = round(b["up"] / k, 4) if k else None
            del b["up"]
        tn = len(trades)
        won = sum(1 for t in trades if t["outcome"] == t["side"])
        return {
            "since": since,
            "checks": n,
            "windows": len(windows),
            "brier_model": round(bm / n, 4) if n else None,
            "brier_market": round(bk / n, 4) if n else None,
            "bands": acc,
            "trades": tn,
            "trade_chance": round(sum(float(t["chance"]) for t in trades) / tn, 4) if tn else None,
            "trade_price": round(sum(float(t["avg_price"]) for t in trades) / tn, 4) if tn else None,
            "trade_won": round(won / tn, 4) if tn else None,
        }

    # -- hybrid shadow -------------------------------------------------------------
    def shadow_for_window(self, window_slug: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM shadow_orders WHERE window_slug = ?", (window_slug,)).fetchone()
        return dict(row) if row else None

    def shadow_insert(self, **row: Any) -> None:
        row = {**row, "state": "resting"}
        cols = tuple(row)
        with self._db() as db:
            db.execute(f"INSERT OR IGNORE INTO shadow_orders({', '.join(cols)}) "
                       f"VALUES ({', '.join('?' for _ in cols)})", tuple(row.values()))

    def shadow_update(self, shadow_id: int, **fields: Any) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self._db() as db:
            db.execute(f"UPDATE shadow_orders SET {sets} WHERE id = ?", (*fields.values(), shadow_id))

    def shadow_delete(self, shadow_id: int) -> None:
        with self._db() as db:
            db.execute("DELETE FROM shadow_orders WHERE id = ? AND state = 'resting'", (shadow_id,))

    def shadow_close_stale(self, before_start: int) -> None:
        """Resting shadow orders from windows that are over were never filled."""
        with self._db() as db:
            db.execute("UPDATE shadow_orders SET state = 'unfilled', note = 'window ended' "
                       "WHERE state = 'resting' AND window_start < ?", (before_start,))

    def shadow_settle(self, now: float) -> int:
        """Settle filled shadow orders whose window has a recorded result."""
        with self._db() as db:
            rows = db.execute(
                "SELECT s.id, s.side, s.qty, s.fill_price, s.fee_usd, o.outcome FROM shadow_orders s "
                "JOIN window_outcomes o ON o.window_slug = s.window_slug "
                "WHERE s.state IN ('filled', 'taker') AND s.pnl_usd IS NULL AND o.outcome IN ('Up', 'Down')"
            ).fetchall()
            for r in rows:
                qty = float(r["qty"])
                payout = qty if r["outcome"] == r["side"] else 0.0
                pnl = round(payout - qty * float(r["fill_price"]) - float(r["fee_usd"] or 0.0), 4)
                db.execute("UPDATE shadow_orders SET outcome = ?, pnl_usd = ?, settled_ts = ? WHERE id = ?",
                           (r["outcome"], pnl, now, r["id"]))
        return len(rows)

    def shadow_summary(self, since: float = 0.0) -> dict[str, Any]:
        """The simulated hybrid rule vs what the bot really did, per contract."""
        with self._db() as db:
            rows = db.execute("SELECT * FROM shadow_orders WHERE posted_ts >= ?", (since,)).fetchall()
        posted = len(rows)
        done = [r for r in rows if r["state"] in ("filled", "taker", "unfilled")]
        maker = [r for r in rows if r["how"] == "maker"]
        taker = [r for r in rows if r["how"] == "taker"]
        settled = [r for r in rows if r["pnl_usd"] is not None]
        contracts = sum(float(r["qty"]) for r in settled)
        pnl = sum(float(r["pnl_usd"]) for r in settled)

        def won(rs):
            rs = [r for r in rs if r["pnl_usd"] is not None]
            return (sum(1 for r in rs if r["outcome"] == r["side"]) / len(rs)) if rs else None

        def avg(rs, key):
            vals = [float(r[key]) for r in rs if r[key] is not None and r["pnl_usd"] is not None]
            return sum(vals) / len(vals) if vals else None

        return {
            "since": since,
            "posted": posted,
            "finished": len(done),
            "maker_fills": len(maker),
            "taker_fills": len(taker),
            "fill_rate": round(len(maker) / len(done), 4) if done else None,
            "settled": len(settled),
            "pnl_usd": round(pnl, 4),
            "pnl_per_contract": round(pnl / contracts, 4) if contracts else None,
            "maker_won": won(maker),
            "maker_price": avg(maker, "fill_price"),
            "maker_chance_at_post": avg(maker, "chance"),
            "taker_won": won(taker),
            "taker_price": avg(taker, "fill_price"),
        }

    # -- price-band rules (bands.py) -------------------------------------------------
    def band_trade(self, window_slug: str, rule: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM band_trades WHERE window_slug = ? AND rule = ?",
                             (window_slug, rule)).fetchone()
        return dict(row) if row else None

    def band_insert(self, **row: Any) -> None:
        cols = tuple(row)
        with self._db() as db:
            db.execute(f"INSERT OR IGNORE INTO band_trades({', '.join(cols)}) "
                       f"VALUES ({', '.join('?' for _ in cols)})", tuple(row.values()))

    def band_settle(self) -> int:
        with self._db() as db:
            rows = db.execute(
                "SELECT b.id, b.side, b.qty, b.price, b.fee_usd, o.outcome FROM band_trades b "
                "JOIN window_outcomes o ON o.window_slug = b.window_slug "
                "WHERE b.pnl_usd IS NULL AND o.outcome IN ('Up', 'Down')").fetchall()
            for r in rows:
                qty = float(r["qty"])
                payout = qty if r["outcome"] == r["side"] else 0.0
                db.execute("UPDATE band_trades SET outcome = ?, pnl_usd = ? WHERE id = ?",
                           (r["outcome"], round(payout - qty * float(r["price"]) - float(r["fee_usd"]), 4), r["id"]))
        return len(rows)

    def band_settled(self, rule: str) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM band_trades WHERE rule = ? AND pnl_usd IS NOT NULL ORDER BY ts",
                              (rule,)).fetchall()
        return [dict(r) for r in rows]

    def band_open_count(self, rule: str) -> int:
        with self._db() as db:
            return int(db.execute("SELECT COUNT(*) AS n FROM band_trades WHERE rule = ? AND pnl_usd IS NULL",
                                  (rule,)).fetchone()["n"])

    # -- terrycalls.com monitor (terry.py) ------------------------------------------
    def terry_upsert(self, rows: list[dict[str, Any]], now: float) -> None:
        cols = ("slug", "h", "ts", "result", "first", "first_p", "first_ask", "first_left", "first_right",
                "last", "last_p", "last_right", "lock", "lock_p", "lock_right")
        with self._db() as db:
            for r in rows:
                db.execute(f"INSERT OR REPLACE INTO terry_windows({', '.join(cols)}, seen_ts) "
                           f"VALUES ({', '.join('?' for _ in cols)}, ?)", (*[r.get(c) for c in cols], now))

    def terry_rows(self, since: float) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM terry_windows WHERE ts >= ? ORDER BY ts", (since,)).fetchall()
        return [dict(r) for r in rows]

    def terry_vs_trades(self, since: float) -> list[dict[str, Any]]:
        """This bot's settled live trades in windows Terry called (first call)."""
        with self._db() as db:
            rows = db.execute(
                "SELECT t.side, t.outcome, w.first FROM trades t JOIN terry_windows w ON w.slug = t.market_slug "
                "WHERE t.mode = 'live' AND t.status = 'settled' AND w.ts >= ? AND w.first IS NOT NULL",
                (since,)).fetchall()
        return [{"agree": str(r["first"]).lower() == str(r["side"]).lower(),
                 "bot_won": 1 if r["outcome"] == r["side"] else 0} for r in rows]

    def stop_sim(self, trade_id: int) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM stop_sims WHERE trade_id = ?", (trade_id,)).fetchone()
        return dict(row) if row else None

    def stop_sim_insert(self, **row: Any) -> None:
        cols = tuple(row)
        with self._db() as db:
            db.execute(f"INSERT OR IGNORE INTO stop_sims({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                       tuple(row.values()))

    def stop_sims(self) -> list[dict[str, Any]]:
        with self._db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM stop_sims").fetchall()]

    def terry_sim(self, market_slug: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM terry_sims WHERE market_slug = ?", (market_slug,)).fetchone()
        return dict(row) if row else None

    def terry_sim_insert(self, **row: Any) -> None:
        cols = tuple(row)
        with self._db() as db:
            db.execute(f"INSERT OR IGNORE INTO terry_sims({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                       tuple(row.values()))

    def terry_sims(self) -> list[dict[str, Any]]:
        with self._db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM terry_sims ORDER BY ts").fetchall()]

    def terry_sim_settle(self) -> int:
        with self._db() as db:
            rows = db.execute(
                "SELECT s.market_slug, s.side, s.qty, s.price, s.fee_usd, o.outcome FROM terry_sims s "
                "JOIN window_outcomes o ON o.window_slug = s.window_slug "
                "WHERE s.bought = 1 AND s.pnl_usd IS NULL AND o.outcome IN ('Up', 'Down')").fetchall()
            for r in rows:
                q = float(r["qty"])
                pnl = (q if r["outcome"] == r["side"] else 0.0) - q * float(r["price"]) - float(r["fee_usd"])
                db.execute("UPDATE terry_sims SET outcome = ?, pnl_usd = ? WHERE market_slug = ?",
                           (r["outcome"], round(pnl, 4), r["market_slug"]))
        return len(rows)

    # -- more simulated strategies (sims.py) --------------------------------------
    def sim_rows(self, window_slug: str) -> list[dict[str, Any]]:
        with self._db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM sim_trades WHERE window_slug = ?",
                                                (window_slug,)).fetchall()]

    def sim_rule_rows(self, rule: str) -> list[dict[str, Any]]:
        with self._db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM sim_trades WHERE rule = ? ORDER BY posted_ts",
                                                (rule,)).fetchall()]

    def sim_insert(self, **row: Any) -> None:
        cols = tuple(row)
        with self._db() as db:
            db.execute(f"INSERT OR IGNORE INTO sim_trades({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                       tuple(row.values()))

    _SIM_COLS = frozenset({"state", "how", "price", "fee_usd", "ts", "tau"})

    def sim_update(self, row_id: int, **changes: Any) -> None:
        bad = set(changes) - self._SIM_COLS
        if bad:
            raise ValueError(f"not a sim column: {sorted(bad)}")
        sets = ", ".join(f"{k} = ?" for k in changes)
        with self._db() as db:
            db.execute(f"UPDATE sim_trades SET {sets} WHERE id = ?", (*changes.values(), row_id))

    def sim_settle(self, window_start_before: float | None = None) -> int:
        """Score filled simulated buys whose window has a result; drop waiting orders of ended windows."""
        with self._db() as db:
            rows = db.execute(
                "SELECT s.id, s.side, s.qty, s.price, s.fee_usd, o.outcome FROM sim_trades s "
                "JOIN window_outcomes o ON o.window_slug = s.window_slug "
                "WHERE s.state = 'filled' AND s.pnl_usd IS NULL AND o.outcome IN ('Up', 'Down')").fetchall()
            for r in rows:
                q = float(r["qty"])
                pnl = (q if r["outcome"] == r["side"] else 0.0) - q * float(r["price"]) - float(r["fee_usd"])
                db.execute("UPDATE sim_trades SET outcome = ?, pnl_usd = ? WHERE id = ?",
                           (r["outcome"], round(pnl, 4), r["id"]))
            if window_start_before is not None:
                db.execute("UPDATE sim_trades SET state = 'gone' WHERE state = 'waiting' AND window_start < ?",
                           (window_start_before,))
        return len(rows)

    def profit_points(self, mode: str, limit: int = 3000) -> list[dict[str, Any]]:
        """Settled trades for the profit chart, oldest first."""
        with self._db() as db:
            rows = db.execute(
                "SELECT settled_ts, opened_ts, side, avg_price, qty_filled, outcome, pnl_usd FROM trades "
                "WHERE mode = ? AND status = 'settled' AND pnl_usd IS NOT NULL "
                "ORDER BY settled_ts DESC LIMIT ?", (mode, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def window_trades(self, window_slug: str) -> list[dict[str, Any]]:
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT opened_ts, side, status, limit_price, avg_price, qty_filled, mode FROM trades "
                "WHERE window_slug = ? ORDER BY opened_ts", (window_slug,)).fetchall()]

    def move30_estimates(self) -> dict[str, float]:
        """For copied Terry calls recorded before move30 existed: Bitcoin's move in his direction,
        from the decision log (a price at or before the call vs one 25+ s earlier)."""
        out: dict[str, float] = {}
        with self._db() as db:
            for r in db.execute("SELECT market_slug, window_slug, side, ts FROM terry_sims "
                                "WHERE bought = 1 AND move30 IS NULL").fetchall():
                now = db.execute("SELECT spot, ts FROM decisions WHERE window_slug = ? AND ts <= ? AND spot IS NOT NULL "
                                 "ORDER BY ts DESC LIMIT 1", (r["window_slug"], r["ts"])).fetchone()
                if now is None:
                    continue
                then = db.execute("SELECT spot FROM decisions WHERE ts <= ? AND ts >= ? AND spot IS NOT NULL "
                                  "ORDER BY ts DESC LIMIT 1", (now["ts"] - 25, now["ts"] - 60)).fetchone()
                if then is not None:
                    d = float(now["spot"]) - float(then["spot"])
                    out[r["market_slug"]] = d if r["side"] == "Up" else -d
        return out

    def recent_sigmas(self, since: float) -> list[float]:
        with self._db() as db:
            return [float(r[0]) for r in db.execute(
                "SELECT sigma FROM decisions WHERE ts >= ? AND sigma IS NOT NULL", (since,)).fetchall()]

    def sigma_for_sims(self) -> dict[str, float]:
        """Bitcoin's volatility the bot recorded at each copied Terry call (the last reading before it)."""
        out: dict[str, float] = {}
        with self._db() as db:
            for r in db.execute("SELECT market_slug, window_slug, ts FROM terry_sims WHERE bought = 1").fetchall():
                d = db.execute("SELECT sigma FROM decisions WHERE window_slug = ? AND ts <= ? AND sigma IS NOT NULL "
                               "ORDER BY ts DESC LIMIT 1", (r["window_slug"], r["ts"])).fetchone()
                if d is not None:
                    out[r["market_slug"]] = float(d["sigma"])
        return out

    def trade_summary(self, mode: str, since: float = 0.0) -> dict[str, Any]:
        """Settled trades in one mode, per contract (to compare with the shadow)."""
        with self._db() as db:
            rows = db.execute(
                "SELECT qty_filled, pnl_usd, fee_usd, avg_price, side, outcome, entry_how FROM trades "
                "WHERE mode = ? AND status = 'settled' AND opened_ts >= ?", (mode, since)).fetchall()
        contracts = sum(float(r["qty_filled"] or 0) for r in rows)
        pnl = sum(float(r["pnl_usd"] or 0) for r in rows)
        return {"settled": len(rows), "pnl_usd": round(pnl, 4),
                "pnl_per_contract": round(pnl / contracts, 4) if contracts else None,
                "won": (sum(1 for r in rows if r["outcome"] == r["side"]) / len(rows)) if rows else None}

    def settled_trades(self, mode: str, since: float = 0.0) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM trades WHERE mode = ? AND status = 'settled' AND opened_ts >= ? "
                "ORDER BY settled_ts", (mode, since)).fetchall()
        return [dict(r) for r in rows]

    def filled_trades(self, mode: str) -> list[dict[str, Any]]:
        """Every trade in one mode that bought something (open or settled)."""
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM trades WHERE mode = ? AND COALESCE(qty_filled, 0) > 0 "
                "AND status IN ('open', 'settled', 'uncertain', 'resting') ORDER BY opened_ts", (mode,)).fetchall()
        return [dict(r) for r in rows]

    def record_balance(self, current: float | None, buying_power: float | None) -> None:
        with self._db() as db:
            db.execute("INSERT INTO balances(ts, current_usd, buying_power_usd) VALUES (?, ?, ?)",
                       (time.time(), current, buying_power))


def _day_ts(day: str) -> float:
    from datetime import datetime, timezone

    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
