"""Strategy 24 traded (xpair.py) and the Kalshi client (kalshi.py)."""

from __future__ import annotations

import base64
import json
import threading
from pathlib import Path

import pytest

from conftest import settings
from pmus import config, kalshi, xpair
from pmus.executor import SafetyStop
from pmus.gateway import Market, Quote
from pmus.http import Client, HttpError, Response
from pmus.kalshi import Book

START = 1_765_000_800          # a 15-minute boundary
END = START + 900
SLUG = "cpc-btc-updown-15m-test"
TICKER = "KXBTC15M-TEST"


def book(ref, up_ask, down_ask, size=10.0, up_bid=None, down_bid=None, read_at=None):
    up_bid = up_bid if up_bid is not None else (None if down_ask is None else round(1 - down_ask, 4))
    down_bid = down_bid if down_bid is not None else (None if up_ask is None else round(1 - up_ask, 4))
    return Book(ref, up_ask, size, down_ask, size, up_bid, size, down_bid, size,
                read_at if read_at is not None else START + 100)


def market(**over):
    base = dict(event_slug="btc-updown-15m", slug=SLUG, status="MARKET_STATUS_OPEN", start_ts=START, end_ts=END,
                price_to_beat=90_000.0, settle_price=None, outcome=None, fee_coef=None, tick=0.01, min_qty=1.0,
                index_symbol="BRTI")
    base.update(over)
    return Market(**base)


# -- order books --------------------------------------------------------------------
def test_orderbook_fp_unsorted_and_asks_from_other_side():
    payload = {"orderbook_fp": {"yes_dollars": [["0.4000", "5.00"], ["0.4200", "3.00"], ["0.4100", "9"]],
                                "no_dollars": [["0.5500", "2.00"], ["0.5300", "8.00"]]}}
    b = kalshi.parse_orderbook(payload, TICKER, 1.0)
    assert b.up_bid == 0.42 and b.up_bid_qty == 3
    assert b.down_bid == 0.55 and b.down_bid_qty == 2
    assert b.up_ask == 0.45 and b.up_ask_qty == 2       # 1 - best No bid
    assert b.down_ask == 0.58 and b.down_ask_qty == 3   # 1 - best Yes bid


def test_orderbook_old_cents_form_and_empty():
    b = kalshi.parse_orderbook({"orderbook": {"yes": [[40, 5]], "no": None}}, TICKER, 1.0)
    assert b.up_bid == 0.40 and b.down_ask == 0.60 and b.up_ask is None
    assert kalshi.parse_orderbook({"nope": 1}, TICKER, 1.0) is None


def test_pm_book_down_side_from_yes_book():
    q = Quote(yes_bid=0.44, yes_ask=0.46, bid_shares=7, ask_shares=3, state="MARKET_STATE_OPEN", read_at=5.0)
    b = xpair.pm_book(q, SLUG)
    assert b.ask("Up") == (0.46, 3) and b.ask("Down") == (0.56, 7)
    assert b.bid("Up") == (0.44, 7) and b.bid("Down") == (0.54, 3)


# -- signing and orders --------------------------------------------------------------
def _rsa_pem():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    return key, pem


def test_rsa_signature_covers_timestamp_method_and_prefixed_path():
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    key, pem = _rsa_pem()
    s = kalshi.KalshiSigner("kid", pem, clock_fn=lambda: 1700000000.123)
    h = s.headers("get", "/trade-api/v2/portfolio/positions?ticker=X")
    assert h["KALSHI-ACCESS-KEY"] == "kid" and h["KALSHI-ACCESS-TIMESTAMP"] == "1700000000123"
    msg = b"1700000000123GET/trade-api/v2/portfolio/positions"
    key.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), msg,
                            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                            hashes.SHA256())
    assert "kid" not in repr(s)


def test_ed25519_key_and_bad_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    s = kalshi.KalshiSigner("kid", pem, clock_fn=lambda: 2.0)
    h = s.headers("POST", "/trade-api/v2/portfolio/events/orders")
    key.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]),
                            b"2000POST/trade-api/v2/portfolio/events/orders")
    with pytest.raises(kalshi.KalshiAuthError):
        kalshi.KalshiSigner("kid", b"not a key")
    with pytest.raises(kalshi.KalshiAuthError):
        kalshi.KalshiSigner.from_file("kid", "/nonexistent/k.key")


def test_kalshi_ioc_payload_and_reply(transport, http):
    _, pem = _rsa_pem()
    ex = kalshi.KalshiExchange(http, kalshi.KalshiSigner("kid", pem))
    transport.on("POST", kalshi.API + "/portfolio/events/orders",
                 {"order_id": "o1", "fill_count": "2.00", "remaining_count": "0.00",
                  "average_fill_price": "0.4300", "average_fee_paid": "0.0200"})
    reply = ex.order_ioc(TICKER, "ask", 0.43, 2, reduce_only=True)
    sent = json.loads(transport.calls[-1]["body"])
    assert sent["side"] == "ask" and sent["price"] == "0.4300" and sent["count"] == "2.00"
    assert sent["time_in_force"] == "immediate_or_cancel" and sent["reduce_only"] is True
    assert "KALSHI-ACCESS-SIGNATURE" in transport.calls[-1]["headers"]
    assert kalshi.ioc_result(reply) == (2.0, 0.43, 0.02, "o1")
    with pytest.raises(ValueError):
        ex.order_ioc(TICKER, "buy", 0.4, 1)


def test_kalshi_fee_rounds_up():
    assert kalshi.fee_usd(2, 0.5) == 0.04       # 0.07*2*.25 = 0.035 -> 0.04
    assert kalshi.fee_usd(1, 0.01) == 0.01


# -- planning ---------------------------------------------------------------------------
def test_plan_picks_cheaper_pair_and_kalshi_cap_keeps_profit():
    pm = book(SLUG, up_ask=0.40, down_ask=0.62)
    kb = book(TICKER, up_ask=0.60, down_ask=0.52)
    plan, why = xpair.plan_pair(pm, kb, 2, pm_rate=0.0695, k_rate=0.07, min_profit=0.01, min_depth=2)
    assert plan is not None and (plan.pm_side, plan.k_side) == ("Up", "Down")
    assert plan.k_limit >= 0.52 and plan.pm_limit > 0.40
    assert xpair.pm_unit_cost(plan.pm_limit, 2, 0.0695) + xpair.k_unit_cost(plan.k_limit, 2, 0.07) <= 0.99 + 1e-9
    # Change 3: paying the cap still clears $1 - 1¢ after both fees; one tick more doesn't.
    pm_unit = xpair.pm_unit_cost(plan.pm_limit, 2, 0.0695)
    assert pm_unit + xpair.k_unit_cost(round(plan.k_limit + 0.01, 2), 2, 0.07) > 0.99


def test_thin_leftover_gives_polymarket_no_extra_room():
    # Pair at quotes costs ~98.8¢: leftover 0.2¢ is less than a tick.
    pm = book(SLUG, up_ask=0.45, down_ask=0.60)
    kb = book(TICKER, up_ask=0.60, down_ask=0.50)
    plan, _ = xpair.plan_pair(pm, kb, 2, pm_rate=0.0695, k_rate=0.07, min_profit=0.01, min_depth=2)
    assert plan is not None and plan.pm_limit == 0.45


def test_plan_needs_depth_on_both_books():
    pm = book(SLUG, up_ask=0.40, down_ask=0.62, size=1)
    kb = book(TICKER, up_ask=0.60, down_ask=0.52)
    plan, why = xpair.plan_pair(pm, kb, 2, pm_rate=0.0695, k_rate=0.07, min_profit=0.01, min_depth=2)
    assert plan is None and "only 1" in why


def test_plan_skips_expensive_pairs():
    pm = book(SLUG, up_ask=0.50, down_ask=0.52)
    kb = book(TICKER, up_ask=0.50, down_ask=0.50)
    plan, why = xpair.plan_pair(pm, kb, 2, pm_rate=0.0695, k_rate=0.07, min_profit=0.01, min_depth=2)
    assert plan is None and "costs" in why


# -- the trader with fake exchanges --------------------------------------------------------
class FakeGW:
    def __init__(self, pm_book):
        self.pm_book = pm_book
        self.outcome = None

    def market(self, start, refresh=False):
        return market(outcome=self.outcome)

    def book_quote(self, slug):
        b = self.pm_book
        return Quote(yes_bid=b.up_bid, yes_ask=b.up_ask, bid_shares=b.up_bid_qty, ask_shares=b.up_ask_qty,
                     state="MARKET_STATE_OPEN", read_at=b.read_at)


class FakePub:
    def __init__(self, k_book):
        self.k_book = k_book
        self.result = None

    def ticker_for_close(self, close):
        return TICKER if close == END else None

    def book(self, ticker):
        return self.k_book

    def outcome(self, ticker):
        return self.result


class FakeVenue(xpair.Venue):
    def __init__(self, name, fills, bid=0.50, sales=None):
        self.name = name
        self.fills = list(fills)        # LegFill or Exception per buy
        self.sales = list(sales or [])
        self._bid = bid
        self.buys, self.sells = [], []
        self.inside = threading.Event()
        self.barrier = None

    def buy(self, ref, side, limit, qty, market=None):
        self.buys.append((ref, side, limit, qty))
        if self.barrier is not None:
            self.barrier.wait(timeout=2)   # both orders must be in flight together
        f = self.fills.pop(0)
        if isinstance(f, BaseException):
            raise f
        return f

    def sell(self, ref, side, floor, qty, market=None):
        self.sells.append((ref, side, floor, qty))
        return self.sales.pop(0) if self.sales else xpair.LegFill(qty, floor, 0.01)

    def bid(self, ref, side, market=None):
        return self._bid


class FakeRisk:
    def __init__(self):
        self.halts = []

    def halt(self, why, until=None):
        self.halts.append(why)

    def halted(self):
        return self.halts[-1] if self.halts else None


class FakeBot:
    def __init__(self, live=True):
        self.risk = FakeRisk()
        self._live = live
        self.balance = {"buying_power_usd": 100.0}

    def effective_mode(self):
        return "live" if self._live else "dry_run"

    def fee_rate_for(self, m):
        return 0.0695


class FakeKEx:
    last_server_time = None

    def balance_usd(self):
        return 50.0


def trader(ledger, pm_fills, k_fills, *, order="together", now=START + 100, armed=True, bot=None, **over):
    over.setdefault("xpair_hold_seconds", 0.0)   # the hold has its own tests below
    s = settings(mode="live", xpair="live", xpair_order=order, timeframe="5m", **over)
    pm_b, k_b = book(SLUG, 0.40, 0.62), book(TICKER, 0.60, 0.52)
    pmv, kv = FakeVenue("pm", pm_fills, bid=0.41), FakeVenue("kalshi", k_fills, bid=0.50)
    clock = {"t": now}
    bot = bot or FakeBot()
    tr = xpair.XPairTrader(s, ledger, bot=bot, clock_fn=lambda: clock["t"], gateway=FakeGW(pm_b),
                           public=FakePub(k_b), live=xpair.Live(pmv, kv, FakeKEx()), sleep=lambda x: None)
    if armed:
        ledger.set(xpair.ARMED_KEY, True)
    tr.startup()
    return tr, pmv, kv, clock


def F(q, p, fee=0.02):
    return xpair.LegFill(q, p, fee)


def test_both_fill_together_and_settle(ledger):
    tr, pmv, kv, clock = trader(ledger, [F(2, 0.40)], [F(2, 0.52)])
    pmv.barrier = kv.barrier = threading.Barrier(2)   # change 1: deadlocks unless sent at once
    assert tr.mode() == "live"
    tr.cycle()
    p = tr.store.pair_for("live", START)
    assert p["status"] == "both"
    assert 0.40 < pmv.buys[0][2] <= 0.42             # Polymarket US: its ask + up to half the leftover
    # Both sides at their limits still clear $1 - 1¢ after both fees.
    assert (xpair.pm_unit_cost(pmv.buys[0][2], 2, 0.0695) + xpair.k_unit_cost(kv.buys[0][2], 2, 0.07)) <= 0.99 + 1e-9
    assert kv.buys[0][2] == p["k_limit"] >= 0.52     # Kalshi up to the leftover profit
    tr.cycle()                                       # one pair a window
    assert len(pmv.buys) == 1
    clock["t"] = END + 60
    tr.gw.outcome, tr.pub.result = "Up", "Up"
    tr.settle_due()
    p = tr.store.pair_for("live", START)
    # Up won: $2 from Polymarket US; paid 0.80 + 1.04 + 0.04 fees.
    assert p["pnl_usd"] == pytest.approx(2.0 - 0.80 - 1.04 - 0.04)


def test_kalshi_miss_retries_at_cap_then_sells_the_polymarket_side(ledger):
    tr, pmv, kv, clock = trader(ledger, [F(2, 0.40)], [F(0, None, 0.0), F(0, None, 0.0)])
    tr.cycle()
    p = tr.store.pair_for("live", START)
    assert p["status"] == "unwound"
    assert len(kv.buys) == 2 and kv.buys[1][3] == 2           # change 5: one retry for the missing 2
    assert pmv.sells == [(SLUG, "Up", 0.38, 2)]               # bid 0.41 - 3¢ slip
    legs = tr.store.legs(p["id"])
    assert [(lg["venue"], lg["action"], lg["try_no"]) for lg in legs] == [
        ("pm", "buy", 1), ("kalshi", "buy", 1), ("kalshi", "buy", 2), ("pm", "sell", 1)]


def test_retry_that_fills_makes_a_pair(ledger):
    tr, pmv, kv, _ = trader(ledger, [F(2, 0.40)], [F(0, None, 0.0), F(2, 0.53)])
    tr.cycle()
    assert tr.store.pair_for("live", START)["status"] == "both"
    assert pmv.sells == []


def test_no_buyer_holds_one_side(ledger):
    tr, pmv, kv, _ = trader(ledger, [F(2, 0.40)], [F(0, None, 0.0), F(0, None, 0.0)])
    pmv._bid = None
    tr.cycle()
    p = tr.store.pair_for("live", START)
    assert p["status"] == "held_one" and "held to the end" in p["note"]


def test_partial_fill_unwinds_only_the_extra(ledger):
    tr, pmv, kv, _ = trader(ledger, [F(2, 0.40)], [F(1, 0.52), F(0, None, 0.0)])
    tr.cycle()
    assert kv.buys[1][3] == 1
    assert pmv.sells[0][3] == 1
    assert tr.store.pair_for("live", START)["status"] == "unwound"


def test_pm_first_sends_kalshi_only_after_a_fill(ledger):
    tr, pmv, kv, _ = trader(ledger, [F(0, None, 0.0)], [], order="pm_first")
    tr.cycle()
    assert kv.buys == [] and tr.store.pair_for("live", START)["status"] == "missed"


def test_pm_first_kalshi_cap_from_what_pm_charged(ledger):
    tr, pmv, kv, _ = trader(ledger, [F(2, 0.38)], [F(2, 0.52)], order="pm_first")
    tr.cycle()
    cap = xpair.k_cap(xpair.pm_unit_cost(0.38, 2, 0.0695), 2, 0.07, 0.01)
    assert kv.buys[0][2] == cap
    assert tr.store.pair_for("live", START)["status"] == "both"


def test_safety_stop_halts_and_marks_uncertain(ledger):
    bot = FakeBot()
    tr, pmv, kv, _ = trader(ledger, [F(2, 0.40)], [SafetyStop("wrong side")], bot=bot)
    tr.cycle()
    p = tr.store.pair_for("live", START)
    assert p["status"] == "uncertain"
    assert bot.risk.halts and "wrong side" in bot.risk.halts[0]
    legs = tr.store.legs(p["id"])   # the side that did fill is on record for the owner
    assert [(lg["venue"], lg["filled"]) for lg in legs] == [("pm", 2)]


def test_live_needs_every_gate(ledger):
    tr, *_ = trader(ledger, [], [], armed=False)
    assert tr.mode() == "dry_run" and "arm-xpair" in tr.mode_text()
    ledger.set(xpair.ARMED_KEY, True)
    assert tr.mode() == "live"
    tr.bot._live = False
    assert tr.mode() == "dry_run"
    tr.bot._live = True
    tr.s = settings(mode="live", xpair="live", timeframe="15m")
    assert tr.mode() == "dry_run"
    tr.s = settings(mode="live", xpair="dry_run")
    assert tr.mode() == "dry_run"
    tr.s = settings(xpair="off")
    assert tr.mode() == "off"


def test_main_strategy_off_allows_live_on_15m_but_keeps_every_other_gate(ledger):
    alone = settings(mode="live", xpair="live", timeframe="15m", main_trades=False)
    tr, *_ = trader(ledger, [], [], armed=False)
    tr.s = alone
    assert tr.mode() == "dry_run" and "arm-xpair" in tr.mode_text()
    ledger.set(xpair.ARMED_KEY, True)
    assert tr.mode() == "live"
    tr.bot._live = False                  # the main arm step is still needed
    assert tr.mode() == "dry_run"
    tr.bot._live = True
    tr.s = settings(mode="live", xpair="live", timeframe="15m")
    assert tr.mode() == "dry_run" and "PMUS_MAIN_TRADES=off" in tr.mode_text()


def test_no_live_pair_in_a_market_where_the_main_bot_holds_a_real_trade(ledger):
    tr, pmv, kv, _ = trader(ledger, [F(2, 0.40)], [F(2, 0.52)], main_trades=False)
    tid = ledger.begin_trade(window_slug="w", market_slug=SLUG, window_start=START, window_end=END, mode="live",
                             side="Up", book_side="BID", limit_price=0.6, yes_price=0.6, qty_requested=4,
                             idempotency_key="k")
    ledger.update_trade(tid, status="open", qty_filled=4)
    tr.cycle()
    assert pmv.buys == [] and kv.buys == [] and "main bot still has" in tr.status["last"]
    ledger.update_trade(tid, status="settled")
    tr.cycle()
    assert len(pmv.buys) == 1 and len(kv.buys) == 1


def test_main_trades_setting_and_a_typo_means_off(home):
    s, errors = config.load(home, {})
    assert s.main_trades is True and not errors
    for raw in ("off", "OFF", "false", "0"):
        s, errors = config.load(home, {"PMUS_MAIN_TRADES": raw})
        assert s.main_trades is False and not errors
    s, errors = config.load(home, {"PMUS_MAIN_TRADES": "offf"})
    assert s.main_trades is False and len(errors) == 1


def test_arm_xpair_on_15m_needs_the_main_strategy_off(home, monkeypatch, capsys):
    from pmus import cli

    # No Kalshi key here, so arming stops at the key check at the latest.
    monkeypatch.setenv("PMUS_MODE", "live")
    monkeypatch.setenv("PMUS_XPAIR", "live")
    monkeypatch.setenv("PMUS_TIMEFRAME", "15m")
    assert cli.cmd_arm_xpair(None) == 1
    assert "PMUS_MAIN_TRADES=off" in capsys.readouterr().out
    monkeypatch.setenv("PMUS_MAIN_TRADES", "off")
    assert cli.cmd_arm_xpair(None) == 1
    assert "KALSHI_KEY_ID" in capsys.readouterr().out


def test_low_buying_power_blocks_live_pair(ledger):
    bot = FakeBot()
    bot.balance = {"buying_power_usd": 2.0}
    tr, pmv, kv, _ = trader(ledger, [F(2, 0.4)], [F(2, 0.52)], bot=bot)
    tr.cycle()
    assert pmv.buys == [] and "buying power" in tr.status["last"]
    bot.balance = None
    tr.cycle()
    assert pmv.buys == []


def test_kalshi_retry_network_error_compares_with_the_first_fill():
    ex = KEx({"order_id": "o", "fill_count": 1, "average_fill_price": "0.5000"}, [(1.0, 0.5), (1.0, 0.5)])
    v = xpair.KalshiLiveVenue(ex, None, 0.07, sleep=lambda s: None)
    assert v.buy(TICKER, "Up", 0.55, 2).filled == 1
    ex.err = HttpError("timeout")
    assert v.buy(TICKER, "Up", 0.55, 1).filled == 0   # position unchanged at +1: nothing new filled


def test_halted_bot_places_no_live_pair(ledger):
    bot = FakeBot()
    bot.risk.halt("owner must look")
    tr, pmv, kv, _ = trader(ledger, [F(2, 0.4)], [F(2, 0.52)], bot=bot)
    tr.cycle()
    assert pmv.buys == [] and tr.store.pair_for("live", START) is None


def test_daily_loss_limit_blocks_new_live_pairs(ledger):
    tr, pmv, kv, clock = trader(ledger, [F(2, 0.4)], [F(2, 0.52)], xpair_daily_loss_usd=1.0)
    pid = tr.store.new_pair(mode="live", window_start=START - 900, window_end=START, pm_side="Up", k_side="Down",
                            qty=2, status="both", opened_ts=START - 800)
    tr.store.update_pair(pid, pnl_usd=-1.5)
    tr.cycle()
    assert pmv.buys == [] and "loss limit" in tr.status["last"]


def test_stuck_live_pair_at_start_halts(ledger):
    bot = FakeBot()
    store = xpair.Store(ledger)
    store.new_pair(mode="live", window_start=START, window_end=END, pm_side="Up", k_side="Down", qty=2,
                   status="sending", opened_ts=START)
    trader(ledger, [], [], bot=bot)
    assert bot.risk.halts and store.pair_for("live", START)["status"] == "uncertain"


def _at(tr, clock, t, pm=None, k=None):
    """One cycle at START + t with both books read just then."""
    from dataclasses import replace

    clock["t"] = START + t
    tr.gw.pm_book = replace(pm or book(SLUG, 0.40, 0.62), read_at=clock["t"])
    tr.pub.k_book = replace(k or book(TICKER, 0.60, 0.52), read_at=clock["t"])
    tr.cycle()


def test_a_pair_is_bought_only_after_it_held(ledger):
    tr, pmv, kv, clock = trader(ledger, [F(2, 0.40)], [F(2, 0.52)], xpair_hold_seconds=1.0)
    for t in (100.0, 100.3, 100.6, 100.9):
        _at(tr, clock, t)
        assert pmv.buys == [] and kv.buys == [] and "holds" in tr.status["last"]
    _at(tr, clock, 101.0)
    assert len(pmv.buys) == 1 and len(kv.buys) == 1
    assert tr.summary()["hold"] == {"seen": 1, "gone": 0, "held": 1}


@pytest.mark.parametrize("blip", ["dearer", "thin", "other pair", "failed read"])
def test_any_bad_check_restarts_the_wait(ledger, blip):
    tr, pmv, kv, clock = trader(ledger, [F(2, 0.40)], [F(2, 0.52)], xpair_hold_seconds=1.0)
    _at(tr, clock, 100.0)
    _at(tr, clock, 100.5)
    if blip == "dearer":          # what really happened: Polymarket US caught up
        _at(tr, clock, 100.8, pm=book(SLUG, 0.50, 0.52))
    elif blip == "thin":
        _at(tr, clock, 100.8, pm=book(SLUG, 0.40, 0.62, size=1))
    elif blip == "other pair":
        _at(tr, clock, 100.8, pm=book(SLUG, 0.62, 0.40), k=book(TICKER, 0.52, 0.60))
    else:
        real = tr.pub.book
        tr.pub.book = lambda t: (_ for _ in ()).throw(HttpError("timeout"))
        _at(tr, clock, 100.8)
        tr.pub.book = real
    assert tr.hold_counts()["gone"] == 1
    for t in (101.1, 101.6, 102.0):
        _at(tr, clock, t)
        assert pmv.buys == [] and kv.buys == []
    _at(tr, clock, 102.1)
    assert len(pmv.buys) == 1 and len(kv.buys) == 1


def test_the_wait_does_not_carry_into_the_next_window(ledger):
    tr, pmv, kv, clock = trader(ledger, [F(2, 0.40)], [F(2, 0.52)], xpair_hold_seconds=1.0)
    _at(tr, clock, 839.5)
    tr.pub.ticker_for_close = lambda close: TICKER
    _at(tr, clock, 1000.0)
    assert pmv.buys == [] and tr.hold_counts() == {"seen": 2, "gone": 1, "held": 0}


def test_polymarket_book_gives_the_real_size_at_the_best_price(transport, http):
    from pmus.gateway import GATEWAY, Gateway

    def lvl(p, q):
        return {"px": {"value": p, "currency": "USD"}, "qty": q}

    url = f"{GATEWAY}/v1/markets/{SLUG}/book"
    body = {"marketData": {"state": "MARKET_STATE_OPEN", "bids": [lvl("0.4300", "900"), lvl("0.4400", "98.5")],
                           "offers": [lvl("0.4700", "50"), lvl("0.4600", "3")]}}
    transport.on("GET", url, body)
    gw = Gateway(http, "15m", 900, clock_fn=lambda: 100.0)
    q = gw.book_quote(SLUG)
    assert (q.yes_bid, q.bid_shares, q.yes_ask, q.ask_shares) == (0.44, 98.5, 0.46, 3.0)
    assert q.open and q.read_at == 100.0 and "fresh=" in transport.calls[-1]["url"]
    transport.on("GET", url, body, headers={"age": "21"})
    assert gw.book_quote(SLUG).read_at == 79.0          # a cached answer is back-dated
    transport.on("GET", url, {"marketData": {"bids": [], "offers": []}})
    assert gw.book_quote(SLUG).yes_ask is None
    transport.on("GET", url, None, status=404)
    assert gw.book_quote(SLUG) is None


def test_dry_run_counts_misses_from_a_fresh_book(ledger):
    s = settings(xpair="dry_run", xpair_hold_seconds=0.0)
    pm_b, k_b = book(SLUG, 0.40, 0.62), book(TICKER, 0.60, 0.52)
    gw, pub = FakeGW(pm_b), FakePub(k_b)
    reads = {"n": 0}

    def k_book(t):
        reads["n"] += 1
        # The second read (the "order") sees the price gone.
        return k_b if reads["n"] == 1 else book(TICKER, 0.60, 0.58)

    pub.book = k_book
    tr = xpair.XPairTrader(s, ledger, clock_fn=lambda: START + 100, gateway=gw, public=pub, sleep=lambda x: None)
    tr.cycle()
    p = tr.store.pair_for("dry_run", START)
    assert p is not None and p["status"] in ("unwound", "held_one")
    legs = tr.store.legs(p["id"])
    assert legs[0]["filled"] == 2 and legs[1]["filled"] == 0 and "simulated miss" in legs[1]["note"]
    summ = tr.summary()
    assert summ["dry_run"]["first_try_fill_rate"] == {"pm": 1.0, "kalshi": 0.0}


def test_pair_pnl_split_outcomes():
    legs = [dict(venue="pm", side="Up", action="buy", filled=2, price=0.40, fee_usd=0.04),
            dict(venue="kalshi", side="Down", action="buy", filled=2, price=0.52, fee_usd=0.04)]
    # The final average landed between the two start prices: both sides lost.
    assert xpair.pair_pnl({}, legs, "Down", "Up") == pytest.approx(-0.80 - 1.04 - 0.08)
    assert xpair.pair_pnl({}, legs, None, "Up") is None


# -- live venues against fake accounts ------------------------------------------------------
class KEx:
    def __init__(self, reply=None, positions=None, err=None):
        self.reply, self.positions, self.err = reply, list(positions or []), err
        self.orders = []

    def order_ioc(self, ticker, side, price, count, reduce_only=False):
        self.orders.append((ticker, side, price, count, reduce_only))
        if self.err:
            raise self.err
        return self.reply

    def position(self, ticker):
        return self.positions.pop(0)


def test_kalshi_live_buy_down_is_a_yes_ask():
    ex = KEx({"order_id": "o", "fill_count": 2, "average_fill_price": "0.4800", "average_fee_paid": "0.02"},
             [(-2.0, 1.04)])
    v = xpair.KalshiLiveVenue(ex, None, 0.07, sleep=lambda s: None)
    f = v.buy(TICKER, "Down", 0.53, 2)
    assert ex.orders[0][1:3] == ("ask", 0.47)
    assert f.filled == 2 and f.price == pytest.approx(0.52) and f.fee == pytest.approx(0.04)


def test_kalshi_live_wrong_side_stops():
    ex = KEx({"order_id": "o", "fill_count": 2, "average_fill_price": "0.4800"}, [(2.0, 0.96)])
    with pytest.raises(SafetyStop):
        xpair.KalshiLiveVenue(ex, None, 0.07, sleep=lambda s: None).buy(TICKER, "Down", 0.53, 2)


def test_kalshi_live_over_limit_stops():
    ex = KEx({"order_id": "o", "fill_count": 2, "average_fill_price": "0.6000"}, [(2.0, 1.20)])
    with pytest.raises(SafetyStop):
        xpair.KalshiLiveVenue(ex, None, 0.07, sleep=lambda s: None).buy(TICKER, "Up", 0.55, 2)


def test_kalshi_network_error_checks_position():
    v = xpair.KalshiLiveVenue(KEx(err=HttpError("timeout"), positions=[(0.0, None)]), None, 0.07,
                              sleep=lambda s: None)
    assert v.buy(TICKER, "Up", 0.5, 2).filled == 0
    v = xpair.KalshiLiveVenue(KEx(err=HttpError("timeout"), positions=[(2.0, 1.0)]), None, 0.07,
                              sleep=lambda s: None)
    with pytest.raises(SafetyStop):
        v.buy(TICKER, "Up", 0.5, 2)
    refused = xpair.KalshiLiveVenue(KEx(err=HttpError("bad", 400)), None, 0.07, sleep=lambda s: None)
    assert refused.buy(TICKER, "Up", 0.5, 2).filled == 0


def test_kalshi_live_sell_is_reduce_only():
    ex = KEx({"order_id": "s", "fill_count": 2, "average_fill_price": "0.5500"}, [(-2.0, 1.0), (0.0, None)])
    f = xpair.KalshiLiveVenue(ex, None, 0.07, sleep=lambda s: None).sell(TICKER, "Down", 0.44, 2)
    assert ex.orders[0][1:] == ("bid", 0.56, 2, True)
    assert f.filled == 2 and f.price == pytest.approx(0.45)


def test_pm_sell_no_is_priced_on_the_yes_book(transport, http):
    from conftest import TEST_KEY_ID, TEST_SECRET
    from pmus.auth import Signer
    from pmus.exchange import API, Exchange

    ex = Exchange(http, Signer(TEST_KEY_ID, TEST_SECRET))
    transport.on("POST", API + "/v1/orders", {"id": "x"})
    ex.create_sell_no_ioc(SLUG, 0.40, 2)
    sent = json.loads(transport.calls[-1]["body"])
    assert sent["intent"] == "ORDER_INTENT_SELL_SHORT" and sent["price"]["value"] == "0.60"
    ex.create_sell_yes_ioc(SLUG, 0.40, 2)
    sent = json.loads(transport.calls[-1]["body"])
    assert sent["intent"] == "ORDER_INTENT_SELL_LONG" and sent["price"]["value"] == "0.40"


# -- settings ----------------------------------------------------------------------------
def test_config_defaults_and_kalshi_secrets_only_when_live(home):
    s, errors = config.load(home, {})
    assert s.xpair == "dry_run" and s.xpair_order == "together" and s.xpair_min_depth == 2
    assert s.xpair_hold_seconds == 1.0
    assert not errors and not s.has_kalshi_keys
    (home / "secrets.env").write_text("KALSHI_KEY_ID=k\nKALSHI_PRIVATE_KEY_FILE=C:\\k.key\n")
    s, _ = config.load(home, {"PMUS_MODE": "live", "PMUS_XPAIR": "dry_run"})
    assert not s.has_kalshi_keys
    s, _ = config.load(home, {"PMUS_MODE": "live", "PMUS_XPAIR": "live"})
    assert s.has_kalshi_keys and "kalshi_key_id" not in s.public_dict()
    s, errors = config.load(home, {"PMUS_XPAIR": "yolo", "PMUS_XPAIR_CONTRACTS": "500"})
    assert s.xpair == "dry_run" and s.xpair_contracts == 10 and len(errors) == 2


def test_pairs_tab_view_and_history(ledger):
    tr, pmv, kv, clock = trader(ledger, [F(2, 0.40)], [F(2, 0.52)])
    tr.cycle()
    tr.cycle()   # already traded: the books are still read for the live view
    v = tr.view
    assert v["pm"]["up_ask"] == 0.40 and v["kalshi"]["down_ask"] == 0.52
    best = v["pairs"][0]
    assert (best["pm_side"], best["k_side"]) == ("Up", "Down") and best["clears"] and best["deep_enough"]
    assert v["pairs"][1]["clears"] is False
    rows = tr.summary()["recent"]
    assert len(rows) == 1 and rows[0]["status"] == "both"
    assert [(lg["venue"], lg["side"], lg["filled"]) for lg in rows[0]["legs"]] == [("pm", "Up", 2), ("kalshi", "Down", 2)]
    assert rows[0]["paid_usd"] == pytest.approx(0.80 + 1.04 + 0.04)


def test_three_one_sided_real_pairs_halt(ledger):
    bot = FakeBot()
    tr, pmv, kv, _ = trader(ledger, [F(2, 0.4)], [F(2, 0.52)], bot=bot)
    for i in range(3):
        tr.store.new_pair(mode="live", window_start=START - 900 * (3 - i), window_end=START - 900 * (2 - i),
                          pm_side="Up", k_side="Down", qty=2, status="unwound", opened_ts=START - 900 * (3 - i))
    tr.cycle()
    assert pmv.buys == [] and bot.risk.halts and "one side filled" in bot.risk.halts[0]
    bot.risk.halts.clear()   # the owner resumes: the same three pairs don't stop it again
    tr.cycle()
    assert pmv.buys and not bot.risk.halts
