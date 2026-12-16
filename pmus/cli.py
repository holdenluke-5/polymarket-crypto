"""Commands: run, check, arm, disarm, resume, stop, report.

    python -m pmus run       start the bot and the status page (dry run unless armed)
    python -m pmus check     read-only test: market data, Bitcoin prices, and
                             (if keys are in secrets.env) your balance
    python -m pmus arm       turn real-money trading on (asks you to type ARM)
    python -m pmus arm-xpair allow real strategy 24 orders (Kalshi + Polymarket US; asks for ARM)
    python -m pmus disarm    turn real-money trading off (strategy 24 too)
    python -m pmus resume    clear a halt (after a safety stop or a Stop)
    python -m pmus stop      ask a running bot to stop
    python -m pmus report    print today's and all-time results
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import sys
import time
import webbrowser

from pmus import __version__, clock, config
from pmus.auth import AuthError, Signer
from pmus.exchange import Exchange
from pmus.executor import LiveExecutor
from pmus.gateway import Gateway
from pmus.http import Client, HttpError
from pmus.ledger import Ledger
from pmus.risk import Risk
from pmus.spot import LiveSpotFeed, SpotFeed

ARM_PHRASE = "ARM"
ALREADY_RUNNING = 3  # exit code of "run" when another copy has the lock (start_us_bot.bat reads it)
_run_lock = None     # held until the process ends (runlock.py)


def _setup_logging(settings: config.Settings) -> None:
    path = settings.home / "logs" / "pmus.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)


def _load() -> tuple[config.Settings, Ledger]:
    config.ensure_files()
    settings, problems = config.load()
    for p in problems:
        print(f"Setting problem: {p}")
    return settings, Ledger(settings.db_path)


def _exchange(settings: config.Settings, http: Client) -> Exchange | None:
    if not settings.has_keys:
        return None
    return Exchange(http, Signer(settings.key_id, settings.secret_key))


def _open_window(url: str) -> None:
    """The desktop app's own window (desktop_app\\launch.vbs, Edge app mode) if it's
    installed, otherwise the default browser."""
    import subprocess
    import sys

    vbs = config.app_home() / "desktop_app" / "launch.vbs"
    if sys.platform == "win32" and vbs.is_file():
        try:
            subprocess.Popen(["wscript.exe", str(vbs)], close_fds=True)
            return
        except OSError:
            pass
    webbrowser.open(url)


def cmd_run(args: argparse.Namespace) -> int:
    """Start the bot, unless another copy is running from the same folder."""
    global _run_lock
    from pmus import runlock

    # Before anything else: starting clears the stop request and cancels open
    # orders, which must never happen to a copy that's still trading.
    _run_lock = runlock.acquire(
        config.app_home(), wait=runlock.WAIT_SECONDS,
        on_wait=lambda: print("Another copy of the bot is running. Waiting a few seconds in case it's stopping..."))
    if _run_lock is None:
        print("The bot is already running in another window, so this copy didn't start.")
        if not args.no_browser:
            _open_window(f"http://127.0.0.1:{int(config.load()[0].port)}")
        return ALREADY_RUNNING
    return _run(args)


def _run(args: argparse.Namespace) -> int:
    from pmus import keepawake
    from pmus.runner import Bot
    from pmus.status_server import main_strategy_name, serve, status_payload

    settings, ledger = _load()
    _setup_logging(settings)
    http = Client()
    exchange = live = None
    if settings.live:
        try:
            exchange = _exchange(settings, http)
        except AuthError as exc:
            ledger.event("keys", f"Live mode is set but the keys don't work: {exc}", level="error")
            print(f"Keys problem: {exc}\nRunning as a dry run.")
        if exchange:
            live = LiveExecutor(exchange)
    # Live prices: Coinbase and Kraken streamed, Bitstamp and Gemini read
    # every second, all in the background (PMUS_PRICE_STREAMS=off: as before).
    spot = (LiveSpotFeed(Client(timeout=3.0, retries=0), settings.max_spot_spread_usd)
            if settings.price_streams else SpotFeed(http, settings.max_spot_spread_usd))
    bot = Bot(settings, ledger, Gateway(http, settings.timeframe, settings.window_seconds),
              spot, exchange=exchange, live_executor=live)

    def stop() -> str:
        bot.stop_requested = True
        return "Stopping after the current check."

    def disarm() -> str:
        ledger.set("armed", False)
        ledger.set("xpair_armed", False)
        ledger.event("disarm", "Real money disarmed from the status page.", level="warning")
        return "Real-money trading is off."

    ledger.set("stop_requested", False)
    port = int(settings.port)
    try:
        serve(lambda: status_payload(bot, ledger, settings),
              {"/api/stop": stop, "/api/disarm": disarm}, port, settings.timeframe)
    except OSError as exc:
        print(f"Couldn't open the status page on port {port} ({exc}). Is the bot already running?")
        return 1
    url = f"http://127.0.0.1:{port}"
    bot.startup()  # before printing the mode: it decides whether live is allowed
    print(f"Polymarket US bot {__version__}: {bot.mode_text()}\n"
          f"Main strategy: {main_strategy_name(settings) if settings.main_trades else 'off'}\nStatus page: {url}\n"
          "Close this window or press Ctrl+C to stop.")
    if not args.no_browser:
        _open_window(url)
    import threading

    def terry_loop() -> None:
        while True:
            bot.terry.maybe_poll()
            bot.terry_live.maybe_poll()
            time.sleep(min(3.0, max(0.05, bot.terry_live.current_every())))

    threading.Thread(target=terry_loop, name="terry-monitor", daemon=True).start()
    # Ideas 23-27 (explore.py): simulations only, in their own thread.
    try:
        from pmus import explore

        bot.explorer = explore.start(ledger, settings, spot)
    except Exception as exc:  # noqa: BLE001 - never stop the bot over a simulation
        bot.explorer = None
        print(f"Explore simulations didn't start: {exc}")
    # Is a newer version on GitHub? (read-only; the status page says so)
    try:
        from pmus import updates

        bot.updates = updates.start()
    except Exception:  # noqa: BLE001 - never stop the bot over this
        bot.updates = None
    # Strategy 24 traded (xpair.py): dry run unless PMUS_XPAIR=live and armed twice.
    try:
        from pmus import xpair

        bot.xpair = xpair.start(settings, ledger, bot, exchange)
        if bot.xpair is not None:
            print(f"Strategy 24: {bot.xpair.mode_text()}")
    except Exception as exc:  # noqa: BLE001 - never stop the main bot over strategy 24
        bot.xpair = None
        print(f"Strategy 24 didn't start: {exc}")
    keepawake.on()
    try:
        bot.run(started=True)
    except KeyboardInterrupt:
        pass
    finally:
        keepawake.off()
        spot.close()
    print("Stopped.")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    settings = config.load()[0]
    http = Client()
    ok = True
    gw = Gateway(http, settings.timeframe, settings.window_seconds)
    now = time.time()
    start = clock.window_start(now, settings.window_seconds)
    print(f"Mode in config.env: {settings.mode}. Window: {clock.event_slug(start, settings.timeframe)}")
    try:
        m = gw.market(start)
        if m is None:
            print("  Polymarket US: this window's market wasn't found.")
            ok = False
        else:
            q = gw.quote(m.slug)
            print(f"  Polymarket US market {m.slug}: {m.status}, price to beat {m.price_to_beat}, "
                  f"Yes bid/ask {q.yes_bid if q else None}/{q.yes_ask if q else None}, fee coefficient {m.fee_coef}")
    except HttpError as exc:
        print(f"  Polymarket US gateway problem: {exc}")
        ok = False
    feed = SpotFeed(http, settings.max_spot_spread_usd)
    reading = feed.read()
    print(f"  Bitcoin: {reading.price} from {reading.sources}"
          + (f" (set aside as off: {', '.join(reading.set_aside)})" if reading.set_aside else "")
          + (f" (problem: {reading.problem})" if reading.problem else ""))
    print(f"  Volatility (per second): {feed.sigma()}")
    if reading.problem:
        ok = False
    if settings.price_streams:
        # The live price streams the bot uses while running (spot.LiveSpotFeed).
        live = LiveSpotFeed(Client(timeout=3.0, retries=0), settings.max_spot_spread_usd)
        try:
            deadline = time.time() + 8.0
            while time.time() < deadline:
                r = live.read()
                if all(r.how.get(name) == "stream" for name in live.streams) and r.price is not None:
                    break
                time.sleep(0.25)
            r = live.read()
            streamed = [name for name in live.streams if r.how.get(name) == "stream"]
            print(f"  Live Bitcoin streams: {', '.join(streamed) or 'none'} connected"
                  + (f"; not yet: {', '.join(n for n in live.streams if n not in streamed)} "
                     f"({'; '.join(f'{k}: {v}' for k, v in dict(live.errors).items() if 'stream' in k) or 'no message yet'}). "
                     "The bot reads those exchanges every second instead." if len(streamed) < len(live.streams)
                     else "") + (f" Combined price {r.price:,.2f}." if r.price else ""))
        finally:
            live.close()
    sec = config.read_env_file(settings.home / "secrets.env")
    if sec.get("PMUS_KEY_ID") and sec.get("PMUS_SECRET_KEY"):
        try:
            ex = Exchange(http, Signer(sec["PMUS_KEY_ID"], sec["PMUS_SECRET_KEY"]))
            bal = ex.balance()
            skew = (time.time() - ex.last_server_time) if ex.last_server_time else None
            print(f"  Your account: balance {bal.current} {bal.currency}, buying power {bal.buying_power}"
                  + (f", clock difference {skew:+.1f}s" if skew is not None else ""))
            print(f"  Open positions: {len(ex.positions())}")
        except (AuthError, HttpError) as exc:
            print(f"  Your account: couldn't read it ({exc}).")
            ok = False
    else:
        print("  Your account: no API keys in secrets.env (fine for a dry run).")
    feed.close()
    print("All good." if ok else "Some checks failed (see above).")
    return 0 if ok else 1


def cmd_arm(args: argparse.Namespace) -> int:
    settings, ledger = _load()
    if not settings.live:
        print("config.env says PMUS_MODE=dry_run. Change it to live first, then run this again.")
        return 1
    if not settings.has_keys:
        print("secrets.env has no API keys. Add your key ID and secret key from polymarket.us/developer.")
        return 1
    http = Client()
    try:
        ex = Exchange(http, Signer(settings.key_id, settings.secret_key))
        bal = ex.balance()
    except (AuthError, HttpError) as exc:
        print(f"Couldn't read your Polymarket US account with those keys: {exc}")
        return 1
    print("\nREAL MONEY. Read this before arming.\n")
    print(f"  Account balance: {bal.current} {bal.currency} (buying power {bal.buying_power})")
    print(f"  Each trade: up to {settings.shares:g} contracts and ${settings.max_trade_usd:.2f}, plus the fee")
    print(f"  Stops for the day after losing ${settings.daily_loss_limit_usd:.2f}, "
          f"{settings.max_consecutive_losses:g} losses in a row, or {settings.max_trades_per_day:g} trades")
    if not settings.main_trades:
        print("  The main strategy is off now (PMUS_MAIN_TRADES=off), so it places no orders. If you turn it "
              "back on while armed, it trades real money after a restart.")
    print("  Trades are real and can lose money. Nothing about the practice results guarantees profit.")
    from pmus.status_server import readiness
    ready = readiness(ledger, settings)
    print(f"  Ready to trade bigger than 2 contracts? {ready['verdict']}")
    for item in ready["checks"]:
        print(f"    [{'x' if item['ok'] else ' '}] {item['text']}")
    print("  You can stop any time: the Stop/Disarm buttons, 'Stop the bot', or closing its window.\n")
    if input(f"Type {ARM_PHRASE} to turn on real-money trading: ").strip() != ARM_PHRASE:
        print("Not armed.")
        return 1
    ledger.set("armed", True)
    ledger.event("arm", "Real money ARMED by the owner.", level="warning",
                 data={"shares": settings.shares, "max_trade_usd": settings.max_trade_usd,
                       "daily_loss_limit_usd": settings.daily_loss_limit_usd})
    print("Armed. Restart the bot for it to start placing real orders.")
    return 0


def cmd_arm_xpair(args: argparse.Namespace) -> int:
    """Strategy 24 live: a second, separate arm step for the Kalshi side."""
    from pmus import xpair
    from pmus.kalshi import KalshiAuthError, KalshiExchange, KalshiSigner

    settings, ledger = _load()
    if not settings.live or settings.xpair != "live":
        print("config.env needs PMUS_MODE=live and PMUS_XPAIR=live first.")
        return 1
    if settings.xpair_clash:
        print("The main bot trades 15-minute windows (PMUS_TIMEFRAME=15m). Strategy 24 uses the same "
              "Polymarket US markets, so it only trades live with PMUS_MAIN_TRADES=off or PMUS_TIMEFRAME=5m.")
        return 1
    if not settings.has_kalshi_keys:
        print("secrets.env needs KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_FILE (the path of Kalshi's .key file).")
        return 1
    try:
        kex = KalshiExchange(Client(), KalshiSigner.from_file(settings.kalshi_key_id, settings.kalshi_key_file))
        bal = kex.balance_usd()
    except (KalshiAuthError, HttpError) as exc:
        print(f"Couldn't read your Kalshi account with that key: {exc}")
        return 1
    print("\nREAL MONEY ON TWO EXCHANGES. Read this before arming strategy 24.\n")
    print(f"  Kalshi balance: ${bal:.2f}" if bal is not None else "  Kalshi balance: unknown")
    print(f"  Each pair: {settings.xpair_contracts:g} contracts on each side, at most "
          f"${settings.xpair_max_pair_usd:.2f} for both, locking in at least "
          f"{settings.xpair_min_profit * 100:.1f}¢ a pair after fees when both fill")
    print("  A pair can still lose both sides if Bitcoin ends between the two exchanges' start prices.")
    print(f"  If only one side fills, it's sold within {settings.xpair_unwind_seconds:g} s at no less than "
          f"its bid minus {settings.xpair_unwind_slip * 100:.0f}¢, or held to the end if nobody buys.")
    print(f"  Stops for the day after losing ${settings.xpair_daily_loss_usd:.2f} on strategy 24.")
    print("  It also needs the main bot armed ('arm'). 'disarm' or the Disarm button turns both off.")
    print("  The main strategy is " + ("ON: once armed it places its own real orders too "
                                       "(PMUS_MAIN_TRADES=off stops that).\n" if settings.main_trades
                                       else "off (PMUS_MAIN_TRADES=off): it places no orders.\n"))
    if input(f"Type {ARM_PHRASE} to allow real strategy 24 orders: ").strip() != ARM_PHRASE:
        print("Not armed.")
        return 1
    ledger.set(xpair.ARMED_KEY, True)
    ledger.event("arm", "Strategy 24 real money ARMED by the owner.", level="warning",
                 data={"contracts": settings.xpair_contracts, "max_pair_usd": settings.xpair_max_pair_usd})
    print("Armed. Restart the bot for it to start placing real strategy 24 orders.")
    return 0


def cmd_disarm(args: argparse.Namespace) -> int:
    _, ledger = _load()
    ledger.set("armed", False)
    ledger.set("xpair_armed", False)
    ledger.event("disarm", "Real money disarmed.", level="warning")
    print("Real-money trading is off.")
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    settings, ledger = _load()
    risk = Risk(settings, ledger)
    halted = risk.halted()
    if not halted:
        print("Trading isn't halted.")
        return 0
    print(f"Halted: {halted}")
    stuck = [t for t in ledger.open_trades() if t["status"] == "uncertain"]
    if stuck:
        print("These trades need checking in the Polymarket US app first:")
        for t in stuck:
            print(f"  {t['window_slug']} {t['side']}: {t.get('note')}")
        if input("Checked them? Type RESUME to mark them closed and resume: ").strip() != "RESUME":
            return 1
        for t in stuck:
            ledger.update_trade(t["id"], status="failed", note=(t.get("note") or "") + " | cleared by the owner")
    risk.resume()
    print("Resumed.")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    _, ledger = _load()
    ledger.set("stop_requested", True)
    print("Asked the bot to stop. It stops within a few seconds if it's running.")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    settings, ledger = _load()
    sh = ledger.shadow_summary(float(ledger.get("hybrid_shadow_since") or 0.0))
    if sh["posted"]:
        per = sh["pnl_per_contract"]
        print(f"resting orders (simulated): {sh['posted']} posted, {sh['maker_fills']} filled at the bid, "
              f"{sh['taker_fills']} bought at the ask instead; {sh['settled']} settled, "
              f"{sh['pnl_usd']:+.2f} USD" + (f" ({per * 100:+.1f}¢ a contract)" if per is not None else ""))
    for mode in ("dry_run", "live"):
        tot = ledger.totals(mode)
        today = ledger.day_stats(clock.utc_day(time.time()), mode)
        if not tot["settled"] and not today["opened"]:
            continue
        rate = (tot["wins"] / tot["settled"] * 100) if tot["settled"] else 0.0
        print(f"{mode.replace('_', ' ')}: {tot['settled']} settled trades, {rate:.1f}% won, "
              f"{tot['pnl_usd']:+.2f} USD after {tot['fees_usd']:.2f} in fees; "
              f"today {today['opened']} trades, {today['pnl_usd']:+.2f} USD")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pmus", description="Polymarket US Bitcoin up/down bot (beta)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="start the bot")
    run.add_argument("--no-browser", action="store_true")
    run.set_defaults(fn=cmd_run)
    for name, fn in (("check", cmd_check), ("arm", cmd_arm), ("arm-xpair", cmd_arm_xpair), ("disarm", cmd_disarm),
                     ("resume", cmd_resume), ("stop", cmd_stop), ("report", cmd_report)):
        sub.add_parser(name).set_defaults(fn=fn)
    args = parser.parse_args(argv)
    return int(args.fn(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
