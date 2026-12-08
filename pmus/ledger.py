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
CREATE TABLE IF NOT EXISTS balances (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  current_usd REAL,
  buying_power_usd REAL
);
"""

# Trade status: pending (being placed) -> open (filled, waiting to settle) ->
# settled; or unfilled (IOC found nothing) / failed / uncertain (needs a look).
OPEN_STATUSES = ("pending", "open", "uncertain")


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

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

    def record_balance(self, current: float | None, buying_power: float | None) -> None:
        with self._db() as db:
            db.execute("INSERT INTO balances(ts, current_usd, buying_power_usd) VALUES (?, ?, ?)",
                       (time.time(), current, buying_power))


def _day_ts(day: str) -> float:
    from datetime import datetime, timezone

    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
