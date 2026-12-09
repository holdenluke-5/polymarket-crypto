"""The bot's loop: every few seconds, look at the current window and decide.

Each cycle:
1. Settle any finished trade from the window's published result.
2. Skip if trading is halted, this window already has a trade, or too little
   time is left.
3. Read the window's market (price to beat), its Yes bid/ask, Bitcoin's price
   from four exchanges and its volatility. Any missing or stale piece: skip.
4. Work out the chance of Up, pick the side with the best edge after the fee
   (strategy.py), and if it passes, check the hard limits (risk.py) and buy.

Real orders happen only when ALL of these hold: PMUS_MODE=live in config.env,
API keys in secrets.env, and the owner armed it with the "arm" command.
Otherwise the bot runs as a dry run and its trades are simulated.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from pmus import clock, copy_signal, fees, learning, model, strategy
from pmus.config import Settings
from pmus.exchange import Exchange, fee_bps
from pmus.executor import DryRunExecutor, LiveExecutor, SafetyStop
from pmus.gateway import Gateway
from pmus.http import HttpError
from pmus.ledger import Ledger
from pmus.risk import Risk
from pmus.spot import SpotFeed

log = logging.getLogger("pmus")

DECISION_LOG_SECONDS = 15.0
SETTLE_DELAY_SECONDS = 20.0
BALANCE_EVERY_SECONDS = 300.0
# Market prices older than this at decision time are not traded on.
STALE_SECONDS = 5.0
ORDER_BALANCE_SECONDS = 60.0  # how old a balance may be when deciding to buy
# Exchange prices this far apart are normal; beyond it, half the extra spread
# is added to the model's basis noise.
SPREAD_FREE_USD = 30.0


class Bot:
    def __init__(self, settings: Settings, ledger: Ledger, gateway: Gateway, spot: SpotFeed,
                 *, exchange: Exchange | None = None, live_executor: LiveExecutor | None = None,
                 clock_fn=time.time, copy_feed: copy_signal.PaperFeed | None = None) -> None:
        self.s = settings
        self.ledger = ledger
        self.gateway = gateway
        self.spot = spot
        self.exchange = exchange
        self.risk = Risk(settings, ledger, clock_fn)
        self.dry = DryRunExecutor(settings.fee_rate)
        self.live_exec = live_executor
        self._now = clock_fn
        self._last_log: tuple[str, str, str] | None = None
        self._last_log_ts = 0.0
        self._last_balance_ts = 0.0
        self.balance: dict[str, Any] | None = None
        self.snapshot: dict[str, Any] = {"state": "starting"}
        self.stop_requested = False
        # Real orders need the arm step to have been done BEFORE this start and
        # the startup account check to pass; disarming takes effect at once.
        self.live_allowed = False
        # Copy mode (copy_signal.py): follow the practice bot's picks.
        self.copy_feed = copy_feed if copy_feed is not None else (
            copy_signal.PaperFeed(url=settings.paper_url) if settings.strategy == "copy_paper" else None)
        # Learned chances (learning.py): refitted hourly from this bot's own data.
        self.fit: learning.Fit | None = learning.Fit.from_json(ledger.get(learning.STATE_KEY))
        self._fit_ts = float(self.fit.fitted_at) if self.fit else 0.0

    # -- mode ------------------------------------------------------------------
    def armed(self) -> bool:
        return bool(self.ledger.get("armed"))

    def effective_mode(self) -> str:
        if (self.live_allowed and self.s.live and self.s.has_keys and self.armed()
                and self.exchange and self.live_exec):
            return "live"
        return "dry_run"

    def mode_text(self) -> str:
        if self.effective_mode() == "live":
            return "LIVE: real orders with real money"
        if self.s.live and not self.s.has_keys:
            return "Dry run (live mode is set, but secrets.env has no API keys)"
        if self.s.live and not self.armed():
            return "Dry run (live mode is set, but it isn't armed)"
        if self.s.live and not self.live_allowed:
            return "Dry run (armed after this start, or the account check failed: restart to go live)"
        return "Dry run: real prices, simulated trades, no orders"

    # -- startup ---------------------------------------------------------------
    def startup(self) -> None:
        # Market prices before this version were up to 30 s old (CDN cache):
        # the accuracy check only counts what came after.
        if self.ledger.get("fresh_quotes_since") is None:
            self.ledger.set("fresh_quotes_since", self._now())
        for t in self.ledger.open_trades():
            if t["status"] == "pending":
                if t["mode"] == "live":
                    self.ledger.update_trade(t["id"], status="uncertain",
                                             note="the app stopped while placing this order")
                    self.risk.halt("An order was being placed when the app stopped. Check the "
                                   "Polymarket US app, then resume.")
                else:
                    self.ledger.update_trade(t["id"], status="failed", note="app stopped mid-trade")
        if self.s.live and self.s.has_keys and self.armed() and self.exchange and self.live_exec:
            try:
                cancelled = self.exchange.cancel_all()
                if cancelled:
                    self.ledger.event("cancel", f"Cancelled {len(cancelled)} leftover open orders.",
                                      level="warning")
                self._refresh_balance(force=True)
                skew = (self._now() - self.exchange.last_server_time
                        if self.exchange.last_server_time else 0.0)
                if abs(skew) > 15:
                    raise HttpError(f"this PC's clock is {skew:+.0f}s off the exchange's; "
                                    "fix the Windows time and restart")
                self.live_allowed = True
            except HttpError as exc:
                self.ledger.event("start", f"Live start refused: {exc}", level="error")
        self.ledger.event("start", f"Bot started. {self.mode_text()}.",
                          level="warning" if self.effective_mode() == "live" else "info")

    def _refresh_balance(self, force: bool = False,
                         max_age: float = BALANCE_EVERY_SECONDS) -> dict[str, Any] | None:
        if not self.exchange:
            return None
        now = self._now()
        if not force and now - self._last_balance_ts < max_age and self.balance:
            return self.balance
        bal = self.exchange.balance()
        self.balance = {"current_usd": bal.current, "buying_power_usd": bal.buying_power,
                        "currency": bal.currency, "read_at": now}
        self._last_balance_ts = now
        self.ledger.record_balance(bal.current, bal.buying_power)
        return self.balance

    # -- settlement --------------------------------------------------------------
    def settle_due(self) -> None:
        now = self._now()
        for t in self.ledger.open_trades():
            if t["status"] != "open" or now < t["window_end"] + SETTLE_DELAY_SECONDS:
                continue
            try:
                market = self.gateway.market(int(t["window_start"]), refresh=True)
            except HttpError as exc:
                log.warning("settle lookup failed for %s: %s", t["window_slug"], exc)
                continue
            if market is None or market.outcome is None:
                if now > t["window_end"] + 3600 and not t.get("note"):
                    self.ledger.update_trade(t["id"], note="no result published after an hour")
                    self.ledger.event("settle", f"{t['window_slug']} has no published result after an hour.",
                                      level="warning")
                continue
            qty = float(t["qty_filled"] or 0.0)
            payout = qty if market.outcome == t["side"] else 0.0
            pnl = round(payout - float(t["cost_usd"] or 0.0) - float(t["fee_usd"] or 0.0), 4)
            self.ledger.update_trade(t["id"], status="settled", outcome=market.outcome,
                                     payout_usd=payout, pnl_usd=pnl, settled_ts=now)
            word = "won" if pnl > 0 else "lost"
            self.ledger.event("settle", f"{t['side']} {word}: {qty:g} contracts, "
                                        f"{'+' if pnl >= 0 else '-'}${abs(pnl):.2f} after fees "
                                        f"({t['mode'].replace('_', ' ')}).")
            self.risk.after_settle(t["mode"])
            if t["mode"] == "live":
                try:
                    self._refresh_balance(force=True)
                except HttpError as exc:
                    log.warning("balance refresh failed: %s", exc)

    def record_outcomes(self) -> None:
        """Results of recently watched windows, for the calibration check.

        At most one lookup per cycle, only for windows from the last 2 hours.
        """
        now = self._now()
        for slug in self.ledger.windows_needing_outcome(now, self.s.window_seconds, SETTLE_DELAY_SECONDS,
                                                         now - 7200, limit=1):
            start = clock.slug_start(slug)
            if start is None:
                continue
            try:
                market = self.gateway.market(start, refresh=True)
            except HttpError as exc:
                log.warning("outcome lookup failed for %s: %s", slug, exc)
                return
            if market is not None and market.outcome is not None:
                self.ledger.record_outcome(slug, start, market.outcome, market.price_to_beat,
                                           market.settle_price)

    def refit(self, force: bool = False) -> learning.Fit | None:
        """Refit learned chances at most once an hour (or when forced)."""
        now = self._now()
        if not force and now - self._fit_ts < learning.REFIT_EVERY_SECONDS:
            return self.fit
        self._fit_ts = now
        since = float(self.ledger.get("fresh_quotes_since") or 0.0)
        samples, order = learning.samples_from_rows(
            self.ledger.learning_rows(learning.MIN_REMAINING_SECONDS, since))
        fit = learning.compute_fit(samples, order, now)
        was_active = bool(self.fit and self.fit.active)
        self.fit = fit
        self.ledger.set(learning.STATE_KEY, fit.to_json())
        if fit.active != was_active:
            self.ledger.event("learning", ("Now trading on learned chances: " if fit.active
                                           else "Back to the bot's own chances: ") + fit.reason + ".")
        return fit

    # -- one cycle ---------------------------------------------------------------
    def cycle(self) -> dict[str, Any]:
        now = self._now()
        self.settle_due()
        self.record_outcomes()
        try:
            self.refit()
        except Exception:  # noqa: BLE001 - learning must never stop trading
            log.exception("learning refit failed")
        mode = self.effective_mode()
        w = self.s.window_seconds
        start = clock.window_start(now, w)
        tau = start + w - now
        wslug = clock.event_slug(start, self.s.timeframe)
        snap: dict[str, Any] = {
            "state": "running", "ts": now, "mode": mode, "mode_text": self.mode_text(), "armed": self.armed(),
            "window": wslug, "seconds_left": round(tau, 1), "halted": self.risk.halted(),
        }
        self.snapshot = {**self.snapshot, **snap}

        def skip(reason: str, **extra: Any) -> dict[str, Any]:
            snap.update(extra, action="skip", reason=reason)
            self.snapshot = snap
            self._log_decision(wslug, tau, snap)
            return snap

        existing = self.ledger.trade_for_window(wslug)
        if existing:
            return skip(f"already traded this window ({existing['status']})")
        if tau < self.s.min_seconds_left:
            return skip(f"only {int(tau)}s left in the window")
        market = self.gateway.market(start)
        if market is None:
            return skip("this window's market isn't listed yet")
        snap.update(market=market.slug, price_to_beat=market.price_to_beat, fee_coef=market.fee_coef)
        if not market.open:
            return skip(f"market is {market.status or 'not open'}")
        if market.price_to_beat is None:
            return skip("price to beat not published yet")
        buying_power = None
        if mode == "live":
            # Read the balance now, not between the quote and the order:
            # prices move too fast to wait on it there.
            try:
                bal = self._refresh_balance(max_age=ORDER_BALANCE_SECONDS)
                buying_power = (bal or {}).get("buying_power_usd")
            except HttpError as exc:
                return skip(f"can't read your account balance: {exc}")
            if buying_power is None:
                return skip("your account balance didn't come back")
        sigma = self.spot.sigma()
        snap["sigma"] = sigma
        if sigma is None:
            return skip("no volatility reading yet")
        # Bitcoin first, Polymarket US last: the quote is the freshest input
        # when the order goes out.
        reading = self.spot.read()
        snap.update(spot=reading.price, spot_sources=reading.sources, spot_spread=reading.spread,
                    spot_set_aside=list(reading.set_aside))
        if reading.problem or reading.price is None:
            return skip(f"Bitcoin price unusable: {reading.problem}")
        quote = self.gateway.quote(market.slug)
        if quote is None:
            return skip("no prices from Polymarket US")
        snap.update(yes_bid=quote.yes_bid, yes_ask=quote.yes_ask, up_ask=quote.up_ask,
                    down_ask=quote.down_ask)
        if self._now() - quote.read_at > STALE_SECONDS:
            return skip("Polymarket US prices are stale")
        # Exchanges that disagree by more than usual widen the uncertainty
        # about where the settlement index really is.
        basis = self.s.basis_usd + max(0.0, (reading.spread or 0.0) - SPREAD_FREE_USD) / 2.0
        p_up = model.up_chance(reading.price, market.price_to_beat, sigma, tau, basis)
        snap["up_chance"] = p_up  # the bot's own chance (what learning is fitted on)
        learned = learning.adjust(self.fit, p_up, quote.yes_bid, quote.yes_ask)
        snap["learned_up_chance"] = learned
        p_trade = learned if learned is not None else p_up
        rate = self.fee_rate_for(market)
        snap["fee_rate"] = rate
        only_side = None
        copy_note = ""
        if self.copy_feed is not None:
            sig = self.copy_feed.read(start, self.s.timeframe)
            snap.update(copy_side=sig.side, copy_chance=sig.chance, copy_reason=sig.reason,
                        copy_available=sig.available)
            if sig.side is not None and sig.chance is not None:
                only_side = sig.side
                # The practice bot's chance for its side, as an Up chance.
                p_trade = sig.chance if sig.side == "Up" else 1.0 - sig.chance
                copy_note = f"copying the practice bot ({sig.reason}): "
            elif self.s.copy_fallback != "own":
                snap.update(side=None, price=None, edge=None, chance=None, limit=None)
                return skip(f"copy mode: {sig.reason}")
        d = strategy.decide(up_chance=p_trade, quote=quote, tau=tau, settings=self.s, shares=self.s.shares,
                            fee_rate=rate, tick=market.tick or 0.01, only_side=only_side)
        if copy_note:
            d = strategy.Decision(**{**d.__dict__, "reason": copy_note + d.reason})
        snap.update(side=d.side, price=d.price, edge=d.edge, chance=d.chance, limit=d.limit)
        if d.action != "buy":
            return skip(d.reason)
        check = self.risk.entry(mode, float(d.limit or d.price), market.min_qty, buying_power)
        if not check.ok:
            return skip(f"would buy, but {check.reason}")
        self._enter(d, market, start, check.shares, mode, wslug)
        snap.update(action="buy", reason=d.reason)
        self.snapshot = snap
        self._log_decision(wslug, tau, snap, force=True)
        return snap

    def fee_rate_for(self, market) -> float:
        """The fee coefficient to plan with.

        Polymarket US charges API trades 0.0695 (settings.fee_rate), but the
        first live fill was charged the app rate, which the gateway publishes
        as the market's fee coefficient (0.11). Until a live fill is seen
        charged the API rate, plan with the higher of the two.
        """
        if self.ledger.get("api_fee_rate_seen"):
            return self.s.fee_rate
        coef = getattr(market, "fee_coef", None) or 0.0
        return max(self.s.fee_rate, coef if coef < 0.5 else 0.0)

    def _note_fee(self, fill, market) -> str:
        """Record whether a live fill was charged the API fee rate; a short note."""
        if not fill.filled or not fill.avg_price:
            return ""
        api = fees.taker_fee_usd(fill.filled, fill.avg_price, self.s.fee_rate)
        app = fees.taker_fee_usd(fill.filled, fill.avg_price,
                                 max(self.s.fee_rate, getattr(market, "fee_coef", None) or 0.0))
        bps = fee_bps(fill.raw) if fill.raw else None
        where = f"{fill.route or '?'} order" + (f", exchange rate {bps} bps" if bps else "")
        if api != app:
            if abs(fill.fee_usd - api) < 0.005:
                self.ledger.set("api_fee_rate_seen", True)
                return f"charged the API fee rate ({where})"
            if fill.fee_usd > api + 0.005:
                self.ledger.set("api_fee_rate_seen", False)
                return f"charged more than the API fee rate: ${fill.fee_usd:.2f} vs ${api:.2f} ({where})"
        return where

    def _enter(self, d: strategy.Decision, market, start: int, shares: float, mode: str,
               wslug: str) -> None:
        key = f"pmus-{market.slug}-{d.side}"[:120]
        tid = self.ledger.begin_trade(
            window_slug=wslug, market_slug=market.slug, window_start=start,
            window_end=start + self.s.window_seconds, mode=mode, side=d.side,
            book_side=d.book_side, limit_price=d.limit or d.price, yes_price=d.yes_price,
            chance=d.chance, edge=d.edge, qty_requested=shares, idempotency_key=key,
            opened_ts=self._now(),
        )
        if tid is None:
            return
        executor = self.live_exec if mode == "live" else self.dry
        if mode != "live":
            self.dry.fee_rate = self.fee_rate_for(market)
        try:
            fill = executor.buy(d, market, shares, key)
        except SafetyStop as exc:
            self.ledger.update_trade(tid, status="uncertain", note=str(exc))
            self.risk.halt(f"Stopped for safety: {exc}")
            return
        except Exception as exc:  # noqa: BLE001 - never leave a trade half-recorded
            status = "uncertain" if mode == "live" else "failed"
            self.ledger.update_trade(tid, status=status, note=f"error while placing: {exc}")
            if mode == "live":
                self.risk.halt(f"Stopped for safety: an error happened while placing an order ({exc}).")
            return
        if fill.filled <= 0:
            self.ledger.update_trade(tid, status="unfilled", order_id=fill.order_id, note=fill.note)
            self.ledger.event("trade", f"{d.side} at {d.price * 100:.0f}¢ didn't fill: {fill.note}")
            return
        fee_note = self._note_fee(fill, market) if mode == "live" else ""
        note = "; ".join(x for x in (fill.note, fee_note) if x) or None
        self.ledger.update_trade(tid, status="open", qty_filled=fill.filled, avg_price=fill.avg_price,
                                 fee_usd=fill.fee_usd, cost_usd=fill.cost_usd, order_id=fill.order_id,
                                 note=note)
        what = "Bought" if mode == "live" else "Simulated buy:"
        self.ledger.event("trade", f"{what} {fill.filled:g} {d.side} at {(fill.avg_price or 0) * 100:.1f}¢ "
                                   f"+ ${fill.fee_usd:.2f} fee ({d.reason})"
                                   + (f" [{fee_note}]" if fee_note else "") + ".",
                          level="warning" if mode == "live" else "info")

    def _log_decision(self, wslug: str, tau: float, snap: dict[str, Any], force: bool = False) -> None:
        key = (wslug, str(snap.get("action")), str(snap.get("reason", ""))[:24])
        now = self._now()
        if not force and key == self._last_log and now - self._last_log_ts < DECISION_LOG_SECONDS:
            return
        self._last_log, self._last_log_ts = key, now
        self.ledger.decision(
            ts=now, window_slug=wslug, tau=tau, spot=snap.get("spot"),
            price_to_beat=snap.get("price_to_beat"), sigma=snap.get("sigma"),
            up_chance=snap.get("up_chance"), yes_bid=snap.get("yes_bid"), yes_ask=snap.get("yes_ask"),
            side=snap.get("side"), price=snap.get("price"), edge=snap.get("edge"),
            action=str(snap.get("action")), reason=snap.get("reason"),
        )

    # -- forever -----------------------------------------------------------------
    def run(self, sleep=time.sleep, *, started: bool = False) -> None:
        if not started:
            self.startup()
        errors = 0
        while not self.stop_requested and not self.ledger.get("stop_requested"):
            started = self._now()
            try:
                self.cycle()
                errors = 0
            except HttpError as exc:
                errors += 1
                self.snapshot = {**self.snapshot, "action": "skip", "reason": f"network problem: {exc}"}
                if errors in (5, 50, 500):
                    self.ledger.event("network", f"{errors} failed cycles in a row: {exc}", level="warning")
            except Exception as exc:  # noqa: BLE001 - the loop must keep running
                errors += 1
                log.exception("cycle failed")
                self.snapshot = {**self.snapshot, "action": "skip", "reason": f"error: {exc}"}
                if errors in (1, 20, 200):
                    self.ledger.event("error", f"Cycle error: {exc}", level="error")
            spent = self._now() - started
            sleep(max(0.2, self.s.poll_seconds - spent) if errors < 5 else min(30.0, 2.0 * errors))
        self.ledger.set("stop_requested", False)
        self.ledger.event("stop", "Bot stopped.")
        self.snapshot = {**self.snapshot, "state": "stopped"}
