"""TerryCalls monitor: how accurate is terrycalls.com, an outside BTC Up/Down desk?

Luke asked (2026-12-09) to monitor how accurate https://terrycalls.com is.
The site publishes its record as JSON; every 10 minutes the bot reads it
(read-only, a few KB, nothing sent but the request):

- ``/windows?days=1&desk=all``: each settled window's FIRST call (side,
  probability, the ask then, seconds left), LAST call, and "lock", each with
  right/wrong against the venue's result. Windows are Polymarket US markets
  (same slugs as this bot's, e.g. cpc-btc-updown-5m-2026-12-10-0530z).
- ``/record?days=7&desk=all``: Terry's own trading record (trades, wins,
  profit, its break-even win rate).

Stored in ``terry_windows`` (one row per window, kept forever) and state key
``terry_record``. The status page scores the calls from when monitoring
began: hit rate, Brier score, average call probability vs the ask at the
time (a call that's right 80% of the time is worth nothing if it costs 80¢),
and agreement with this bot's own trades in the same windows.

Nothing here trades or changes how the bot trades.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from pmus.http import Client, HttpError

log = logging.getLogger("pmus.terry")

BASE = "https://terrycalls.com"
EVERY_SECONDS = 600.0


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_windows(body: Any) -> list[dict[str, Any]]:
    rows = []
    for w in (body or {}).get("windows") or [] if isinstance(body, dict) else []:
        if not isinstance(w, dict) or not w.get("slug") or w.get("result") not in ("up", "down"):
            continue
        rows.append({
            "slug": str(w["slug"]), "h": str(w.get("h") or ""), "ts": _num(w.get("ts")),
            "result": w["result"],
            "first": w.get("first"), "first_p": _num(w.get("first_p")), "first_ask": _num(w.get("first_ask")),
            "first_left": _num(w.get("first_left")), "first_right": 1 if w.get("first_right") else 0,
            "last": w.get("last"), "last_p": _num(w.get("last_p")), "last_right": 1 if w.get("last_right") else 0,
            "lock": w.get("lock"), "lock_p": _num(w.get("lock_p")),
            "lock_right": None if w.get("lock") is None else (1 if w.get("lock_right") else 0),
        })
    return rows


def parse_record(body: Any) -> dict[str, Any] | None:
    if not isinstance(body, dict):
        return None
    edge = body.get("edge") or {}
    return {"version": body.get("version"), "since": _num(body.get("version_started_at")),
            "trades": body.get("trades"), "wins": body.get("wins"), "pnl": _num(body.get("pnl")),
            "win_rate": _num(edge.get("win_rate")), "breakeven": _num(edge.get("breakeven")),
            "low": _num(edge.get("low")), "high": _num(edge.get("high")),
            "avg_win": _num(edge.get("avg_win")), "avg_loss": _num(edge.get("avg_loss")),
            "worst": _num(body.get("worst"))}


class TerryMonitor:
    def __init__(self, ledger, http: Client | None = None, clock_fn=time.time) -> None:
        self.ledger = ledger
        self.http = http or Client(timeout=5.0, retries=0)
        self._now = clock_fn
        self._last = -1e18
        self.error: str | None = None

    def maybe_poll(self) -> None:
        """At most every 10 minutes; never raises."""
        now = self._now()
        if now - self._last < EVERY_SECONDS:
            return
        self._last = now
        try:
            if self.ledger.get("terry_since") is None:
                self.ledger.set("terry_since", now)
            rows = parse_windows(self.http.get_json(f"{BASE}/windows?days=1&desk=all"))
            self.ledger.terry_upsert(rows, now)
            rec = parse_record(self.http.get_json(f"{BASE}/record?days=7&desk=all"))
            if rec:
                self.ledger.set("terry_record", {**rec, "read_at": now})
            self.error = None
        except (HttpError, OSError, ValueError) as exc:
            self.error = str(exc)[:160]
        except Exception as exc:  # noqa: BLE001 - monitoring must never stop trading
            log.exception("terry poll failed")
            self.error = str(exc)[:160]


def summary(ledger, error: str | None = None) -> dict[str, Any]:
    since = float(ledger.get("terry_since") or 0.0)
    rows = ledger.terry_rows(since)
    out: dict[str, Any] = {"since": since or None, "error": error, "record": ledger.get("terry_record"),
                           "desks": {}}
    for h in ("5m", "15m", "1h"):
        rs = [r for r in rows if r["h"] == h]
        if not rs:
            continue
        first = [r for r in rs if r["first"] and r["first_p"] is not None]
        locks = [r for r in rs if r["lock"] is not None]
        with_ask = [r for r in first if r["first_ask"] is not None]
        n = len(first)
        out["desks"][h] = {
            "windows": len(rs),
            "first_n": n,
            "first_right": round(sum(r["first_right"] for r in first) / n, 4) if n else None,
            "first_p": round(sum(r["first_p"] for r in first) / n, 4) if n else None,
            "first_ask": round(sum(r["first_ask"] for r in with_ask) / len(with_ask), 4) if with_ask else None,
            "first_brier": round(sum((r["first_p"] - r["first_right"]) ** 2 for r in first) / n, 4) if n else None,
            "lock_n": len(locks),
            "lock_right": round(sum(r["lock_right"] for r in locks) / len(locks), 4) if locks else None,
            "last_right": round(sum(r["last_right"] for r in rs) / len(rs), 4),
        }
    # This bot's settled trades in the same windows, vs Terry's first call there.
    both = ledger.terry_vs_trades(since)
    agree = [b for b in both if b["agree"]]
    out["vs_bot"] = {
        "windows": len(both),
        "agree": len(agree),
        "bot_won_when_agree": round(sum(b["bot_won"] for b in agree) / len(agree), 4) if agree else None,
        "bot_won_when_disagree": (round(sum(b["bot_won"] for b in both if not b["agree"])
                                        / (len(both) - len(agree)), 4) if len(both) > len(agree) else None),
    }
    return out
