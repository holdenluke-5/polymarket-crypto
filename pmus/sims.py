"""More simulated strategies, and one table of every simulation (Luke, 2026-12-11).

Nothing here trades. Two kinds of rule:

Run live, every window (table ``sim_trades``, one row per rule per window):

- ``wait{1,2,3}_fb`` (idea 7): when Terry's first call is copied in the
  simulation, post a waiting buy 1/2/3c under the price the copy paid. It
  fills (no fee: a maker order) if the ask for that side drops to the limit;
  after 30 s unfilled, buy at the ask with the taker fee instead (if 50-95c
  and 30+ s left).
- ``wait{1,2,3}`` (idea 8; ``wait3`` is "78c call, order at 75c"): the same
  waiting order with no fallback. Gone with under 60 s left, as real resting
  orders are.
- ``terry_last`` (idea 16): with 45-90 s left, buy Terry's CURRENT lean for
  the window (his "last" call so far) at the ask, if 50-95c.
- ``late_fav`` (idea 17): with 20-45 s left, buy the favourite at the ask if
  it costs 90-98c.
- ``fast_move`` (idea 18): with 60+ s left, when Bitcoin moved at least
  ``FAST_Z`` standard deviations in the last 10 s and the bot's own chance for
  that direction beats the ask plus the fee by 2c+, buy that side at the ask.

Fills assume the quoted ask (and, for waiting orders, a fill as soon as the
ask touches the limit), so they're on the optimistic side.

Filters on the copied-Terry calls already recorded (terry_sims), so they score
every call since that simulation began, not just new ones:

- ``with_move`` (idea 22): only when Bitcoin moved Terry's way in the 30 s
  before the call (recorded exactly from now on; older calls judged from the
  15-second decision log), with ``against_move`` beside it for comparison,
  and ``with_move5`` ... ``with_move25``: the same over 5-25 s (new calls only).
- ``down_only`` (idea 9), ``evening`` (idea 10: 8 PM-midnight on this PC's
  clock), ``p70_80`` (idea 11), ``late_call`` (idea 14: call copied with 2
  minutes or less left), ``calm`` (idea 19: skip calls when Bitcoin's
  volatility was in the top 20% of the last week, a stand-in for news), and
  ``size_up`` (idea 20: 4 contracts on late calls, 2 otherwise).
"""

from __future__ import annotations

import math
import time
from typing import Any

from pmus import fees

WAIT_STEPS = (1, 2, 3)
WAIT_FALLBACK_SECONDS = 30.0
WAIT_LAST_TAU = 60.0          # waiting orders gone with under this left
LAST_TAU = (45.0, 90.0)       # terry_last: buy his current lean in this range
LATE_TAU = (20.0, 45.0)       # late_fav
LATE_PRICE = (0.90, 0.98)
FAST_SECONDS = 10.0
FAST_Z = 2.5
FAST_EDGE = 0.02
LATE_CALL_TAU = 120.0
MOVE_SECONDS = 30.0           # idea 22: Bitcoin's move over this long before the call
MOVE_SHORT = (5, 10, 15, 20, 25)   # the same check over shorter spans (recorded from 2026-12-12)
CALM_QUANTILE = 0.80
EVENING_HOURS = (20, 24)

LIVE_RULES: dict[str, tuple[str, str]] = {
    "wait1_fb": ("7", "Copy Terry with a waiting order 1¢ under, then buy at the ask after 30 s"),
    "wait2_fb": ("7", "Copy Terry with a waiting order 2¢ under, then buy at the ask after 30 s"),
    "wait3_fb": ("7", "Copy Terry with a waiting order 3¢ under, then buy at the ask after 30 s"),
    "wait1": ("8", "Copy Terry with only a waiting order 1¢ under"),
    "wait2": ("8", "Copy Terry with only a waiting order 2¢ under"),
    "wait3": ("8", "Copy Terry with only a waiting order 3¢ under (78¢ call → 75¢ order)"),
    "terry_last": ("16", "Copy Terry's latest call with 45–90 s left"),
    "late_fav": ("17", "Buy the favourite at 90–98¢ with 20–45 s left"),
    "fast_move": ("18", "Fast Bitcoin move + the bot's chance beats the ask"),
}


def _side_ask(quote, side: str) -> float | None:
    return quote.up_ask if side == "Up" else quote.down_ask


def _buy_row(rule: str, *, wslug: str, market_slug: str, start: int, side: str, price: float, qty: float,
             fee_rate: float, now: float, tau: float, how: str = "taker") -> dict[str, Any]:
    fee = fees.taker_fee_usd(qty, price, fee_rate) if how == "taker" else 0.0
    return dict(rule=rule, window_slug=wslug, market_slug=market_slug, window_start=start, side=side,
                qty=qty, price=price, fee_usd=fee, state="filled", how=how, posted_ts=now, ts=now, tau=tau)


def _qty(settings, price: float) -> float:
    qty = float(settings.shares)
    if price * qty > settings.max_trade_usd:
        qty = float(int(settings.max_trade_usd / price))
    return qty


def step(ledger, settings, *, wslug: str, market_slug: str, start: int, tau: float, quote,
         fee_rate: float, now: float, terry_live=None, chances: dict[str, float] | None = None,
         move_z: float | None = None) -> None:
    """One cycle of every live rule. ``chances``/``move_z`` are None in the last minute."""
    if quote is None:
        return
    have = {r["rule"]: r for r in ledger.sim_rows(wslug)}
    pmin, pmax = settings.price_min, settings.price_max

    # -- waiting orders on the copied Terry call -----------------------------------
    copied = ledger.terry_sim(market_slug)
    if copied and copied["bought"] and copied["price"] is not None:
        for k in WAIT_STEPS:
            for fb in (True, False):
                rule = f"wait{k}" + ("_fb" if fb else "")
                row = have.get(rule)
                if row is None:
                    if tau < WAIT_LAST_TAU:
                        continue
                    limit = round(float(copied["price"]) - k / 100.0, 4)
                    ledger.sim_insert(rule=rule, window_slug=wslug, market_slug=market_slug, window_start=start,
                                      side=copied["side"], qty=float(copied["qty"]), price=limit, fee_usd=0.0,
                                      state="waiting", how=None, posted_ts=now, ts=None, tau=tau)
                    continue
                if row["state"] != "waiting":
                    continue
                ask = _side_ask(quote, row["side"])
                if ask is not None and ask <= float(row["price"]) + 1e-9 and tau >= 10:
                    ledger.sim_update(row["id"], state="filled", how="maker", ts=now, tau=tau)
                elif fb and now - float(row["posted_ts"]) >= WAIT_FALLBACK_SECONDS:
                    if ask is not None and pmin <= ask <= pmax and tau >= 30:
                        ledger.sim_update(row["id"], state="filled", how="taker", price=ask, ts=now, tau=tau,
                                          fee_usd=fees.taker_fee_usd(float(row["qty"]), ask, fee_rate))
                    else:
                        ledger.sim_update(row["id"], state="gone", ts=now, tau=tau)
                elif tau < WAIT_LAST_TAU:
                    ledger.sim_update(row["id"], state="gone", ts=now, tau=tau)

    # -- Terry's latest call late in the window --------------------------------------
    late = getattr(terry_live, "late", None)
    if ("terry_last" not in have and late and late.get("slug") == market_slug
            and LAST_TAU[0] <= tau <= LAST_TAU[1] and now - float(late.get("seen_at") or 0) <= 30):
        ask = _side_ask(quote, late["side"])
        if ask is not None and pmin <= ask <= pmax:
            ledger.sim_insert(**_buy_row("terry_last", wslug=wslug, market_slug=market_slug, start=start,
                                         side=late["side"], price=ask, qty=_qty(settings, ask),
                                         fee_rate=fee_rate, now=now, tau=tau))

    # -- the favourite in the last 20-45 s ---------------------------------------------
    if "late_fav" not in have and LATE_TAU[0] <= tau <= LATE_TAU[1]:
        up, down = quote.up_ask, quote.down_ask
        if up is not None and down is not None:
            side, ask = ("Up", up) if up >= down else ("Down", down)
            if LATE_PRICE[0] <= ask <= LATE_PRICE[1]:
                ledger.sim_insert(**_buy_row("late_fav", wslug=wslug, market_slug=market_slug, start=start,
                                             side=side, price=ask, qty=_qty(settings, ask),
                                             fee_rate=fee_rate, now=now, tau=tau))

    # -- a fast Bitcoin move the market hasn't priced in ---------------------------------
    if "fast_move" not in have and move_z is not None and chances and tau >= settings.min_seconds_left \
            and abs(move_z) >= FAST_Z:
        side = "Up" if move_z > 0 else "Down"
        ask, chance = _side_ask(quote, side), chances.get(side)
        if ask is not None and chance is not None and pmin <= ask <= pmax:
            qty = _qty(settings, ask)
            if qty >= 1 and chance - ask - fees.fee_per_share(qty, ask, fee_rate) >= FAST_EDGE:
                ledger.sim_insert(**_buy_row("fast_move", wslug=wslug, market_slug=market_slug, start=start,
                                             side=side, price=ask, qty=qty, fee_rate=fee_rate, now=now, tau=tau))


def btc_move(spot, now: float, seconds: float) -> float | None:
    """Bitcoin's dollar move over the last ``seconds`` (up = positive), or None."""
    price_at = getattr(spot, "price_at", None)
    if price_at is None:
        return None
    p_now, p_then = price_at(now), price_at(now - seconds)
    if not p_now or not p_then:
        return None
    return round(p_now - p_then, 2)


def move_z(spot, sigma: float | None, now: float) -> float | None:
    """Bitcoin's move over the last 10 s in standard deviations, or None."""
    price_at = getattr(spot, "price_at", None)
    if price_at is None or not sigma:
        return None
    p_now, p_then = price_at(now), price_at(now - FAST_SECONDS)
    if not p_now or not p_then:
        return None
    return math.log(p_now / p_then) / (sigma * math.sqrt(FAST_SECONDS))


# ---------------------------------------------------------------------------
# One table of every simulation
# ---------------------------------------------------------------------------
def _score(pnls: list[float], wins: int, contracts: float, paid: float, open_n: int = 0) -> dict[str, Any]:
    from pmus.bands import VERDICT_TRADES, VERDICT_Z, _verdict

    v = _verdict(pnls)
    n = len(pnls)
    v.update(won=round(wins / n, 4) if n else None,
             avg_price=round(paid / contracts, 4) if contracts else None,
             open=open_n)
    if v["ready"]:
        v["verdict"] = "beating luck"
    elif n < VERDICT_TRADES:
        v["verdict"] = f"needs {VERDICT_TRADES - n} more"
    elif v["pnl_usd"] <= 0:
        v["verdict"] = "losing"
    else:
        v["verdict"] = f"profit, z under {VERDICT_Z:.0f}"
    return v


def _rows_score(rows: list[dict[str, Any]], open_n: int = 0, qty_key: str = "qty") -> dict[str, Any]:
    pnls = [float(r["pnl_usd"]) for r in rows]
    contracts = sum(float(r[qty_key]) for r in rows)
    paid = sum(float(r[qty_key]) * float(r["price"]) for r in rows)
    fees_ = sum(float(r["fee_usd"]) for r in rows)
    out = _score(pnls, sum(1 for r in rows if r["outcome"] == r["side"]), contracts, paid, open_n)
    out["break_even"] = round((paid + fees_) / contracts, 4) if contracts else None
    return out


def _sigma_cut(ledger, now: float) -> float | None:
    sigmas = ledger.recent_sigmas(now - 7 * 86400)
    if len(sigmas) < 50:
        return None
    sigmas.sort()
    return sigmas[int(CALM_QUANTILE * (len(sigmas) - 1))]


def _hour(ts: float) -> int:
    return time.localtime(ts).tm_hour


def terry_filters(ledger, settings, now: float) -> list[dict[str, Any]]:
    """Ideas 9, 10, 11, 14, 19, 20 and 28, scored on every copied Terry call."""
    rows = [r for r in ledger.terry_sims() if r["bought"]]
    settled = [r for r in rows if r["pnl_usd"] is not None]
    cut = _sigma_cut(ledger, now)
    sig = ledger.sigma_for_sims() if cut is not None else {}

    estimates = ledger.move30_estimates()
    est = sum(1 for r in rows if r.get("move30") is None and r["market_slug"] in estimates)

    def _move(r):
        return r["move30"] if r.get("move30") is not None else estimates.get(r["market_slug"])

    def _late_move(r, k):
        return _move(r) if k == 30 else r.get(f"move{k}")

    def entry(key, idea, name, keep, note=""):
        s = [r for r in settled if keep(r)]
        o = sum(1 for r in rows if r["pnl_usd"] is None and keep(r))
        return {"key": key, "idea": idea, "name": name, "kind": "Filter on Terry calls", "note": note,
                **_rows_score(s, o)}

    out = [
        entry("down_only", "9", "Copy only Terry's Down calls", lambda r: r["side"] == "Down"),
        entry("evening", "10", "Copy Terry only 8 PM–midnight (this PC's clock)",
              lambda r: EVENING_HOURS[0] <= _hour(float(r["ts"])) < EVENING_HOURS[1]),
        entry("p70_80", "11", "Copy Terry only at 70–80¢", lambda r: 0.70 <= float(r["price"]) <= 0.80),
        entry("late_call", "14", "Copy Terry only when his call comes with 2 min or less left",
              lambda r: r["tau"] is not None and float(r["tau"]) <= LATE_CALL_TAU),
        entry("with_move", "22", "Copy Terry only when Bitcoin moved his way in the 30 s before the call",
              lambda r: _move(r) is not None and _move(r) > 0,
              f"{est} older calls judged from the 15-second price log" if est else ""),
        entry("against_move", "22", "…for comparison: calls where Bitcoin moved against him",
              lambda r: _move(r) is not None and _move(r) <= 0),
        *[entry(f"with_move{k}", "22", f"…same, but Bitcoin's move over the last {k} s",
                lambda r, k=k: r.get(f"move{k}") is not None and r[f"move{k}"] > 0,
                "new calls only (recorded since 2026-12-12)") for k in MOVE_SHORT],
        # Idea 28 (Luke, 2026-12-12): idea 14's late calls AND Bitcoin moving his way.
        *[entry(f"late_move{k}", "28",
                f"Late call (2 min or less left) + Bitcoin moved his way in the last {k} s",
                lambda r, k=k: (r["tau"] is not None and float(r["tau"]) <= LATE_CALL_TAU
                                and _late_move(r, k) is not None and _late_move(r, k) > 0),
                ("older calls judged from the 15-second price log" if k == 30 and est else
                 "" if k == 30 else "new calls only (recorded since 2026-12-12)"))
          for k in (*MOVE_SHORT, 30)],
        entry("calm", "19", "Copy Terry except when Bitcoin is unusually volatile",
              (lambda r: sig.get(r["market_slug"]) is not None and sig[r["market_slug"]] < cut) if cut is not None
              else (lambda r: False),
              "" if cut is not None else "needs more price history"),
    ]
    # Idea 20: 4 contracts on late calls, 2 otherwise.
    sized = []
    for r in settled:
        q = 4.0 if r["tau"] is not None and float(r["tau"]) <= LATE_CALL_TAU else float(r["qty"])
        p = float(r["price"])
        fee = fees.taker_fee_usd(q, p, settings.fee_rate)
        pnl = (q if r["outcome"] == r["side"] else 0.0) - q * p - fee
        sized.append({**r, "qty": q, "fee_usd": fee, "pnl_usd": pnl})
    out.append({"key": "size_up", "idea": "20", "name": "Copy Terry, 4 contracts on late calls (2 otherwise)",
                "kind": "Filter on Terry calls", "note": "",
                **_rows_score(sized, sum(1 for r in rows if r["pnl_usd"] is None))})
    return out


def live_rules(ledger) -> list[dict[str, Any]]:
    out = []
    for rule, (idea, name) in LIVE_RULES.items():
        rows = ledger.sim_rule_rows(rule)
        settled = [r for r in rows if r["state"] == "filled" and r["pnl_usd"] is not None]
        o = sum(1 for r in rows if r["state"] in ("waiting",) or (r["state"] == "filled" and r["pnl_usd"] is None))
        s = _rows_score(settled, o)
        note = ""
        if rule.startswith("wait"):
            done = [r for r in rows if r["state"] in ("filled", "gone")]
            maker = sum(1 for r in done if r["how"] == "maker")
            note = f"waiting order filled {maker} of {len(done)}" if done else ""
        out.append({"key": rule, "idea": idea, "name": name, "kind": "Simulated live", "note": note, **s})
    return out


_cache: dict[str, Any] = {"at": -1e18, "value": None}
CACHE_SECONDS = 20.0


def table(ledger, settings, extra: list[dict[str, Any]], now: float | None = None) -> list[dict[str, Any]]:
    """Every simulation in one list (cached briefly: the status page asks every 4 s)."""
    now = time.time() if now is None else now
    if _cache["value"] is not None and now - _cache["at"] < CACHE_SECONDS:
        return _cache["value"]
    rows = extra + terry_filters(ledger, settings, now) + live_rules(ledger)
    _cache.update(at=now, value=rows)
    return rows


def existing_rows(ledger, settings, *, terry_sim: dict[str, Any], bands_rows: list[dict[str, Any]],
                  stop: dict[str, Any], shadow: dict[str, Any]) -> list[dict[str, Any]]:
    """The simulations that already existed, plus the real copy-Terry trades, in the table's shape."""
    from pmus.bands import VERDICT_TRADES

    def verdict(n, pnl, ready):
        if ready:
            return "beating luck"
        if n < VERDICT_TRADES:
            return f"needs {VERDICT_TRADES - n} more"
        return "losing" if (pnl or 0) <= 0 else "profit, z under 2"

    out = []
    # Real money: copy-Terry trades carry no chance of their own.
    real = [r for r in ledger.settled_trades("live") if r["chance"] is None and r["qty_filled"]]
    rs = [{"side": r["side"], "outcome": r["outcome"], "qty": float(r["qty_filled"]),
           "price": float(r["avg_price"] or 0), "fee_usd": float(r["fee_usd"] or 0),
           "pnl_usd": float(r["pnl_usd"] or 0)} for r in real]
    sc = _rows_score(rs)
    out.append({"key": "real_terry", "idea": "1", "name": "Copy Terry's first call (REAL MONEY)",
                "kind": "Real trades", "note": "", **sc})

    def from_terry(key, idea, name, t, note=""):
        out.append({"key": key, "idea": idea, "name": name, "kind": "Simulated live", "note": note,
                    "n": t.get("n", 0), "won": t.get("won"), "avg_price": t.get("avg_price"),
                    "break_even": t.get("break_even"), "pnl_usd": t.get("pnl_usd"), "per_trade": t.get("per_trade"),
                    "z": t.get("z"), "open": t.get("open", 0), "ready": t.get("ready"),
                    "verdict": verdict(t.get("n", 0), t.get("pnl_usd"), t.get("ready"))})

    from_terry("terry_all", "1", "Copy Terry's first call, every window", terry_sim)
    for f in terry_sim.get("filters") or []:
        e = int(round(f["edge"] * 100))
        from_terry(f"terry_edge{e}", "5" if e == 2 else "6",
                   f"Copy Terry only if the bot's chance beats the price by {e}¢", f)
    for b in bands_rows:
        s = b.get("sim") or {}
        out.append({"key": f"band_{b['rule']}", "idea": "3" if b["rule"] == "own" else "4",
                    "name": b.get("label") or b["rule"], "kind": "Simulated live", "note": "",
                    "n": s.get("n", 0), "won": s.get("won"), "avg_price": None, "break_even": s.get("break_even"),
                    "pnl_usd": s.get("pnl_usd"), "per_trade": s.get("per_trade"), "z": s.get("z"),
                    "open": s.get("open", 0), "ready": s.get("ready"),
                    "verdict": verdict(s.get("n", 0), s.get("pnl_usd"), s.get("ready"))})
    n = int(stop.get("trades") or 0)
    out.append({"key": "stop_loss", "idea": "2", "name": "Real trades with a 50% stop-loss", "kind": "Simulated on real trades",
                "note": f"would have sold {stop.get('stopped', 0)}; {signed(stop.get('difference'))} vs no stop",
                "n": n, "won": None, "avg_price": None, "break_even": None, "pnl_usd": stop.get("pnl_with_stop"),
                "per_trade": round(stop["pnl_with_stop"] / n, 4) if n and stop.get("pnl_with_stop") is not None else None,
                "z": None, "open": 0, "ready": False, "verdict": verdict(n, stop.get("pnl_with_stop"), False)})
    n = int(shadow.get("settled") or 0)
    out.append({"key": "resting", "idea": "—", "name": "Resting orders at the bid (bot's own chances)",
                "kind": "Simulated live", "note": f"filled {shadow.get('maker_fills', 0)} as waiting orders",
                "n": n, "won": None, "avg_price": None, "break_even": None, "pnl_usd": round(shadow.get("pnl_usd") or 0, 2),
                "per_trade": None, "z": None, "open": 0, "ready": False,
                "verdict": verdict(n, shadow.get("pnl_usd"), False)})
    return out


def signed(v) -> str:
    if v is None:
        return "—"
    return ("+$" if v >= 0 else "-$") + f"{abs(v):.2f}"
