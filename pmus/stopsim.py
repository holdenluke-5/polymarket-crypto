"""Stop-loss, simulated: "what if a contract that lost half its value were sold?"

Luke asked (2026-12-09) for holdings to be sold automatically once a contract
has lost 50% of what was paid. Selling early locks in the loss and pays the
spread and a second fee, while a contract at half price still wins fairly
often, so it runs here first as a simulation on the bot's REAL trades, with
no money involved:

- While a real trade is open (to the end of its window), each cycle reads
  its side's bid (Up: Yes bid; Down: 1 - Yes ask). The first time the bid is
  at or below STOP_FRACTION of the price paid, the trade is marked as
  "would have sold here", at that bid, paying the taker fee again.
- Once the trade settles, the status page compares its real result with the
  stop's result: trades stopped, how many of those went on to win anyway,
  and profit with and without the stop.

Turning a real stop-loss on would be a separate change, worth making only if
this comes out ahead over 100+ trades.
"""

from __future__ import annotations

from typing import Any

from pmus import fees

STOP_FRACTION = 0.5


def side_bid(side: str, quote) -> float | None:
    if side == "Up":
        return quote.yes_bid
    return None if quote.yes_ask is None else round(1.0 - quote.yes_ask, 6)


def step(ledger, trade: dict[str, Any] | None, quote, tau: float, now: float) -> None:
    """Check one open trade against the current quote."""
    if not trade or trade.get("status") != "open" or trade.get("mode") != "live":
        return
    paid = trade.get("avg_price")
    qty = trade.get("qty_filled")
    if not paid or not qty or ledger.stop_sim(trade["id"]) is not None:
        return
    bid = side_bid(trade["side"], quote)
    if bid is None or bid <= 0 or bid > STOP_FRACTION * float(paid):
        return
    ledger.stop_sim_insert(trade_id=trade["id"], window_slug=trade["window_slug"], bid=bid, ts=now, tau=tau)


def summary(ledger, since: float, fee_rate: float) -> dict[str, Any]:
    trades = ledger.settled_trades("live", since)
    stops = {s["trade_id"]: s for s in ledger.stop_sims()}
    real = with_stop = 0.0
    stopped = won_anyway = 0
    for t in trades:
        pnl = float(t["pnl_usd"] or 0.0)
        real += pnl
        s = stops.get(t["id"])
        if s is None:
            with_stop += pnl
            continue
        stopped += 1
        won_anyway += 1 if t["outcome"] == t["side"] else 0
        q, bid = float(t["qty_filled"]), float(s["bid"])
        with_stop += q * bid - fees.taker_fee_usd(q, bid, fee_rate) - float(t["cost_usd"] or 0) - float(t["fee_usd"] or 0)
    return {"since": since, "fraction": STOP_FRACTION, "trades": len(trades), "stopped": stopped,
            "won_anyway": won_anyway, "pnl_real": round(real, 2), "pnl_with_stop": round(with_stop, 2),
            "difference": round(with_stop - real, 2)}
