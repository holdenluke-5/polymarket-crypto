"""Daily check-in summary for the paper bot (``GET /api/checkin``, 2026-12-08).

The scheduled daily review used to piece its message together from
``/api/simple`` with a long prompt that went stale whenever the screen changed
(fee rate, spending cap, number of strategies). This endpoint does the
arithmetic here instead and returns short plain-English lines, problems
first, so the check-in only has to read and relay them:

- whether the bot is running, and any PC sleep in the last 24 hours;
- entries refused by a safety limit in the last 24 hours, by reason;
- balance against the $500 practice baseline ($506.77 at the 2026-11-18 switch);
- trades and profit after fees in the last 24 hours;
- strategies beyond luck, and the named candidate's progress;
- the Polymarket US comparison (polymarket_bot/us_venue.py).

Read-only: nothing here touches trading or settings.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from typing import Any

from db import connect
from polymarket_exec.ops.dashboard import simple_view as sv

# The practice balance right after the 2026-11-18 switch to $500.
BASELINE_USD = 506.77
LOW_CASH_USD = 200.0
DAY_SECONDS = 86_400


async def load_blocks(now: float) -> list[str]:
    """Plain-English reasons of paper entries refused in the last 24 hours."""
    since = datetime.fromtimestamp(now - DAY_SECONDS, UTC).isoformat(timespec="seconds")
    async with connect() as db:
        async with db.execute(
            "SELECT error FROM live_orders WHERE mode = 'paper' AND status = 'BLOCKED' "
            "AND created_at >= ?",
            (since,),
        ) as cur:
            rows = await cur.fetchall()
    return [sv.block_reason_plain(r["error"]) for r in rows]


async def load_day(now: float) -> list[float]:
    """After-fee profit of each trade opened in the last 24 hours and settled or sold."""
    since = datetime.fromtimestamp(now - DAY_SECONDS, UTC).isoformat(timespec="seconds")
    async with connect() as db:
        async with db.execute(
            "SELECT pnl_usd FROM (" + sv._CLOSED_SQL + ") WHERE opened_at >= ?", (since,)
        ) as cur:
            rows = await cur.fetchall()
    return [float(r["pnl_usd"] or 0.0) for r in rows]


def _money(x: float) -> str:
    return ("-" if x < 0 else "+") + f"${abs(x):,.2f}"


def _plain(x: float) -> str:
    return f"${x:,.2f}"


def summarize(
    payload: dict[str, Any],
    blocks: list[str],
    day: list[float],
    *,
    now: float,
    us: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the check-in (pure). ``payload`` is /api/simple's JSON."""
    problems: list[str] = []
    lines: list[str] = []
    bot = payload.get("bot") or {}
    wallet = payload.get("wallet") or {}
    uptime = payload.get("uptime") or {}
    rules = payload.get("rules") or {}

    if bot.get("mode") != "paper":
        problems.append(f"The bot is in {bot.get('mode')} mode, not paper.")
    if bot.get("state") != "running":
        problems.append("The bot is stopped. Press Start on the screen to resume paper trading.")
    if uptime.get("loop_stalled"):
        problems.append("The trading loop has stopped responding; the app restarts it on its own.")
    asleep = float(uptime.get("asleep_last_24h_s") or 0.0)
    if asleep >= 60:
        problems.append(
            f"The PC slept {asleep / 3600:.1f} hours in the last day "
            f"({int(uptime.get('sleeps_last_24h') or 0)} times), so the bot missed trades then."
        )
    if blocks:
        top = Counter(blocks).most_common(2)
        reasons = "; ".join(f"{n} because {r.rstrip('.')}" for r, n in top)
        problems.append(f"{len(blocks)} trades were refused by a safety limit in the last day: {reasons}.")
    cash = wallet.get("cash_usd")
    if cash is not None and cash < LOW_CASH_USD:
        problems.append(f"Cash is down to {_plain(cash)}; 5 shares a trade would be safer.")
    if rules.get("trade_shares") is None:
        problems.append("Trade size is a dollar range, which the $3-a-trade limit blocks; set shares in Settings.")

    equity = wallet.get("equity_usd")
    if equity is not None:
        lines.append(
            f"Practice balance {_plain(equity)}, {_money(equity - float(wallet.get('initial_usd') or 0))} "
            f"after fees since it started ({(wallet.get('pnl_pct') or 0) * 100:+.1f}%); "
            f"{_money(equity - BASELINE_USD)} since the switch to $500."
        )

    if day:
        won = sum(1 for x in day if x > 0)
        lines.append(f"Last 24 hours: {len(day)} trades, {won} won, {_money(sum(day))} after fees.")
    else:
        lines.append("No finished trades in the last 24 hours.")

    acc = payload.get("accuracy") or {}
    won_rate, paid = acc.get("won"), acc.get("price_paid")
    if won_rate is not None and paid is not None:
        fee = float(rules.get("fee_rate") or sv.TAKER_FEE_RATE)
        need = paid + fee * paid * (1 - paid)
        lines.append(
            f"Wins {won_rate * 100:.1f}% of trades at an average {paid * 100:.0f}¢; "
            f"break-even after fees is {need * 100:.1f}%."
        )

    strategies = payload.get("strategies") or []
    beyond = [s for s in strategies if s.get("verdict") in ("ahead", "behind")]
    z = payload.get("strategy_band_z")
    if beyond:
        for s in beyond:
            lines.append(
                f"{s['name']} is {s['verdict']} by more than luck: {s['trades']} trades, "
                f"{_money(s['per_trade_usd'])} ± {_plain(s['per_trade_range_usd'])} a trade at 5 shares."
            )
    else:
        active = sum(1 for s in strategies if s.get("verdict") != "retired")
        lines.append(f"None of the {active} active strategies has beaten luck yet (strict band, z = {z}).")
    main = next((s for s in strategies if s.get("id") == "main"), None)
    if main and main.get("per_trade_usd") is not None and main.get("per_trade_range_usd") is not None:
        lines.append(
            f"This bot: {main['trades']} trades in {main['windows']} windows, "
            f"{_money(main['per_trade_usd'])} ± {_plain(main['per_trade_range_usd'])} a trade "
            "(trades in one window counted as one bet)."
        )
    cand = payload.get("candidate")
    if cand:
        if cand.get("verdict") == "too_early":
            lines.append(
                f"Named candidate \"{cand['name']}\": {cand['trades']} of {sv.STRATEGY_MIN_TRADES} "
                "trades needed since it was named."
            )
        else:
            word = {"ahead": "ahead by more than luck", "behind": "behind by more than luck",
                    "luck": "within luck"}.get(cand["verdict"], cand["verdict"])
            lines.append(
                f"Named candidate \"{cand['name']}\": {word} after {cand['trades']} trades since it was named, "
                f"{_money(cand['per_trade_usd'])} ± {_plain(cand['per_trade_range_usd'])} a trade."
            )

    us_out: dict[str, Any] | None = None
    if us is not None:
        us_out = us
        if not us.get("enabled", True):
            lines.append("Polymarket US comparison is turned off.")
        elif not us.get("windows_logged"):
            problems.append("Polymarket US prices aren't being logged yet"
                            + (f" (last error: {us['last_error']})." if us.get("last_error") else "."))
        else:
            if us.get("last_quote_ts") and now - float(us["last_quote_ts"]) > 600:
                problems.append("Polymarket US prices stopped logging more than 10 minutes ago"
                                + (f" ({us['last_error']})." if us.get("last_error") else "."))
            if us.get("checked"):
                lines.append(
                    f"Polymarket US check: {us['checked']} of the bot's trades lined up. At US prices the "
                    f"same trades made {_money(us['same_trade_us_pnl_usd'])} vs {_money(us['intl_pnl_usd'])} "
                    f"here (5 shares each); {us['would_trade']} would still have cleared the edge rule there "
                    f"({_money(us['would_trade_us_pnl_usd'])})."
                )
            else:
                lines.append(f"Polymarket US check: {us['windows_resolved']} windows logged, "
                             "no bot trades lined up yet.")
            if us.get("outcome_compared"):
                lines.append(
                    f"Results disagreed between the two markets in {us['outcome_disagree']} of "
                    f"{us['outcome_compared']} traded windows (different price sources)."
                )

    return {
        "generated_ts": now,
        "ok": not problems,
        "problems": problems,
        "lines": lines,
        "blocked_24h": len(blocks),
        "us_venue": us_out,
    }
