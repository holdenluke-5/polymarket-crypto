"""The bot's loop: every second, look at the current window and decide.

Each cycle:
1. Settle any finished trade from the window's published result (and the
   simulated hybrid orders, hybrid.HybridShadow).
2. Skip if trading is halted, this window already has a trade, or too little
   time is left.
3. Read the window's market (price to beat) and its Yes bid/ask, then
   Bitcoin's price. With live price streams (spot.LiveSpotFeed, the default)
   Bitcoin's price costs nothing to read, so it's read after Polymarket US's
   quote and again just before an order goes out. Any missing or stale piece:
   skip.
4. Work out the chance of each side (the bot's own model, or in copy mode the
   practice bot's chance less however much Bitcoin's move since its reading
   has cost that side), pick the trade (strategy.py), check the hard limits
   (risk.py), re-check the chance with Bitcoin's newest price, and buy.
   With PMUS_ENTRY=hybrid, early in a window it rests a buy at the bid
   instead (hybrid.py).

Real orders happen only when ALL of these hold: PMUS_MODE=live in config.env,
API keys in secrets.env, and the owner armed it with the "arm" command.
Otherwise the bot runs as a dry run and its trades are simulated.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, replace
from typing import Any

from pmus import bands, clock, copy_signal, fees, hybrid, learning, model, sims, stopsim, strategy, terry
from pmus.config import Settings
from pmus.exchange import Exchange, fee_bps
from pmus.executor import DryRunExecutor, LiveExecutor, SafetyStop
from pmus.gateway import Gateway, Market, Quote
from pmus.http import HttpError
from pmus.ledger import Ledger
from pmus.risk import Risk
from pmus.spot import MAX_NEWEST_AGE, SpotFeed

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
# Without live price streams every cycle reads four exchanges: not faster than this.
REST_POLL_FLOOR_SECONDS = 2.0
# Hybrid entry: a cancelled resting order isn't posted again sooner than this.
REPOST_SECONDS = 3.0
# Exchange refusals of resting orders in a row before the bot stops trying (this run).
MAKER_REFUSALS_TO_STOP = 3
# Copy mode: a practice-bot reading claiming to be older than this is ignored;
# one older than COPY_UNCHECKED_AGE is used only if Bitcoin's move since can be
# measured (live price history).
COPY_MAX_TICK_AGE = 30.0
COPY_UNCHECKED_AGE = 2.0
# A real trade in an unknown state: its market is swept of orders this often
# until its window ends (a slow order could still reach the book).
ORPHAN_SWEEP_SECONDS = 5.0


@dataclass
class Ctx:
    """Everything one cycle knows when it decides."""
    mode: str
    wslug: str
    start: int
    end: int
    tau: float
    market: Market
    quote: Quote
    sigma: float
    sig: copy_signal.CopySignal | None
    chances: dict[str, float]
    rate: float
    tick: float
    buying_power: float | None


class Bot:
    def __init__(self, settings: Settings, ledger: Ledger, gateway: Gateway, spot: SpotFeed,
                 *, exchange: Exchange | None = None, live_executor: LiveExecutor | None = None,
                 clock_fn=time.time, copy_feed: copy_signal.PaperFeed | None = None,
                 live_venue: hybrid.LiveVenue | None = None) -> None:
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
        # This window's Bitcoin price and odds, for the status page chart.
        self.window_series: dict[str, Any] = {"window": None, "points": []}
        self._move_verdicts: dict[str, tuple[bool, str]] = {}
        self.stop_requested = False
        # Real orders need the arm step to have been done BEFORE this start and
        # the startup account check to pass; disarming takes effect at once.
        self.live_allowed = False
        # Copy mode (copy_signal.py): follow the practice bot's picks.
        self.copy_feed = copy_feed if copy_feed is not None else (
            copy_signal.BackgroundPaperFeed(url=settings.paper_url) if settings.strategy == "copy_paper" else None)
        # Learned chances (learning.py): refitted hourly from this bot's own data.
        self.fit: learning.Fit | None = learning.Fit.from_json(ledger.get(learning.STATE_KEY))
        self._fit_ts = float(self.fit.fitted_at) if self.fit else 0.0
        # Resting orders (hybrid.py): the simulated comparison always runs;
        # real ones only with PMUS_ENTRY=hybrid.
        self.shadow = hybrid.HybridShadow(settings, ledger, clock_fn)
        self.sim_venue = hybrid.SimVenue()
        self.live_venue = live_venue or (hybrid.LiveVenue(exchange) if exchange is not None else None)
        self._maker_refusals = 0
        self._maker_off: str | None = None  # why resting orders were given up for this run
        self._resting_managed = False
        self._orphan_swept: dict[int, float] = {}
        # terrycalls.com monitor (read-only); polled from a background thread by cli.
        self.terry = terry.TerryMonitor(ledger)
        self.terry_live = terry.TerryLive(every=terry.LIVE_EVERY_TRADING_SECONDS
                                          if settings.strategy == "copy_terry" else terry.LIVE_EVERY_SECONDS)
        # A new Terry call wakes the loop at once instead of at the next tick.
        self.wake = threading.Event()
        if settings.strategy == "copy_terry":
            self.terry_live.on_call = self.wake.set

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
            if not self.s.main_trades:
                return ("Armed, but the main strategy is off (PMUS_MAIN_TRADES=off): "
                        "only strategy 24 can place real orders")
            return "LIVE: real orders with real money"
        if self.s.live and not self.s.has_keys:
            return "Dry run (live mode is set, but secrets.env has no API keys)"
        if self.s.live and not self.armed():
            return "Dry run (live mode is set, but it isn't armed)"
        if self.s.live and not self.live_allowed:
            return "Dry run (armed after this start, or the account check failed: restart to go live)"
        if not self.s.main_trades:
            return "Dry run, and the main strategy is off (PMUS_MAIN_TRADES=off): no orders"
        return "Dry run: real prices, simulated trades, no orders"

    @property
    def instant_spot(self) -> bool:
        return bool(getattr(self.spot, "instant", False))

    # -- startup ---------------------------------------------------------------
    def startup(self) -> None:
        # Market prices before this version were up to 30 s old (CDN cache):
        # the accuracy check only counts what came after.
        if self.ledger.get("fresh_quotes_since") is None:
            self.ledger.set("fresh_quotes_since", self._now())
        if self.ledger.get("hybrid_shadow_since") is None:
            self.ledger.set("hybrid_shadow_since", self._now())
        if self.ledger.get("stop_sim_since") is None:
            self.ledger.set("stop_sim_since", self._now())
        # Real trades the last run didn't finish: take any order in their
        # markets off the book first, armed or not.
        for slug in {t["market_slug"] for t in self.ledger.open_trades()
                     if t["mode"] == "live" and t["status"] in ("pending", "resting", "uncertain")}:
            self._cancel_market_quietly(slug)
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
        # Resting orders left from the last run: they were cancelled above (or
        # expire on their own); count what filled and close them out.
        for t in self.ledger.open_trades():
            if t["status"] == "resting":
                self._close_out(t, "the app restarted")
        self.ledger.event("start", f"Bot started. {self.mode_text()}.",
                          level="warning" if self.effective_mode() == "live" else "info")

    def account_floor_breach(self, bal: dict[str, Any] | None) -> str | None:
        """Halt (until the owner resumes) once the account is worth
        PMUS_STOP_BELOW_USD or less: cash plus open trades at cost."""
        if self.s.stop_below_usd <= 0 or not bal or bal.get("current_usd") is None:
            return None
        at_stake = sum(float(t["cost_usd"] or 0.0) + float(t["fee_usd"] or 0.0)
                       for t in self.ledger.open_trades() if t["mode"] == "live" and t["status"] == "open")
        value = float(bal["current_usd"]) + at_stake
        if value > self.s.stop_below_usd:
            return None
        if not self.risk.halted():
            self.risk.halt(f"the account is worth ${value:.2f}, at or below the ${self.s.stop_below_usd:.2f} "
                           "floor (PMUS_STOP_BELOW_USD)")
        return f"halted: account worth ${value:.2f}, at or below ${self.s.stop_below_usd:.2f}"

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

    # -- chances -------------------------------------------------------------------
    def _basis(self, reading) -> float:
        # Exchanges that disagree by more than usual widen the uncertainty
        # about where the settlement index really is.
        return self.s.basis_usd + max(0.0, (reading.spread or 0.0) - SPREAD_FREE_USD) / 2.0

    def _drift(self, then_ts: float | None, spot_now: float, market: Market, sigma: float, basis: float,
               end: float, now: float) -> float | None:
        """How much the bot's own chance of Up has changed since ``then_ts``
        (Bitcoin's move and the time gone by), or None if it can't tell."""
        price_at = getattr(self.spot, "price_at", None)
        if then_ts is None or price_at is None or market.price_to_beat is None:
            return None
        if then_ts >= now:
            return 0.0
        spot_then = price_at(then_ts)
        if spot_then is None or end - now <= 0:
            return None
        before = model.up_chance(spot_then, market.price_to_beat, sigma, end - then_ts, basis)
        after = model.up_chance(spot_now, market.price_to_beat, sigma, end - now, basis)
        return after - before

    def _chances(self, *, sig: copy_signal.CopySignal | None, spot_now: float, market: Market, sigma: float,
                 basis: float, quote: Quote, end: float, now: float
                 ) -> tuple[dict[str, float], str, float, float | None]:
        """(chance for each side the bot may buy, a note, own chance of Up, learned chance of Up)."""
        p_up = model.up_chance(spot_now, market.price_to_beat, sigma, end - now, basis)
        learned = learning.adjust(self.fit, p_up, quote.yes_bid, quote.yes_ask)
        if sig is not None and sig.side is not None and sig.chance is not None:
            if sig.side == "Down" and not self.s.allow_down:
                return {}, " (Down isn't allowed: PMUS_ALLOW_DOWN=false)", p_up, learned
            chance, note = sig.chance, ""
            tick = sig.tick_ts
            if tick is not None and tick > 1e11:  # milliseconds
                tick = tick / 1000.0
            if tick is not None and not now - COPY_MAX_TICK_AGE <= tick <= now + 1.0:
                tick = None
            drift = self._drift(tick, spot_now, market, sigma, basis, end, now)
            if drift is None:
                if getattr(self.spot, "price_at", None) is not None and (tick is None or now - tick > COPY_UNCHECKED_AGE):
                    # Live prices, but no record of Bitcoin at the time of the
                    # practice bot's reading: its chance could be stale.
                    return {}, " (can't tell how far Bitcoin has moved since the practice bot's reading)", \
                        p_up, learned
            else:
                lost = -drift if sig.side == "Up" else drift
                if lost > 0:
                    chance = max(0.0, chance - lost)
                    note = f" less {lost * 100:.1f} points for Bitcoin's move since"
            return {sig.side: chance}, note, p_up, learned
        p = learned if learned is not None else p_up
        chances = {"Up": p}
        if self.s.allow_down:
            chances["Down"] = 1.0 - p
        return chances, "", p_up, learned

    def _price_too_old(self, reading) -> str | None:
        """Why the newest Bitcoin price is too old to decide on (live feed only)."""
        used = [name for name in reading.sources if name not in reading.set_aside]
        if not self.instant_spot or not reading.ages or not used:
            return None
        newest = min(reading.ages.get(name, 1e9) for name in used)
        if newest > MAX_NEWEST_AGE:
            return f"the newest Bitcoin price is {newest:.1f}s old"
        return None

    def _fresh_chance(self, ctx: Ctx, side: str) -> tuple[float | None, str]:
        """The side's chance again with Bitcoin's newest price (live streams only)."""
        reading = self.spot.read()
        if reading.problem or reading.price is None:
            return None, f"Bitcoin price unusable just before sending: {reading.problem}"
        old = self._price_too_old(reading)
        if old:
            return None, f"{old} just before sending"
        now = self._now()
        chances, note, _, _ = self._chances(sig=ctx.sig, spot_now=reading.price, market=ctx.market,
                                            sigma=ctx.sigma, basis=self._basis(reading), quote=ctx.quote,
                                            end=ctx.end, now=now)
        chance = chances.get(side)
        return chance, "" if chance is not None else f"no chance for {side} any more{note}"

    def recheck(self, d: strategy.Decision, ctx: Ctx, shares: float) -> tuple[strategy.Decision | None, str]:
        """Bitcoin's newest price, just before the order goes out.

        Returns the decision (its limit lowered if the chance slipped) or None
        and why not to send it. Only with live price streams; a REST read
        here would cost more time than it saves.
        """
        if not self.instant_spot or d.side is None or d.price is None:
            return d, ""
        chance, why = self._fresh_chance(ctx, d.side)
        if chance is None:
            return None, why
        edge = chance - d.price - fees.fee_per_share(shares, d.price, ctx.rate)
        if edge < self.s.edge_min - 1e-9:
            return None, (f"Bitcoin moved against {d.side} while deciding: chance {(d.chance or 0) * 100:.1f}% "
                          f"-> {chance * 100:.1f}%, edge now {edge * 100:+.1f}¢")
        limit = min(strategy.limit_for(chance, d.price, shares, ctx.rate, self.s, ctx.tick),
                    float(d.limit if d.limit is not None else d.price))
        return replace(d, chance=chance, edge=edge, limit=limit,
                       yes_limit=limit if d.side == "Up" else None), ""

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
        wslug = clock.event_slug(start, self.s.timeframe)
        try:
            self.ledger.shadow_close_stale(start)
            self.ledger.shadow_settle(now)
            self.ledger.band_settle()
            self.ledger.terry_sim_settle()
            self.ledger.sim_settle(window_start_before=start)
        except Exception:  # noqa: BLE001 - the comparison must never stop trading
            log.exception("hybrid shadow upkeep failed")
        self._sweep(now, wslug)
        existing = self.ledger.trade_for_window(wslug)
        resting = existing if existing is not None and existing["status"] == "resting" else None
        self._resting_managed = False
        try:
            return self._cycle_window(now, mode, start, wslug, existing, resting)
        except BaseException:
            if resting is not None and not self._resting_managed:
                # Couldn't look after the resting order this cycle: take it off the book.
                self._pull_resting(resting, "a read failed")
            raise

    def _cycle_window(self, now: float, mode: str, start: int, wslug: str, existing: dict[str, Any] | None,
                      resting: dict[str, Any] | None) -> dict[str, Any]:
        end = start + self.s.window_seconds
        tau = end - now
        snap: dict[str, Any] = {
            "state": "running", "ts": now, "mode": mode, "mode_text": self.mode_text(), "armed": self.armed(),
            "window": wslug, "seconds_left": round(tau, 1), "halted": self.risk.halted(),
            "entry": self.s.entry, "maker_off": self._maker_off,
        }
        self.snapshot = {**self.snapshot, **snap}

        def skip(reason: str, **extra: Any) -> dict[str, Any]:
            if resting is not None and not self._resting_managed:
                # Without fresh data the resting order can't be judged: take it
                # off the book (the trade may rest again once data is back).
                self._resting_managed = True
                self._pull_resting(resting, reason)
            snap.update(extra, action="skip", reason=reason)
            self.snapshot = snap
            self._log_decision(wslug, tau, snap)
            return snap

        if resting is not None:
            why = self._resting_stop_reason(resting)
            if why:
                self._resting_managed = True
                self._close_out(resting, why)
                return skip(why)
        # Late calls only: read Terry's site fast while a late call can still come.
        late_zone = terry.FAST_ZONE[0] <= tau <= terry.FAST_ZONE[1]
        self.terry_live.fast_every = (self.s.terry_poll_seconds if self.s.strategy == "copy_terry"
                                      and self.s.terry_late_only and late_zone and not existing else None)
        watching = existing is not None and existing["status"] == "open" and existing["mode"] == "live"
        if resting is None and tau < self.s.min_seconds_left and not watching:
            # The simulated strategies keep going in the last minute (sims.py).
            self._late_sims(start, end, wslug)
            if existing:
                return skip(f"already traded this window ({existing['status']})")
            return skip(f"only {int(tau)}s left in the window")
        market = self.gateway.market(start)
        if market is None:
            return skip("this window's market isn't listed yet")
        snap.update(market=market.slug, price_to_beat=market.price_to_beat, fee_coef=market.fee_coef)
        self.terry_live.want_slug = market.slug if tau >= self.s.min_seconds_left else None
        self.terry_live.late_slug = market.slug if sims.LAST_TAU[0] <= tau <= sims.LAST_TAU[1] + 5 else None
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
            floor = self.account_floor_breach(bal)
            if floor:
                return skip(floor)
        sigma = self.spot.sigma()
        snap["sigma"] = sigma
        if sigma is None:
            return skip("no volatility reading yet")
        sig = None
        if self.copy_feed is not None:
            # Read before the quote: the quote should be the freshest input.
            sig = self.copy_feed.read(start, self.s.timeframe)
            snap.update(copy_side=sig.side, copy_chance=sig.chance, copy_reason=sig.reason,
                        copy_available=sig.available)
        if not self.instant_spot:
            # Four web requests: before the quote, so the quote is fresher.
            reading = self.spot.read()
        quote = self.gateway.quote(market.slug)
        if quote is None:
            return skip("no prices from Polymarket US")
        snap.update(yes_bid=quote.yes_bid, yes_ask=quote.yes_ask, up_ask=quote.up_ask,
                    down_ask=quote.down_ask)
        if self.instant_spot:
            # Live prices: as fresh as the quote, at no cost.
            reading = self.spot.read()
        snap.update(spot=reading.price, spot_sources=reading.sources, spot_spread=reading.spread,
                    spot_set_aside=list(reading.set_aside), spot_how=dict(reading.how))
        self._chart_point(wslug, start, end, market.price_to_beat, reading.price, quote)
        if reading.problem or reading.price is None:
            return skip(f"Bitcoin price unusable: {reading.problem}")
        too_old = self._price_too_old(reading)
        if too_old:
            return skip(too_old)
        now = self._now()
        if now - quote.read_at > STALE_SECONDS:
            return skip("Polymarket US prices are stale")
        tau = end - now
        chances, drift_note, p_up, learned = self._chances(
            sig=sig, spot_now=reading.price, market=market, sigma=sigma, basis=self._basis(reading),
            quote=quote, end=end, now=now)
        snap["up_chance"] = p_up  # the bot's own chance (what learning is fitted on)
        snap["learned_up_chance"] = learned
        if self.copy_feed is not None and (sig is None or sig.side is None) and self.s.copy_fallback != "own":
            # Copy mode with nothing to copy: no side may be bought, and a
            # resting order loses its reason to be there.
            chances = {}
        snap["chances"] = chances
        rate = self.fee_rate_for(market)
        snap["fee_rate"] = rate
        ctx = Ctx(mode, wslug, start, end, tau, market, quote, sigma, sig, chances, rate,
                  market.tick or 0.01, buying_power)
        try:
            return self._act(ctx, snap, skip, existing, resting, sig, drift_note)
        finally:
            # The simulated comparison runs after any order went out, so it
            # never delays one.
            try:
                snap["shadow"] = self.shadow.step(wslug=wslug, start=start, tau=tau, quote=quote, chances=chances,
                                                  fee_rate=rate, tick=ctx.tick, min_qty=market.min_qty)
                self.snapshot = {**self.snapshot, "shadow": snap["shadow"]}
            except Exception:  # noqa: BLE001
                log.exception("hybrid shadow step failed")
            try:
                bands.step(self.ledger, self.s, wslug=wslug, start=start, tau=tau, quote=quote, chances=chances,
                           fee_rate=rate, tick=ctx.tick, now=self._now())
            except Exception:  # noqa: BLE001 - the comparison must never stop trading
                log.exception("price-band rule step failed")
            try:
                terry.sim_step(self.ledger, self.terry_live, self.s, market_slug=market.slug, wslug=wslug,
                               quote=quote, tau=tau, fee_rate=rate, now=self._now(), chances=chances,
                               btc_move30=sims.btc_move(self.spot, self._now(), sims.MOVE_SECONDS),
                               btc_moves={k: sims.btc_move(self.spot, self._now(), k) for k in sims.MOVE_SHORT})
            except Exception:  # noqa: BLE001
                log.exception("terry copy simulation step failed")
            try:
                sims.step(self.ledger, self.s, wslug=wslug, market_slug=market.slug, start=start, tau=tau,
                          quote=quote, fee_rate=rate, now=self._now(), terry_live=self.terry_live,
                          chances=chances, move_z=sims.move_z(self.spot, sigma, self._now()))
            except Exception:  # noqa: BLE001
                log.exception("more simulated strategies step failed")
            try:
                stopsim.step(self.ledger, existing, quote, tau, self._now())
            except Exception:  # noqa: BLE001
                log.exception("stop-loss simulation step failed")

    def _move_check(self, market_slug: str, d):
        """Idea 22: buy Terry's call only if Bitcoin moved his way in the 30 s before.

        Judged once per window, the first time the call could be bought (as
        the simulation does), and it fails closed: no price history, no buy.
        """
        from pmus.strategy import Decision

        verdict = self._move_verdicts.get(market_slug)
        if verdict is None:
            move = sims.btc_move(self.spot, self._now(), sims.MOVE_SECONDS)
            if move is None:
                verdict = (False, "copy Terry: no 30-second Bitcoin price history to check his call against")
            else:
                mine = move if d.side == "Up" else -move
                verdict = ((True, "") if mine > 0 else
                           (False, f"copy Terry: Bitcoin moved {'up' if move >= 0 else 'down'} ${abs(move):.0f} "
                                   f"in the last 30 s, against his {d.side} call"))
            self._move_verdicts = {market_slug: verdict}
        if verdict[0]:
            return replace(d, reason=d.reason + "; Bitcoin moving his way")
        return Decision("skip", verdict[1])

    SERIES_MAX = 700

    def _chart_point(self, wslug: str, start: int, end: int, target: float | None, spot: float | None,
                     quote) -> None:
        """Remember one point for the status page's window chart (never affects trading)."""
        try:
            ws = self.window_series
            if ws.get("window") != wslug:
                ws = self.window_series = {"window": wslug, "start": start, "end": end, "target": target,
                                           "points": []}
            if target is not None:
                ws["target"] = target
            now = self._now()
            pts = ws["points"]
            if pts and now - pts[-1][0] < 0.9:
                return
            pts.append((round(now, 2), spot, quote.up_ask if quote else None, quote.down_ask if quote else None))
            if len(pts) > self.SERIES_MAX:
                del pts[: len(pts) - self.SERIES_MAX]
        except Exception:  # noqa: BLE001
            log.exception("chart point failed")

    def _late_sims(self, start: int, end: int, wslug: str) -> None:
        """The last minute of a window: only the simulations run (nothing is bought)."""
        try:
            market = self.gateway.market(start)
            if market is None or not market.open:
                return
            quote = self.gateway.quote(market.slug)
            now = self._now()
            if quote is None or now - quote.read_at > STALE_SECONDS:
                return
            tau = end - now
            price_at = getattr(self.spot, "price_at", None)
            self._chart_point(wslug, start, end, market.price_to_beat, price_at(now) if price_at else None, quote)
            self.terry_live.late_slug = market.slug if sims.LAST_TAU[0] <= tau <= sims.LAST_TAU[1] + 5 else None
            sims.step(self.ledger, self.s, wslug=wslug, market_slug=market.slug, start=start, tau=tau,
                      quote=quote, fee_rate=self.fee_rate_for(market), now=now, terry_live=self.terry_live)
        except Exception:  # noqa: BLE001 - simulations must never stop trading
            log.exception("last-minute simulation step failed")

    def _act(self, ctx: Ctx, snap: dict[str, Any], skip, existing: dict[str, Any] | None,
             resting: dict[str, Any] | None, sig, drift_note: str) -> dict[str, Any]:
        if resting is not None:
            self._resting_managed = True
            return self._manage_resting(resting, ctx, snap, skip)
        if existing:
            return skip(f"already traded this window ({existing['status']})")
        if not self.s.main_trades:
            # No simulated trades either: their losses would set the same halt
            # that stops strategy 24. The balance and account floor were
            # checked above, as always.
            return skip("the main strategy is off (PMUS_MAIN_TRADES=off)")
        if self.s.strategy == "copy_terry":
            d = terry.decision(self.terry_live.call, ctx.market.slug, ctx.quote, ctx.tau, self.s, self._now())
            if d.action == "buy" and self.s.terry_need_move:
                d = self._move_check(ctx.market.slug, d)
            snap.update(side=d.side, price=d.price, edge=None, chance=None, limit=d.limit)
            if d.action != "buy":
                return skip(d.reason)
            check = self.risk.entry(ctx.mode, float(d.limit or d.price), ctx.market.min_qty, ctx.buying_power)
            if not check.ok:
                return skip(f"would buy, but {check.reason}")
            self._enter(d, ctx.market, ctx.start, check.shares, ctx.mode, ctx.wslug)
            snap.update(action="buy", reason=d.reason)
            self.snapshot = snap
            self._log_decision(ctx.wslug, ctx.tau, snap, force=True)
            return snap
        only_side = None
        copy_note = ""
        if self.copy_feed is not None:
            if sig is not None and sig.side is not None and sig.chance is not None:
                only_side = sig.side
                copy_note = f"copying the practice bot ({sig.reason}{drift_note}): "
                if only_side not in ctx.chances:
                    snap.update(side=None, price=None, edge=None, chance=None, limit=None)
                    return skip(f"copy mode: {sig.reason}{drift_note}")
            elif self.s.copy_fallback != "own":
                snap.update(side=None, price=None, edge=None, chance=None, limit=None)
                return skip(f"copy mode: {sig.reason if sig else 'no signal'}")
        if self.s.entry == "hybrid" and self._maker_off is None:
            return self._post_resting(ctx, snap, skip, copy_note)
        side_chance = ctx.chances.get(only_side) if only_side else ctx.chances.get("Up")
        if side_chance is None:
            return skip("no chance to trade on")
        up_for_decide = side_chance if only_side in (None, "Up") else 1.0 - side_chance
        d = strategy.decide(up_chance=up_for_decide, quote=ctx.quote, tau=ctx.tau, settings=self.s,
                            shares=self.s.shares, fee_rate=ctx.rate, tick=ctx.tick, only_side=only_side)
        if copy_note:
            d = replace(d, reason=copy_note + d.reason)
        snap.update(side=d.side, price=d.price, edge=d.edge, chance=d.chance, limit=d.limit)
        if d.action != "buy":
            return skip(d.reason)
        check = self.risk.entry(ctx.mode, float(d.limit or d.price), ctx.market.min_qty, ctx.buying_power)
        if not check.ok:
            return skip(f"would buy, but {check.reason}")
        d2, why = self.recheck(d, ctx, check.shares)
        if d2 is None:
            return skip(why)
        if d2.limit != d.limit:
            d2 = replace(d2, reason=d2.reason + f"; limit lowered to {(d2.limit or 0) * 100:.0f}¢ "
                                               "with Bitcoin's newest price")
        self._enter(d2, ctx.market, ctx.start, check.shares, ctx.mode, ctx.wslug)
        snap.update(action="buy", reason=d2.reason, chance=d2.chance, edge=d2.edge, limit=d2.limit)
        self.snapshot = snap
        self._log_decision(ctx.wslug, ctx.tau, snap, force=True)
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
            self.ledger.update_trade(tid, status="unfilled", order_id=fill.order_id, note=fill.note,
                                     entry_how="taker")
            self.ledger.event("trade", f"{d.side} at {d.price * 100:.0f}¢ didn't fill: {fill.note}")
            return
        fee_note = self._note_fee(fill, market) if mode == "live" else ""
        note = "; ".join(x for x in (fill.note, fee_note) if x) or None
        self.ledger.update_trade(tid, status="open", qty_filled=fill.filled, avg_price=fill.avg_price,
                                 fee_usd=fill.fee_usd, cost_usd=fill.cost_usd, order_id=fill.order_id,
                                 note=note, entry_how="taker")
        what = "Bought" if mode == "live" else "Simulated buy:"
        self.ledger.event("trade", f"{what} {fill.filled:g} {d.side} at {(fill.avg_price or 0) * 100:.1f}¢ "
                                   f"+ ${fill.fee_usd:.2f} fee ({d.reason})"
                                   + (f" [{fee_note}]" if fee_note else "") + ".",
                          level="warning" if mode == "live" else "info")

    # -- hybrid entry: resting orders ---------------------------------------------
    # Trade status while a hybrid trade is being worked: "resting" between
    # steps (with or without an order on the book), "pending" while an order
    # is being placed (so an interruption is flagged at the next start and
    # never sent twice), then "open" / "unfilled" / "uncertain".
    def _venue(self, mode: str):
        if mode == "live":
            if self.live_venue is None:
                raise SafetyStop("a real resting order needs the account connection, which isn't set up")
            return self.live_venue
        return self.sim_venue

    def _blob_key(self, tid: int) -> str:
        return f"resting:{tid}"

    def _blob(self, tid: int) -> dict[str, Any]:
        return dict(self.ledger.get(self._blob_key(tid)) or {"done_qty": 0.0, "done_fee": 0.0,
                                                             "max_price": 0.0, "last_cancel": 0.0})

    def _set_blob(self, tid: int, **fields: Any) -> None:
        blob = self._blob(tid)
        blob.update(fields)
        self.ledger.set(self._blob_key(tid), blob)

    def _cancel_market_quietly(self, slug: str) -> None:
        """Best effort: cancel every open order in one market (live account only)."""
        if self.exchange is None or not slug:
            return
        try:
            self.exchange.cancel_all([slug])
        except Exception:  # noqa: BLE001
            log.warning("couldn't cancel open orders in %s", slug, exc_info=True)

    def _mark_uncertain(self, t: dict[str, Any], why: str, *, sweep: bool = True) -> None:
        """Something about a trade didn't add up. Real money: take everything in
        its market off the book, mark it, halt. Dry run: just close it out.

        ``sweep``: a resting order might still be on (or on its way to) the
        book, so keep cancelling everything in that market every few seconds
        until the window ends (runner._sweep). Not for immediate-or-cancel
        orders, which can't rest: then the owner's own orders in that market
        are left alone."""
        if t["mode"] == "live":
            self._cancel_market_quietly(t["market_slug"])
            self.ledger.update_trade(t["id"], status="uncertain", order_id=None, note=why[:300])
            if sweep:
                self.ledger.set(f"sweep:{t['id']}", True)
            self.risk.halt(f"Stopped for safety: {why}"
                           + (". The bot cancels every order in that market every few seconds until its "
                              "window ends, so don't place orders there in the app before then" if sweep else ""))
        else:
            filled = float((self.ledger.trade_for_window(t["window_slug"]) or t)["qty_filled"] or 0.0)
            self.ledger.update_trade(t["id"], status="open" if filled > 0 else "failed", order_id=None,
                                     note=why[:300])
        self.ledger.set(self._blob_key(t["id"]), None)

    def _post_resting(self, ctx: Ctx, snap: dict[str, Any], skip, copy_note: str) -> dict[str, Any]:
        """Hybrid entry, no trade yet this window: rest a buy at the bid, or not."""
        if ctx.tau <= self.s.maker_take_seconds:
            return skip(f"hybrid: no resting order this window, and the ask is only bought to finish one "
                        f"({int(ctx.tau)}s left)")
        post, why = hybrid.choose_post(ctx.chances, ctx.quote, ctx.tau, self.s)
        snap.update(side=post.side if post else None, price=post.price if post else None,
                    edge=post.edge if post else None, chance=post.chance if post else None)
        if post is None:
            return skip(f"hybrid: {copy_note}{why}")
        check = self.risk.entry(ctx.mode, post.price, ctx.market.min_qty, ctx.buying_power)
        if not check.ok:
            return skip(f"would rest a buy, but {check.reason}")
        if self.instant_spot:
            chance, why = self._fresh_chance(ctx, post.side)
            if chance is None or chance - post.price < self.s.maker_edge_min - 1e-9:
                return skip(why or f"Bitcoin moved against {post.side} while deciding "
                                   f"(chance now {chance * 100:.1f}%)")
            post = hybrid.Post(post.side, post.price, chance, chance - post.price)
        return self._place_resting(ctx, snap, skip, post.side, post.price, check.shares, post.chance,
                                   post.edge, copy_note, tid=None)

    def _place_resting(self, ctx: Ctx, snap, skip, side: str, price: float, qty: float, chance: float,
                       edge: float, copy_note: str, tid: int | None) -> dict[str, Any]:
        now = self._now()
        new_row = tid is None
        if new_row:
            tid = self.ledger.begin_trade(
                window_slug=ctx.wslug, market_slug=ctx.market.slug, window_start=ctx.start,
                window_end=ctx.end, mode=ctx.mode, side=side, book_side="BID" if side == "Up" else "ASK",
                limit_price=price, yes_price=price if side == "Up" else round(1.0 - price, 6),
                chance=chance, edge=edge, qty_requested=qty, idempotency_key=f"pmus-rest-{ctx.market.slug}",
                opened_ts=now)
            if tid is None:
                return skip("already traded this window")
        else:
            # Placing an order: if the app stops mid-way, the next start flags it.
            self.ledger.update_trade(tid, status="pending")
        t = self.ledger.trade_for_window(ctx.wslug) or {}
        trade_mode = t.get("mode", ctx.mode)
        try:
            venue = self._venue(trade_mode)
            oid = venue.post(side, price, qty, ctx.market, ctx.end - self.s.min_seconds_left)
        except hybrid.Refused as exc:
            self._maker_refusals += 1
            if new_row:
                self.ledger.discard_pending(tid)
            else:
                self.ledger.update_trade(tid, status="resting")
                self._set_blob(tid, last_cancel=now)
            if self._maker_refusals >= MAKER_REFUSALS_TO_STOP:
                self._maker_off = (f"the exchange refused {self._maker_refusals} resting orders in a row "
                                   f"(last: {exc}); buying at the ask for the rest of this run")
                self.ledger.event("hybrid", f"Resting orders given up: {self._maker_off}.", level="warning")
            return skip(f"hybrid: {exc}")
        except hybrid.Unconfirmed as exc:
            # The market was cancelled, but an order still on its way could
            # land after that: stop, keep sweeping the market, let the owner look.
            self._mark_uncertain(t, f"{exc}. An order still on its way could rest on the book; check the "
                                    "Polymarket US app, then resume")
            return skip(f"stopped for safety: {exc}")
        except BaseException as exc:
            if isinstance(exc, Exception):
                self._mark_uncertain(t, f"resting order not placed cleanly: {exc}")
                return skip(f"stopped for safety: {exc}" if trade_mode == "live" else f"resting order failed: {exc}")
            raise  # Ctrl+C etc.: the row stays "pending" and the next start flags it
        self._maker_refusals = 0
        try:
            blob = self._blob(tid)
            self._set_blob(tid, max_price=max(float(blob.get("max_price") or 0.0), price))
            self.ledger.update_trade(tid, status="resting", order_id=oid, limit_price=price,
                                     yes_price=price if side == "Up" else round(1.0 - price, 6),
                                     entry_how="maker", chance=chance)
        except Exception as exc:  # noqa: BLE001 - an order on the book the record doesn't know about
            try:
                self._venue(trade_mode).cancel(oid, ctx.market.slug)
            except Exception:  # noqa: BLE001
                log.exception("cancelling an unrecorded resting order failed")
            self._mark_uncertain(t, f"a resting order was placed but couldn't be recorded ({exc}); "
                                    "it was cancelled")
            return skip(f"stopped for safety: {exc}")
        what = "Resting buy" if trade_mode == "live" else "Simulated resting buy:"
        text = (f"{what} {qty:g} {side} at {price * 100:.0f}¢, no fee if filled "
                f"({copy_note}chance {chance * 100:.1f}%, edge {edge * 100:+.1f}¢).")
        if new_row:
            self.ledger.event("trade", text, level="warning" if trade_mode == "live" else "info")
        else:
            log.info("re-posted: %s", text)  # moves and re-posts: the log file, not the page
        snap.update(action="post", reason=f"{qty:g} {side} at {price * 100:.0f}¢ "
                                          f"(chance {chance * 100:.1f}%, edge {edge * 100:+.1f}¢, no fee)",
                    side=side, price=price, chance=chance, edge=edge)
        self.snapshot = snap
        self._log_decision(ctx.wslug, ctx.tau, snap, force=True)
        return snap

    def _apply_fills(self, t: dict[str, Any], st: hybrid.OrderState) -> dict[str, Any]:
        """Fold the active order's fills into the trade. Live: checked against the position."""
        blob = self._blob(t["id"])
        total = float(blob.get("done_qty") or 0.0) + st.filled
        fee = round(float(blob.get("done_fee") or 0.0) + st.fee, 4)
        had = float(t["qty_filled"] or 0.0)
        if total <= had + 1e-9:
            return t
        side = t["side"]
        if t["mode"] == "live":
            held, cost = self._venue("live").position(side, t["market_slug"])
            if held + 1e-9 < total:
                raise SafetyStop(f"the order says {total:g} filled but the account holds {held:g} "
                                 f"{side} in {t['market_slug']}")
            if held > float(t["qty_requested"]) + 1e-9:
                raise SafetyStop(f"the account holds {held:g} {side} in {t['market_slug']}, more than this "
                                 f"trade's {float(t['qty_requested']):g}")
            max_price = float(blob.get("max_price") or t["limit_price"] or 0.0)
            fee_each = fee / held if held else 0.0
            per = cost / held if held else 0.0
            if per > max_price + fee_each + 0.005 or per <= 0:
                raise SafetyStop(f"resting {side} contracts cost {per:.4f} each, above the {max_price:.2f} limit")
            paid = per - fee_each if per > max_price + 0.005 else per
            qty, avg = held, round(paid, 6)
        else:
            qty = total
            added_cost = (total - had) * float(t["limit_price"])
            avg = round((float(t["cost_usd"] or 0.0) + added_cost) / qty, 6)
        self.ledger.update_trade(t["id"], qty_filled=qty, avg_price=avg, cost_usd=round(qty * avg, 4),
                                 fee_usd=fee)
        what = "Resting order filled:" if t["mode"] == "live" else "Simulated resting order filled:"
        self.ledger.event("trade", f"{what} {qty - had:g} {side} at {float(t['limit_price']) * 100:.0f}¢ "
                                   f"(maker{', fee $' + format(fee, '.2f') if fee else ', no fee'}).",
                          level="warning" if t["mode"] == "live" else "info")
        return self.ledger.trade_for_window(t["window_slug"]) or t

    def _close_order(self, t: dict[str, Any], st: hybrid.OrderState) -> dict[str, Any]:
        """The active order is final: move its fills into the done totals."""
        blob = self._blob(t["id"])
        self._set_blob(t["id"], done_qty=float(blob.get("done_qty") or 0.0) + st.filled,
                       done_fee=round(float(blob.get("done_fee") or 0.0) + st.fee, 4),
                       last_cancel=self._now())
        self.ledger.update_trade(t["id"], order_id=None)
        return self.ledger.trade_for_window(t["window_slug"]) or t

    def _pull_resting(self, t: dict[str, Any], why: str) -> None:
        """Take the trade's resting order off the book (the trade may rest again later)."""
        t = self.ledger.trade_for_window(t["window_slug"]) or t
        if t["status"] != "resting" or not t.get("order_id"):
            return
        try:
            st = self._venue(t["mode"]).cancel(t["order_id"], t["market_slug"])
            t = self._apply_fills(t, st)
            t = self._close_order(t, st)
            log.info("took the resting order off the book: %s", why)
            if float(t["qty_requested"]) - float(t["qty_filled"] or 0.0) <= 1e-9:
                self._close_out(t, "the resting order filled in full")
        except Exception as exc:  # noqa: BLE001
            self._mark_uncertain(t, f"{why}; and the resting order couldn't be cancelled cleanly ({exc})")

    def _close_out(self, t: dict[str, Any], why: str) -> None:
        """Cancel the trade's resting order (if any), count what filled, and
        close the trade: open (to settle) if anything filled, else unfilled."""
        t = self.ledger.trade_for_window(t["window_slug"]) or t
        try:
            if t.get("order_id"):
                st = self._venue(t["mode"]).cancel(t["order_id"], t["market_slug"])
                t = self._apply_fills(t, st)
                t = self._close_order(t, st)
            filled = float(t["qty_filled"] or 0.0)
            self.ledger.update_trade(t["id"], status="open" if filled > 0 else "unfilled", order_id=None,
                                     note=((t.get("note") + "; ") if t.get("note") else "") + why)
            self.ledger.set(self._blob_key(t["id"]), None)
        except Exception as exc:  # noqa: BLE001
            self._mark_uncertain(t, f"{why}; and the resting order couldn't be closed out cleanly ({exc})")

    def _finished(self, t: dict[str, Any], snap: dict[str, Any], skip, why: str) -> dict[str, Any]:
        self._close_out(t, why)
        t = self.ledger.trade_for_window(t["window_slug"]) or t
        if t["status"] == "uncertain":
            return skip(f"stopped for safety: {t.get('note')}")
        return skip(f"{'trade open' if t['status'] == 'open' else 'no trade'} this window: {why}")

    def _manage_resting(self, t: dict[str, Any], ctx: Ctx, snap: dict[str, Any], skip) -> dict[str, Any]:
        """This window's trade has (or may again have) a buy resting on the book."""
        side = t["side"]
        chance = ctx.chances.get(side)
        try:
            venue = self._venue(t["mode"])
            oid = t.get("order_id")
            if oid:
                st = venue.poll(oid, ctx.quote)
                t = self._apply_fills(t, st)
                if st.terminal:
                    t = self._close_order(t, st)
                    oid = None
            filled = float(t["qty_filled"] or 0.0)
            remaining = float(t["qty_requested"]) - filled
            if remaining <= 1e-9:
                return self._finished(t, snap, skip, "the resting order filled in full")
            snap.update(side=side, chance=chance, price=float(t["limit_price"]))
            if oid:
                action, new_price, why = hybrid.keep_or_move(side, float(t["limit_price"]), chance, ctx.quote,
                                                             ctx.tau, self.s)
                if action == "keep":
                    snap.update(action="resting", reason=f"{side}: {why}")
                    self.snapshot = snap
                    self._log_decision(ctx.wslug, ctx.tau, snap)
                    return snap
                st = venue.cancel(oid, t["market_slug"])
                t = self._apply_fills(t, st)
                t = self._close_order(t, st)
                filled = float(t["qty_filled"] or 0.0)
                remaining = float(t["qty_requested"]) - filled
                if remaining <= 1e-9:
                    return self._finished(t, snap, skip, "the resting order filled in full")
                if action == "move" and new_price is not None and chance is not None:
                    qty = self._capped_qty(t, remaining, new_price)
                    if qty <= 0:
                        return self._finished(t, snap, skip, "no room under the per-trade cap to move up")
                    return self._place_resting(ctx, snap, skip, side, new_price, qty, chance,
                                               chance - new_price, "", tid=t["id"])
                if ctx.tau > self.s.maker_take_seconds:
                    return skip(f"cancelled the resting {side} buy: {why}; may rest one again")
            elif ctx.tau > self.s.maker_take_seconds:
                if self._maker_off is not None:
                    return skip(f"hybrid: {self._maker_off}")
                last = float(self._blob(t["id"]).get("last_cancel") or 0.0)
                if self._now() - last < REPOST_SECONDS:
                    return skip("waiting a moment before resting a buy again")
                post, why = hybrid.choose_post({side: chance} if chance is not None else {}, ctx.quote,
                                               ctx.tau, self.s)
                if post is None:
                    return skip(f"hybrid: {why}")
                qty = self._capped_qty(t, remaining, post.price)
                if qty <= 0:
                    return self._finished(t, snap, skip, "no room under the per-trade cap")
                return self._place_resting(ctx, snap, skip, side, post.price, qty, post.chance, post.edge,
                                           "", tid=t["id"])
            # Time's up for resting: buy the rest at the ask if the edge after the fee clears.
            return self._take_rest(t, ctx, snap, skip)
        except HttpError as exc:
            # Couldn't check on it: take it off the book (or stop, if that fails too).
            self._pull_resting(t, f"couldn't check the resting order ({exc})")
            return skip(f"couldn't check the resting order: {exc}")
        except Exception as exc:  # noqa: BLE001 - SafetyStop and anything unexpected
            self._mark_uncertain(t, str(exc))
            return skip(f"stopped for safety: {exc}" if t["mode"] == "live" else f"resting order problem: {exc}")

    def _resting_stop_reason(self, t: dict[str, Any]) -> str | None:
        """Reasons to stop resting at once (and not buy at the ask either)."""
        if t["mode"] == "live" and self.effective_mode() != "live":
            return "real money was disarmed: cancelled the resting order"
        halted = self.risk.halted()
        if halted:
            return f"trading halted ({halted}): cancelled the resting order"
        return None

    def _capped_qty(self, t: dict[str, Any], remaining: float, price: float) -> float:
        """Contracts that still fit under the per-trade dollar cap at ``price``."""
        room = self.s.max_trade_usd - float(t["cost_usd"] or 0.0)
        if price <= 0:
            return 0.0
        return float(max(0, min(int(remaining + 1e-9), int(room / price + 1e-9))))

    def _take_rest(self, t: dict[str, Any], ctx: Ctx, snap: dict[str, Any], skip) -> dict[str, Any]:
        side = t["side"]
        chance = ctx.chances.get(side)
        filled = float(t["qty_filled"] or 0.0)
        remaining = float(t["qty_requested"]) - filled
        if chance is None or ctx.tau < self.s.min_seconds_left:
            return self._finished(t, snap, skip, "time's up for resting; no taker buy")
        d = hybrid.taker_decision(side, chance, ctx.quote, ctx.tau, self.s, remaining, ctx.rate, ctx.tick)
        if d.action != "buy" or d.price is None:
            return self._finished(t, snap, skip, f"resting buy unfilled; at the ask: {d.reason}")
        qty = self._capped_qty(t, remaining, float(d.limit or d.price))
        if qty < max(ctx.market.min_qty, 1.0):
            return self._finished(t, snap, skip, "no room under the per-trade cap to buy the rest")
        d2, why = self.recheck(d, ctx, qty)
        if d2 is None:
            return self._finished(t, snap, skip, why)
        prior_qty, prior_cost = filled, 0.0
        if t["mode"] == "live" and filled > 0:
            prior_qty, prior_cost = self._venue("live").position(side, t["market_slug"])
        executor = self.live_exec if t["mode"] == "live" else self.dry
        if executor is None:
            raise SafetyStop("no order route for a live trade")
        if t["mode"] != "live":
            self.dry.fee_rate = ctx.rate
        # Buying: if this is interrupted, the trade stays "pending" and is
        # flagged at the next start; it's never sent a second time.
        self.ledger.update_trade(t["id"], status="pending")
        try:
            fill = executor.buy(d2, ctx.market, qty, f"pmus-{ctx.market.slug}-{side}-take"[:120],
                                prior_qty=prior_qty, prior_cost=prior_cost)
        except Exception as exc:  # noqa: BLE001 - never leave it half-recorded or send it again
            self._mark_uncertain(t, f"an error happened while buying the rest at the ask ({exc})", sweep=False)
            return skip(f"stopped for safety: {exc}" if t["mode"] == "live" else f"buy at the ask failed: {exc}")
        if fill.filled > 0:
            total = filled + fill.filled
            cost = float(t["cost_usd"] or 0.0) + fill.cost_usd
            fee = round(float(t["fee_usd"] or 0.0) + fill.fee_usd, 4)
            fee_note = self._note_fee(fill, ctx.market) if t["mode"] == "live" else ""
            self.ledger.update_trade(t["id"], qty_filled=total, cost_usd=round(cost, 4),
                                     avg_price=round(cost / total, 6), fee_usd=fee,
                                     entry_how="maker+taker" if filled > 0 else "taker",
                                     note=fee_note or None)
            what = "Bought" if t["mode"] == "live" else "Simulated buy:"
            self.ledger.event("trade", f"{what} {fill.filled:g} {side} at the ask "
                                       f"{(fill.avg_price or 0) * 100:.1f}¢ + ${fill.fee_usd:.2f} fee "
                                       f"(the resting order didn't fill; {d2.reason}).",
                              level="warning" if t["mode"] == "live" else "info")
        else:
            self.ledger.event("trade", f"{side} at the ask {d2.price * 100:.0f}¢ didn't fill: {fill.note}")
        return self._finished(t, snap, skip, "bought the rest at the ask" if fill.filled > 0
                              else f"the buy at the ask didn't fill ({fill.note})")

    def _sweep(self, now: float, current_wslug: str) -> None:
        """Every cycle, before anything else:
        - resting trades whose time is up but that no cycle closed (e.g. after
          network trouble): cancel and close them, without a taker buy;
        - a trade still marked as being placed (a placement that never
          finished being recorded): mark it uncertain and stop;
        - real trades in an unknown state that may involve a resting order,
          whose window isn't over: cancel every order in their market every
          few seconds (a slow order could still land on the book)."""
        for t in self.ledger.open_trades():
            try:
                if t["status"] == "resting":
                    if t["window_slug"] != current_wslug or t["window_end"] - now < self.s.min_seconds_left:
                        self._close_out(t, "time ran out for the resting order")
                elif t["status"] == "pending":
                    # Orders are placed within one cycle: a trade still being
                    # "placed" at the start of the next one was never finished.
                    self._mark_uncertain(t, "an order's placement never finished being recorded")
                elif (t["status"] == "uncertain" and t["mode"] == "live" and now < t["window_end"]
                      and self.ledger.get(f"sweep:{t['id']}")):
                    if now - self._orphan_swept.get(t["id"], -1e18) >= ORPHAN_SWEEP_SECONDS:
                        self._orphan_swept[t["id"]] = now
                        self._cancel_market_quietly(t["market_slug"])
            except Exception as exc:  # noqa: BLE001 - one bad row must not stop every cycle
                log.exception("sweeping trade %s failed", t.get("id"))
                try:
                    self._mark_uncertain(t, f"couldn't close out this trade ({exc})")
                except Exception:  # noqa: BLE001
                    log.exception("marking trade %s uncertain failed", t.get("id"))

    def shutdown(self) -> None:
        """Called when the bot stops: no resting order is left behind."""
        for t in self.ledger.open_trades():
            try:
                if t["status"] == "resting":
                    self._close_out(t, "the bot stopped")
                elif t["status"] == "pending" and t["mode"] == "live":
                    # Interrupted while placing: nothing may stay on the book;
                    # the next start flags the trade.
                    self._cancel_market_quietly(t["market_slug"])
            except Exception:  # noqa: BLE001
                log.exception("closing trade %s at stop failed", t.get("id"))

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
    def poll_period(self) -> float:
        if self.instant_spot:
            return self.s.poll_seconds
        return max(REST_POLL_FLOOR_SECONDS, self.s.poll_seconds)

    def run(self, sleep=time.sleep, *, started: bool = False) -> None:
        if not started:
            self.startup()
        errors = 0
        period = self.poll_period()
        try:
            while not self.stop_requested and not self.ledger.get("stop_requested"):
                began = self._now()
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
                spent = self._now() - began
                pause = max(0.2, period - spent) if errors < 5 else min(30.0, 2.0 * errors)
                if sleep is time.sleep and errors < 5:
                    # A new Terry call ends the pause at once.
                    self.wake.wait(pause)
                    self.wake.clear()
                else:
                    sleep(pause)
        finally:
            try:
                self.shutdown()
            except Exception:  # noqa: BLE001
                log.exception("closing resting orders at stop failed")
        self.ledger.set("stop_requested", False)
        self.ledger.event("stop", "Bot stopped.")
        self.snapshot = {**self.snapshot, "state": "stopped"}
