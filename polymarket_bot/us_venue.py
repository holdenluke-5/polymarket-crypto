"""Read-only Polymarket US price log for the BTC 5-minute windows (2026-12-08).

The bot models Polymarket's international BTC Up/Down markets, which settle on
Chainlink. The US-legal venue (Polymarket US) lists the same 5-minute windows
but settles on CF Benchmarks' Bitcoin Real-Time Index (BRTI) and has its own
order book and fee coefficient. Before any real money, this module checks
whether the bot's edge would carry over there.

What it does, and only this:
- every ``POLL_SECONDS`` it reads the current window's best bid/ask from the
  public gateway (no account, no key, no orders) into ``us_venue_quotes``;
- after a window ends it reads the window's US result (price to beat,
  settlement price, Up/Down) and fee coefficient into ``us_venue_windows``.

``report`` (used by the simple screen and the check-in) then lines the bot's
own paper trades up against the US quote at the same moment and the US
result. Always-on from the dashboard lifespan, like the regime monitor;
``US_VENUE_SHADOW=off`` disables it. Nothing on the trading path reads it.
"""

from __future__ import annotations

import asyncio
import math
import os
import time
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog

from db import connect, utc_now_iso

log = structlog.get_logger()

GATEWAY = "https://gateway.polymarket.us"
POLL_SECONDS = 10.0
WINDOW_SECONDS = 300
# A window's US result is read this long after it ends, then retried each
# cycle for up to RESOLVE_GIVE_UP_S before it is recorded as unresolved.
RESOLVE_AFTER_S = 60
RESOLVE_GIVE_UP_S = 1800
# A bot trade is matched to the US quote no further than this from its entry.
MATCH_SECONDS = 15.0

_state: dict[str, Any] = {"last_error": None, "last_error_ts": None, "last_quote_ts": None}


def enabled() -> bool:
    return os.environ.get("US_VENUE_SHADOW", "on").strip().lower() not in {"off", "0", "false", "no"}


def window_start(now: float, seconds: int = WINDOW_SECONDS) -> int:
    return int(now // seconds) * seconds


def intl_slug(start_ts: int) -> str:
    """The international window slug the bot journals (btc-updown-5m-<epoch>)."""
    return f"btc-updown-5m-{start_ts}"


def us_event_slug(start_ts: int) -> str:
    """Polymarket US event slug for the same window, e.g. btc-updown-5m-2026-12-08-0715z."""
    d = datetime.fromtimestamp(start_ts, UTC)
    return f"btc-updown-5m-{d:%Y-%m-%d-%H%M}z"


def _px(obj: Any) -> float | None:
    """A gateway money value ({"value": "0.19", ...}) as a float, or None."""
    if isinstance(obj, dict):
        obj = obj.get("value")
    try:
        value = float(obj)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def parse_event(payload: dict[str, Any]) -> dict[str, Any] | None:
    """The window's market from an /v1/events/slug/<slug> response."""
    event = payload.get("event") if isinstance(payload, dict) else None
    markets = (event or {}).get("markets") or []
    if not markets:
        return None
    m = markets[0]
    terms = m.get("assetPriceTerms") or {}
    outcome = None
    if str(m.get("status")) == "MARKET_STATUS_RESOLVED":
        for side in m.get("marketSides") or []:
            if _px(side.get("price")) == 1.0:
                outcome = "Up" if side.get("long") else "Down"
        if outcome is None:
            settle, ptb = _px(terms.get("settlementPrice")), _px(terms.get("priceToBeat"))
            if settle is not None and ptb is not None:
                outcome = "Up" if settle >= ptb else "Down"
    return {
        "us_slug": m.get("slug"),
        "status": m.get("status"),
        "fee_coef": _px(m.get("feeCoefficient")),
        "price_to_beat": _px(terms.get("priceToBeat")),
        "settle_price": _px(terms.get("settlementPrice")),
        "outcome": outcome,
    }


def parse_bbo(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Up/Down bid and ask from an /v1/markets/<slug>/bbo response.

    The market is one Yes(=Up) contract: buying Down is selling Up, so the
    Down ask is 1 - Up bid (the gateway's ``shortQuote``) and the Down bid is
    1 - Up ask.
    """
    data = payload.get("marketData") if isinstance(payload, dict) else None
    if not data or data.get("state") != "MARKET_STATE_OPEN":
        return None
    up_bid, up_ask = _px(data.get("bestBid")), _px(data.get("bestAsk"))
    return {
        "up_bid": up_bid,
        "up_ask": up_ask,
        "down_bid": None if up_ask is None else round(1.0 - up_ask, 4),
        "down_ask": _px(data.get("shortQuote")) if up_bid is None else round(1.0 - up_bid, 4),
        "bid_depth": _px(data.get("bidDepth")),
        "ask_depth": _px(data.get("askDepth")),
    }


# The gateway is behind a CDN that caches answers for up to 30 s
# ("Cache-Control: public, max-age=30"; Age up to 29 seen 2026-12-08), far too
# old for a 5-minute market. A unique query string fetches from the exchange;
# a quote whose answer still reports an Age above this is not recorded.
MAX_QUOTE_AGE_S = 3.0
FRESH_KEY = "us_venue.fresh_since"


async def _get_json(client: httpx.AsyncClient, path: str) -> tuple[int, Any]:
    sep = "&" if "?" in path else "?"
    resp = await client.get(f"{GATEWAY}{path}{sep}fresh={int(time.time() * 1000)}")
    if resp.status_code != 200:
        return resp.status_code, None
    try:
        age = float(resp.headers.get("age") or 0.0)
    except ValueError:
        age = 0.0
    if age > MAX_QUOTE_AGE_S and path.endswith("/bbo"):
        _note_error("bbo", f"cached answer {age:.0f}s old for {path}")
        return 0, None
    return 200, resp.json()


def _note_error(where: str, exc: Exception | str) -> None:
    text = f"{where}: {exc}"
    _state["last_error"], _state["last_error_ts"] = text[:300], time.time()
    log.warning("us_venue.error", where=where, error=str(exc)[:300])


_markets: dict[int, dict[str, Any]] = {}


async def _market_for(client: httpx.AsyncClient, start_ts: int, now: float) -> dict[str, Any] | None:
    """The window's US market (cached; re-read until its price to beat appears)."""
    cached = _markets.get(start_ts)
    if cached and (cached.get("price_to_beat") is not None or now - cached["read_at"] < 60):
        return cached
    status, payload = await _get_json(client, f"/v1/events/slug/{us_event_slug(start_ts)}")
    if status != 200:
        _note_error("event", f"HTTP {status} for {us_event_slug(start_ts)}")
        return cached
    parsed = parse_event(payload)
    if parsed is None:
        _note_error("event", f"no market in {us_event_slug(start_ts)}")
        return cached
    parsed["read_at"] = now
    _markets[start_ts] = parsed
    for old in [k for k in _markets if k < start_ts - 3 * WINDOW_SECONDS]:
        _markets.pop(old, None)
    return parsed


async def record_quote(client: httpx.AsyncClient, now: float | None = None) -> bool:
    """Journal one US quote for the current window. True when a row was written."""
    now = time.time() if now is None else now
    start = window_start(now)
    market = await _market_for(client, start, now)
    if not market or not market.get("us_slug"):
        return False
    status, payload = await _get_json(client, f"/v1/markets/{market['us_slug']}/bbo")
    if status != 200:
        if status:  # 0 = a stale cached answer, already noted
            _note_error("bbo", f"HTTP {status} for {market['us_slug']}")
        return False
    quote = parse_bbo(payload)
    if quote is None:
        return False
    async with connect() as db:
        await db.execute(
            "INSERT OR IGNORE INTO us_venue_windows(window_slug, us_slug, start_ts, price_to_beat, fee_coef) "
            "VALUES (?, ?, ?, ?, ?)",
            (intl_slug(start), market["us_slug"], start, market.get("price_to_beat"),
             market.get("fee_coef")),
        )
        if market.get("price_to_beat") is not None:
            await db.execute(
                "UPDATE us_venue_windows SET price_to_beat = ? "
                "WHERE window_slug = ? AND price_to_beat IS NULL",
                (market["price_to_beat"], intl_slug(start)),
            )
        await db.execute(
            "INSERT INTO us_venue_quotes(window_slug, us_slug, created_at, ts, remaining_s, "
            "up_bid, up_ask, down_bid, down_ask, bid_depth, ask_depth) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (intl_slug(start), market["us_slug"], utc_now_iso(), now,
             start + WINDOW_SECONDS - now, quote["up_bid"], quote["up_ask"],
             quote["down_bid"], quote["down_ask"], quote["bid_depth"], quote["ask_depth"]),
        )
        await db.commit()
    _state["last_quote_ts"] = now
    return True


async def resolve_due(client: httpx.AsyncClient, now: float | None = None) -> int:
    """Read the US result of windows that have ended. Returns how many resolved."""
    now = time.time() if now is None else now
    async with connect() as db:
        async with db.execute(
            "SELECT window_slug, start_ts, attempts FROM us_venue_windows "
            "WHERE outcome IS NULL AND resolved_at IS NULL AND start_ts + ? <= ? "
            "ORDER BY start_ts LIMIT 20",
            (WINDOW_SECONDS + RESOLVE_AFTER_S, now),
        ) as cur:
            due = [dict(r) for r in await cur.fetchall()]
    done = 0
    for row in due:
        start = int(row["start_ts"])
        error: str | None = None
        parsed = None
        try:
            status, payload = await _get_json(client, f"/v1/events/slug/{us_event_slug(start)}")
            parsed = parse_event(payload) if status == 200 else None
            if status != 200:
                error = f"HTTP {status}"
        except httpx.HTTPError as exc:
            error = str(exc)[:200]
        give_up = now - (start + WINDOW_SECONDS) > RESOLVE_GIVE_UP_S
        async with connect() as db:
            if parsed and parsed.get("outcome"):
                await db.execute(
                    "UPDATE us_venue_windows SET outcome = ?, settle_price = ?, "
                    "price_to_beat = COALESCE(?, price_to_beat), fee_coef = COALESCE(?, fee_coef), "
                    "resolved_at = ?, attempts = attempts + 1, last_error = NULL WHERE window_slug = ?",
                    (parsed["outcome"], parsed.get("settle_price"), parsed.get("price_to_beat"),
                     parsed.get("fee_coef"), utc_now_iso(), row["window_slug"]),
                )
                done += 1
            else:
                await db.execute(
                    "UPDATE us_venue_windows SET attempts = attempts + 1, last_error = ?, "
                    "resolved_at = ? WHERE window_slug = ?",
                    (error or "not resolved yet", utc_now_iso() if give_up else None,
                     row["window_slug"]),
                )
                if give_up:
                    _note_error("resolve", f"{row['window_slug']} unresolved after 30 min")
            await db.commit()
    return done


async def run_forever(stop_event: asyncio.Event | None = None) -> None:
    """Poll until ``stop_event`` is set. A failed cycle never kills the task."""
    if not enabled():
        log.info("us_venue.disabled")
        return
    from db import get_config, set_config

    try:
        if not await get_config(FRESH_KEY):
            await set_config(FRESH_KEY, str(int(time.time())))
    except Exception as exc:  # noqa: BLE001 - logging must never stop
        _note_error("config", exc)
    async with httpx.AsyncClient(timeout=8.0, headers={"Accept": "application/json"}) as client:
        while stop_event is None or not stop_event.is_set():
            try:
                await record_quote(client)
                await resolve_due(client)
            except Exception as exc:  # noqa: BLE001 — logging must never stop
                _note_error("cycle", exc)
            await asyncio.sleep(POLL_SECONDS)


# ---------------------------------------------------------------------------
# Comparison report
# ---------------------------------------------------------------------------

def taker_fee(price: float, coef: float) -> float:
    """Fee per share at ``price`` with the venue's coefficient: coef*p*(1-p)."""
    return coef * price * (1.0 - price)


def compare(
    trades: list[dict[str, Any]],
    quotes: dict[str, list[tuple[float, float | None, float | None]]],
    windows: dict[str, dict[str, Any]],
    intl_ref: dict[str, float],
    *,
    edge_min: float,
    shares: float = 5.0,
    default_coef: float,
) -> dict[str, Any]:
    """Line the bot's trades up against Polymarket US (pure; see ``report``).

    ``trades``: closed bot trades with window_slug, side, opened_ts, entry_price,
    chance (the bot's chance for its side) and intl_pnl (after fees, per
    ``shares``). ``quotes``: per window, (ts, up_ask, down_ask) sorted by ts.
    ``windows``: per window, the US outcome/price_to_beat/fee_coef.
    ``intl_ref``: the bot's own price to beat per window.
    """
    resolved = {k: w for k, w in windows.items() if w.get("outcome") in ("Up", "Down")}
    out: dict[str, Any] = {
        "windows_logged": len(windows),
        "windows_resolved": len(resolved),
        "checked": 0,
        "intl_pnl_usd": 0.0,
        "same_trade_us_pnl_usd": 0.0,
        "would_trade": 0,
        "would_trade_us_pnl_usd": 0.0,
        "would_trade_wins": 0,
        "us_price_higher": 0,
        "avg_price_gap": None,
        "outcome_disagree": 0,
        "outcome_compared": 0,
        "avg_ptb_gap_usd": None,
        "fee_coef": None,
    }
    gaps: list[float] = []
    ptb_gaps: list[float] = []
    coefs = [w["fee_coef"] for w in resolved.values() if w.get("fee_coef") is not None]
    out["fee_coef"] = coefs[-1] if coefs else None
    for slug, w in resolved.items():
        ref = intl_ref.get(slug)
        if ref is not None and w.get("price_to_beat") is not None:
            ptb_gaps.append(abs(float(w["price_to_beat"]) - ref))
    for t in trades:
        slug = t.get("window_slug")
        w = resolved.get(slug)
        rows = quotes.get(slug) or []
        if not w or not rows or t.get("opened_ts") is None:
            continue
        best = min(rows, key=lambda r: abs(r[0] - t["opened_ts"]))
        if abs(best[0] - t["opened_ts"]) > MATCH_SECONDS:
            continue
        side = t["side"]
        ask = best[1] if side == "Up" else best[2]
        if ask is None or not (0.0 < ask < 1.0):
            continue
        coef = w.get("fee_coef") if w.get("fee_coef") is not None else default_coef
        won = w["outcome"] == side
        us_pnl = shares * ((1.0 if won else 0.0) - ask - taker_fee(ask, coef))
        out["checked"] += 1
        out["intl_pnl_usd"] += t.get("intl_pnl") or 0.0
        out["same_trade_us_pnl_usd"] += us_pnl
        gaps.append(ask - float(t["entry_price"]))
        if ask > float(t["entry_price"]):
            out["us_price_higher"] += 1
        intl_won = t.get("intl_won")
        if intl_won is not None:
            out["outcome_compared"] += 1
            if bool(intl_won) != won:
                out["outcome_disagree"] += 1
        chance = t.get("chance")
        if chance is not None and chance - ask - taker_fee(ask, coef) >= edge_min:
            out["would_trade"] += 1
            out["would_trade_us_pnl_usd"] += us_pnl
            out["would_trade_wins"] += 1 if won else 0
    if gaps:
        out["avg_price_gap"] = round(sum(gaps) / len(gaps), 4)
    if ptb_gaps:
        out["avg_ptb_gap_usd"] = round(sum(ptb_gaps) / len(ptb_gaps), 2)
    for k in ("intl_pnl_usd", "same_trade_us_pnl_usd", "would_trade_us_pnl_usd"):
        out[k] = round(out[k], 2)
    out["last_quote_ts"] = _state.get("last_quote_ts")
    out["last_error"] = _state.get("last_error")
    out["last_error_ts"] = _state.get("last_error_ts")
    out["enabled"] = enabled()
    return out


def _iso_ts(value: Any) -> float | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()


async def report(*, edge_min: float, default_coef: float, shares: float = 5.0) -> dict[str, Any]:
    """Read the log and the bot's trades since fresh logging started, and compare.

    Quotes logged before ``us_venue.fresh_since`` came through the CDN cache
    (up to 30 s old) and are left out.
    """
    from db import get_config

    try:
        fresh_since = int(await get_config(FRESH_KEY) or 0)
    except (TypeError, ValueError):
        fresh_since = 0
    async with connect() as db:
        async with db.execute(
            "SELECT window_slug, price_to_beat, outcome, fee_coef, start_ts FROM us_venue_windows "
            "WHERE start_ts >= ?", (fresh_since,),
        ) as cur:
            windows = {r["window_slug"]: dict(r) for r in await cur.fetchall()}
        if not windows:
            return compare([], {}, {}, {}, edge_min=edge_min, default_coef=default_coef)
        first = min(int(w["start_ts"]) for w in windows.values())
        since = datetime.fromtimestamp(first, UTC).isoformat(timespec="seconds")
        async with db.execute(
            "SELECT window_slug, ts, up_ask, down_ask FROM us_venue_quotes "
            "WHERE ts >= ? ORDER BY window_slug, ts", (first,),
        ) as cur:
            quotes: dict[str, list[tuple[float, float | None, float | None]]] = {}
            for r in await cur.fetchall():
                quotes.setdefault(r["window_slug"], []).append((r["ts"], r["up_ask"], r["down_ask"]))
        async with db.execute(
            "SELECT p.window_slug, p.side, p.opened_at, p.entry_price, p.edge, p.shares, "
            "       p.exit_price, x.transaction_type AS exit_type, "
            "       x.amount_usd + b.amount_usd - b.fee_usd - x.fee_usd AS pnl_usd "
            "  FROM paper_positions p "
            "  JOIN paper_wallet_transactions b ON b.position_id = p.position_id "
            "       AND b.transaction_type = 'BUY' "
            "  JOIN paper_wallet_transactions x ON x.position_id = p.position_id "
            "       AND x.transaction_type IN ('SELL', 'SETTLEMENT') "
            " WHERE p.opened_at >= ? AND p.window_slug LIKE 'btc-updown-5m-%'",
            (since,),
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        async with db.execute(
            "SELECT window_slug, reference_price, MAX(id) AS last_id FROM paper_ticks "
            "WHERE window_slug IN (SELECT window_slug FROM us_venue_windows) "
            "  AND reference_price > 0 GROUP BY window_slug",
        ) as cur:
            intl_ref = {r["window_slug"]: float(r["reference_price"]) for r in await cur.fetchall()}
    trades = []
    for r in rows:
        shares_held = float(r.get("shares") or 0.0)
        if shares_held <= 0 or r.get("entry_price") is None:
            continue
        settled = r.get("exit_type") == "SETTLEMENT" and r.get("exit_price") in (0.0, 1.0)
        trades.append({
            "window_slug": r["window_slug"],
            "side": r["side"],
            "opened_ts": _iso_ts(r["opened_at"]),
            "entry_price": float(r["entry_price"]),
            "chance": (float(r["entry_price"]) + float(r["edge"])) if r.get("edge") is not None else None,
            "intl_pnl": float(r["pnl_usd"] or 0.0) * shares / shares_held,
            "intl_won": (r["exit_price"] == 1.0) if settled else None,
        })
    return compare(trades, quotes, windows, intl_ref, edge_min=edge_min,
                   default_coef=default_coef, shares=shares)
