"""The Kalshi lead test: the fixed rule, its costs, and that it can't trade."""

import importlib.util
import re
import sys
from pathlib import Path

import pytest

FILE = Path(__file__).resolve().parent.parent / "leadtest" / "leadtest.py"
spec = importlib.util.spec_from_file_location("leadtest", FILE)
lt = importlib.util.module_from_spec(spec)
sys.modules["leadtest"] = lt
spec.loader.exec_module(lt)

START = 1_797_406_200


def book(up, down, at, size=100.0):
    return lt.Book(((up, size),), ((down, size),), at)


class FakeFeed:
    def __init__(self):
        self.t = START + 100.0
        self.pm, self.k, self.fresh = (0.40, 0.62), (0.60, 0.52), None
        self.size, self.age, self.outcome, self.fail = 100.0, 0.0, None, False

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def market(self, start):
        return ("slug", "TICK")

    def both(self, slug, ticker):
        return book(*self.pm, self.t - self.age), book(*self.k, self.t)

    def kalshi(self, ticker):
        if self.fail:
            raise OSError("down")
        return book(*(self.fresh or self.k), self.t, self.size)

    def result(self, ticker):
        return self.outcome


@pytest.fixture
def rig(tmp_path):
    f = FakeFeed()
    return f, lt.LeadTest(lt.Store(tmp_path), f, now=f.now, sleep=f.sleep)


def test_buys_only_kalshis_side_at_the_fresh_price_and_settles(rig):
    f, t = rig
    f.fresh = (0.60, 0.53)                       # 1¢ worse after the delay: still inside the limit
    t.cycle()
    r, = t.store.rows()
    assert (r["side"], r["state"], r["k_ask"], r["price"]) == ("Down", "filled", 0.52, 0.53)
    assert r["fee_usd"] == 0.07                  # 0.07 x 4 x .53 x .47 = 6.98¢, rounded up
    t.cycle()
    assert len(t.store.rows()) == 1              # one try a window
    f.t, f.outcome = START + 930, "Down"
    t.settle()
    assert t.store.rows()[0]["pnl_usd"] == pytest.approx(4 - 4 * 0.53 - 0.07)


def test_losing_buy_costs_its_price_and_fee(rig):
    f, t = rig
    t.cycle()
    f.t, f.outcome = START + 930, "Up"
    t.settle()
    assert t.store.rows()[0]["pnl_usd"] == pytest.approx(-(4 * 0.52 + 0.07))


@pytest.mark.parametrize("fresh,size", [((0.60, 0.54), 100.0), ((0.60, 0.52), 3.0)])
def test_price_gone_or_too_few_for_sale_is_a_miss(rig, fresh, size):
    f, t = rig
    f.fresh, f.size = fresh, size
    t.cycle()
    assert t.store.rows()[0]["state"] == "missed"
    f.t, f.outcome = START + 930, "Down"
    t.settle()
    r, = t.store.rows()
    assert r["outcome"] == "Down" and r["pnl_usd"] is None and lt.verdict([r])["settled"] == 0


@pytest.mark.parametrize("change", [{"pm": (0.48, 0.54)}, {"age": 3.0}, {"t": START + 845.0}])
def test_no_try_when_prices_agree_are_old_or_time_is_short(rig, change):
    f, t = rig
    for k, v in change.items():
        setattr(f, k, v)
    t.cycle()
    assert t.store.rows() == []


def test_failed_second_read_is_not_counted_either_way(rig):
    f, t = rig
    f.fail = True
    with pytest.raises(OSError):
        t.cycle()
    assert t.store.rows()[0]["state"] == "interrupted"


def test_restart_marks_a_half_done_try(tmp_path):
    f, store = FakeFeed(), lt.Store(tmp_path)
    store.add(window_start=START, ticker="T", side="Up", seen_ts=1, seconds_left=1, pair_cost=.9, pm_ask=.4,
              k_ask=.5, state="pending")
    lt.LeadTest(store, f, now=f.now, sleep=f.sleep)
    assert store.rows()[0]["state"] == "interrupted"


def test_order_books_are_read_the_right_way_round():
    k = lt.parse_kalshi({"orderbook_fp": {"yes_dollars": [["0.4300", "5"], ["0.4400", "7"]],
                                          "no_dollars": [["0.5300", "9"], ["0.5400", "2"]]}}, 1.0)
    assert k.up == ((0.46, 2.0), (0.47, 9.0)) and k.down == ((0.56, 7.0), (0.57, 5.0))
    lvl = lambda p, q: {"px": {"value": p}, "qty": q}  # noqa: E731
    data = {"state": "MARKET_STATE_OPEN", "bids": [lvl("0.43", "5"), lvl("0.44", "7")], "offers": [lvl("0.46", "3")]}
    p = lt.parse_pm({"marketData": data}, 1.0)
    assert p.up == ((0.46, 3.0),) and p.down[0] == (0.56, 7.0)
    assert lt.parse_pm({"marketData": {**data, "state": "MARKET_STATE_HALTED"}}, 1.0).up == ()


def test_take_walks_the_book_up_to_the_limit():
    levels = ((0.50, 1.0), (0.51, 3.0), (0.60, 50.0))
    assert lt.take(levels, 4, 0.51) == pytest.approx((0.50 + 3 * 0.51) / 4)
    assert lt.take(levels, 5, 0.51) is None


def rows(pnls):
    return [{"state": "filled", "pnl_usd": p, "outcome": "Up", "side": "Up" if p > 0 else "Down"} for p in pnls]


def test_verdict_waits_for_300_then_never_changes():
    good = [2.0, -1.0] * 150
    assert lt.verdict(rows(good[:299]))["result"] == "TOO EARLY"
    assert lt.verdict(rows(good))["result"] == "PASS"
    assert lt.verdict(rows(good + [-50.0] * 40))["result"] == "PASS"       # later buys don't count
    assert lt.verdict(rows([1.0, -1.0] * 150 + [50.0] * 40))["result"] == "FAIL"
    assert lt.verdict(rows([2.0] * 100 + [1.0] * 50 + [-0.1] * 150))["result"] == "FAIL"   # one good half


def test_results_from_another_rule_are_refused(tmp_path, monkeypatch):
    lt.Store(tmp_path)
    monkeypatch.setitem(lt.RULE, "max_pair_cost", 0.98)
    with pytest.raises(SystemExit):
        lt.Store(tmp_path)


def test_page_shows_and_second_copy_is_refused(rig, tmp_path, capsys):
    f, t = rig
    t.cycle()
    text = lt.page(t)
    assert "TOO EARLY" in text and "cannot place an order" in text and "Down" in text
    server = lt.serve({"test": t}, 0)
    try:
        assert lt.main(["--port", str(server.server_address[1]), "--data", str(tmp_path / "second")]) == 3
    finally:
        server.server_close()
    assert "already running" in capsys.readouterr().out and not (tmp_path / "second").exists()


def test_it_cannot_trade():
    src = FILE.read_text(encoding="utf-8")
    assert lt.HOSTS == {"gateway.polymarket.us", "api.elections.kalshi.com"}
    with pytest.raises(ValueError):
        lt.Reader("api.polymarket.us")
    assert re.findall(r"\.request\(\s*\"(\w+)\"", src) == ["GET"] and src.count(".request(") == 1
    for word in ("environ", "getenv", "secrets.env", "import pmus", "from pmus", "cryptography", "/orders", "POST"):
        assert word not in src
