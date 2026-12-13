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


# ---------------------------------------------------------------------------
# "Copy Terry's first call", simulated (Luke, 2026-12-10)
# ---------------------------------------------------------------------------
# Over Terry's first 221 monitored 5-minute windows, buying its first call at
# the ask Terry recorded would have made about +10.6c a trade (z 2.1), but
# that's one day, the site's own 7-day "follow the first call" figure was
# negative, and Terry's recorded ask may not be what this bot could get. So:
#
# - While a 5-minute window has 60+ s left and no call has been seen for it,
#   read Terry's live call (/record?days=1&desk=5m, field live_lean) every
#   15 s.
# - The first time a first call appears for the window the bot is watching,
#   simulate buying that side at THIS bot's Polymarket US ask at that moment
#   (2 contracts, taker fee), if the price is 50-95c, the bot's own range.
# - Settled from the window's result; judged on the same bar as the other
#   simulated rules (90+ settled, profit above zero, z >= 2).
#
# Nothing here trades.

LIVE_EVERY_SECONDS = 15.0
LIVE_EVERY_TRADING_SECONDS = 5.0  # when the real bot copies Terry: see a call sooner
# Late calls only: read fast from FAST_ZONE[1] down to FAST_ZONE[0] seconds left.
FAST_ZONE = (55.0, 125.0)
BACKOFF_SECONDS = 60.0       # after an error reading Terry's site...
BACKOFF_EVERY_SECONDS = 2.0  # ...read no faster than this


def parse_live(body: Any) -> dict[str, str] | None:
    """Terry's first call for the current 5-minute window: {slug, side}."""
    for row in (body or {}).get("live_lean") or [] if isinstance(body, dict) else []:
        if isinstance(row, dict) and row.get("h") == "5m" and row.get("slug") and row.get("first") in ("up", "down"):
            out = {"slug": str(row["slug"]), "side": "Up" if row["first"] == "up" else "Down"}
            if row.get("last") in ("up", "down"):
                out["last"] = "Up" if row["last"] == "up" else "Down"
            return out
    return None


class TerryLive:
    def __init__(self, http: Client | None = None, clock_fn=time.time, every: float = LIVE_EVERY_SECONDS) -> None:
        self.every = every
        self.http = http or Client(timeout=5.0, retries=0)
        self._now = clock_fn
        self._last = -1e18
        self.call: dict[str, Any] | None = None
        self.error: str | None = None
        self.want_slug: str | None = None  # the window the bot is watching; set by the bot
        # Terry's latest lean late in a window (sims.py, idea 16): read again
        # while late_slug is set (the bot sets it with 45-95 s left).
        self.late_slug: str | None = None
        self.late: dict[str, Any] | None = None
        self._last_late = -1e18
        # Fast reads while a late call can still come (set by the bot), a pause
        # after errors so a struggling site isn't hammered, and a callback that
        # wakes the bot the moment a new call is seen.
        self.fast_every: float | None = None
        self._backoff_until = -1e18
        self.on_call = None

    def current_every(self) -> float:
        every = self.every if self.fast_every is None else min(self.every, self.fast_every)
        if self._now() < self._backoff_until:
            every = max(every, BACKOFF_EVERY_SECONDS)
        return every

    def maybe_poll(self) -> None:
        self._maybe_poll_late()
        now = self._now()
        if self.want_slug is None or (self.call and self.call["slug"] == self.want_slug):
            return  # nothing to watch, or this window's call is already in
        if now - self._last < self.current_every() - 1e-6:
            return
        self._last = now
        new = False
        try:
            call = parse_live(self.http.get_json(f"{BASE}/record?days=1&desk=5m"))
            if call and (self.call is None or self.call["slug"] != call["slug"]):
                self.call = {**call, "seen_at": self._now()}
                new = True
            self.error = None
        except (HttpError, OSError, ValueError) as exc:
            self.error = str(exc)[:160]
            self._backoff_until = now + BACKOFF_SECONDS
        except Exception as exc:  # noqa: BLE001
            log.exception("terry live poll failed")
            self.error = str(exc)[:160]
            self._backoff_until = now + BACKOFF_SECONDS
        if new and self.on_call is not None:
            try:
                self.on_call()
            except Exception:  # noqa: BLE001
                log.exception("waking the bot failed")

    def _maybe_poll_late(self) -> None:
        now = self._now()
        if self.late_slug is None or now - self._last_late < self.every:
            return
        self._last_late = now
        try:
            call = parse_live(self.http.get_json(f"{BASE}/record?days=1&desk=5m"))
            if call and call["slug"] == self.late_slug and call.get("last"):
                self.late = {"slug": call["slug"], "side": call["last"], "seen_at": now}
        except (HttpError, OSError, ValueError):
            pass
        except Exception:  # noqa: BLE001
            log.exception("terry late poll failed")


def sim_step(ledger, live: TerryLive, settings, *, market_slug: str, wslug: str, quote, tau: float,
             fee_rate: float, now: float, chances: dict[str, float] | None = None,
             btc_move30: float | None = None, btc_moves: dict[int, float | None] | None = None) -> None:
    """Record a simulated copy of Terry's first call for this window, once."""
    from pmus import fees

    live.want_slug = market_slug if tau >= settings.min_seconds_left else None
    call = live.call
    if not call or call["slug"] != market_slug or tau < settings.min_seconds_left:
        return
    if ledger.terry_sim(market_slug) is not None:
        return
    side = call["side"]
    price = quote.up_ask if side == "Up" else quote.down_ask
    bought = price is not None and settings.price_min <= price <= settings.price_max
    qty = float(settings.shares)
    if bought and price * qty > settings.max_trade_usd:
        qty = float(int(settings.max_trade_usd / price))
    ledger.terry_sim_insert(market_slug=market_slug, window_slug=wslug, side=side, seen_at=call["seen_at"],
                            ts=now, tau=tau, price=price, qty=qty if bought else 0.0,
                            fee_usd=fees.taker_fee_usd(qty, price, fee_rate) if bought else 0.0,
                            bought=1 if bought else 0, own_chance=(chances or {}).get(side),
                            move30=None if btc_move30 is None else (btc_move30 if side == "Up" else -btc_move30),
                            **{f"move{k}": (None if v is None else (v if side == "Up" else -v))
                               for k, v in (btc_moves or {}).items()})


# Skip rules tried on the same calls (Luke, 2026-12-11): copy only when the
# bot's own chance for Terry's side beats the price plus the fee per contract
# by at least this much.
OWN_EDGE_FILTERS = (0.02, 0.04)


def _own_edge(r: dict[str, Any]) -> float | None:
    if r.get("own_chance") is None or not r.get("qty"):
        return None
    return float(r["own_chance"]) - float(r["price"]) - float(r["fee_usd"]) / float(r["qty"])


def sim_summary(ledger) -> dict[str, Any]:
    out = _sim_summary(ledger.terry_sims())
    out["filters"] = [{"edge": e, **_sim_summary([r for r in ledger.terry_sims()
                                                 if not r["bought"] or ((_own_edge(r) or -1) >= e)])}
                      for e in OWN_EDGE_FILTERS]
    return out


def _sim_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    from pmus.bands import VERDICT_TRADES, VERDICT_Z, _verdict

    calls = len(rows)
    settled = [r for r in rows if r["bought"] and r["pnl_usd"] is not None]
    v = _verdict([float(r["pnl_usd"]) for r in settled])
    contracts = sum(float(r["qty"]) for r in settled)
    need = (sum(float(r["qty"]) * float(r["price"]) + float(r["fee_usd"]) for r in settled) / contracts
            if contracts else None)
    return {**v, "calls": calls, "outside_range": sum(1 for r in rows if not r["bought"]),
            "won": round(sum(1 for r in settled if r["outcome"] == r["side"]) / len(settled), 4) if settled else None,
            "break_even": round(need, 4) if need is not None else None,
            "avg_price": round(sum(float(r["price"]) for r in settled) / len(settled), 4) if settled else None,
            "open": sum(1 for r in rows if r["bought"] and r["pnl_usd"] is None),
            "verdict": ("ready: the evidence supports copying Terry (your call)" if v["ready"] else
                        f"not yet: needs {VERDICT_TRADES}+ settled, profit above zero and z ≥ {VERDICT_Z:.0f}")}


# Idea 14: the real-money "late calls only" rule uses the same line as the
# simulation (sims.LATE_CALL_TAU).
TERRY_LATE_SECONDS = 120.0


def decision(call: dict[str, Any] | None, market_slug: str, quote, tau: float, settings, now: float):
    """The real-money copy of Terry's first call: same rule as the simulation."""
    from pmus.strategy import Decision

    if not call or call["slug"] != market_slug:
        return Decision("skip", "copy Terry: no call yet for this window")
    seen = call.get("seen_at")
    if seen is not None and now - float(seen) > 60:
        return Decision("skip", "copy Terry: the call was seen too long ago")
    if tau < settings.min_seconds_left:
        return Decision("skip", f"copy Terry: only {int(tau)}s left")
    if getattr(settings, "terry_late_only", False):
        # Idea 14: only calls that came with 2 minutes or less left (time left
        # when the bot first saw the call, as in the simulation).
        tau_seen = tau + (now - float(seen)) if seen is not None else tau
        if tau_seen > TERRY_LATE_SECONDS:
            return Decision("skip", f"copy Terry: his call came with {int(tau_seen)}s left; "
                                    f"late calls only ({int(TERRY_LATE_SECONDS)}s or less)")
    side = call["side"]
    price = quote.up_ask if side == "Up" else quote.down_ask
    if price is None:
        return Decision("skip", f"copy Terry: no {side} price")
    if not settings.price_min <= price <= settings.price_max:
        return Decision("skip", f"copy Terry: {side} costs {price * 100:.0f}¢, outside "
                                f"{settings.price_min * 100:.0f}–{settings.price_max * 100:.0f}¢")
    limit = min(round(price + settings.slippage, 2), settings.price_max)
    return Decision("buy", f"copying Terry's first call: {side} at {price * 100:.0f}¢ (limit {limit * 100:.0f}¢)",
                    side=side, price=price, yes_price=price if side == "Up" else round(1 - price, 6),
                    book_side="BID" if side == "Up" else "ASK", limit=limit,
                    yes_limit=limit if side == "Up" else None)
