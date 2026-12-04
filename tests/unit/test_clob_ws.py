"""CLOB market WebSocket order books (polymarket_bot/clob_ws.py), paper only."""
from __future__ import annotations

import asyncio
import json

import pytest

from polymarket_bot import clob_ws, paper
from polymarket_bot.paper import BookTop

UP, DOWN = "111", "222"


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _feed() -> tuple[clob_ws.ClobBookFeed, Clock]:
    clock = Clock()
    feed = clob_ws.ClobBookFeed(clock=clock)
    feed.want("main", (UP, DOWN))
    feed._subscribed = feed.wanted()
    feed._connected = True
    return feed, clock


def _book(asset: str, bids: list[tuple[str, str]], asks: list[tuple[str, str]]) -> dict:
    return {
        "event_type": "book", "asset_id": asset, "market": "0xm",
        "bids": [{"price": p, "size": s} for p, s in bids],
        "asks": [{"price": p, "size": s} for p, s in asks],
        "timestamp": "1795481100000", "hash": "h",
    }


def _change(asset: str, price: str, size: str, side: str) -> dict:
    return {
        "event_type": "price_change", "market": "0xm", "timestamp": "1",
        "price_changes": [{"asset_id": asset, "price": price, "size": size, "side": side}],
    }


class TestBooks:
    def test_book_then_best_levels(self) -> None:
        feed, _ = _feed()
        feed.handle_message(json.dumps(_book(UP, [("0.40", "5"), ("0.48", "30")],
                                             [("0.55", "9"), ("0.52", "12")])))
        assert feed.top(UP) == (0.48, 30.0, 0.52, 12.0)

    def test_changes_add_update_and_remove_levels(self) -> None:
        feed, _ = _feed()
        feed.handle_message(_book(UP, [("0.48", "30")], [("0.52", "12")]))
        feed.handle_message(json.dumps(_change(UP, "0.49", "7", "BUY")))
        assert feed.top(UP)[0] == 0.49
        feed.handle_message(_change(UP, "0.49", "0", "BUY"))  # "0" removes the level
        assert feed.top(UP)[0] == 0.48
        feed.handle_message(_change(UP, "0.51", "3", "SELL"))
        assert feed.top(UP)[2:] == (0.51, 3.0)

    def test_array_frames_and_pong(self) -> None:
        feed, _ = _feed()
        n = feed.handle_message(json.dumps([_book(UP, [("0.4", "1")], []),
                                            _book(DOWN, [], [("0.6", "1")])]))
        assert n == 2
        assert feed.handle_message("PONG") == 0
        assert feed.top(UP) == (0.4, 1.0, None, None)

    def test_change_before_book_is_ignored(self) -> None:
        feed, _ = _feed()
        assert feed.handle_message(_change(UP, "0.5", "1", "BUY")) == 0
        assert feed.top(UP) is None

    def test_unsubscribed_book_is_ignored(self) -> None:
        feed, _ = _feed()
        feed.handle_message(_book("999", [("0.4", "1")], []))
        assert feed.top("999") is None


class TestTrust:
    def test_stale_or_disconnected_returns_none(self) -> None:
        feed, clock = _feed()
        feed.handle_message(_book(UP, [("0.48", "30")], [("0.52", "12")]))
        clock.t += clob_ws.STALE_AFTER_S + 1
        assert feed.top(UP) is None
        clock.t -= clob_ws.STALE_AFTER_S + 1
        feed._connected = False
        assert feed.top(UP) is None

    def test_invalidate_drops_the_book_and_asks_to_reconnect(self) -> None:
        feed, _ = _feed()
        feed.handle_message(_book(UP, [("0.48", "30")], [("0.52", "12")]))
        feed.invalidate(UP, "test")
        assert feed.top(UP) is None and feed._reconnect is True

    def test_books_agree(self) -> None:
        assert clob_ws.books_agree((0.48, 1, 0.52, 1), 0.48, 0.52)
        assert not clob_ws.books_agree((0.48, 1, 0.52, 1), 0.47, 0.52)
        assert clob_ws.books_agree((None, None, 0.52, 1), None, 0.52)
        assert not clob_ws.books_agree((None, None, 0.52, 1), 0.40, 0.52)

    def test_wanted_is_the_union_of_slots(self) -> None:
        feed = clob_ws.ClobBookFeed()
        feed.want("main", ("a", "b"))
        feed.want("m15", ("c", ""))
        assert feed.wanted() == {"a", "b", "c"}
        feed.want("m15", ())
        assert feed.wanted() == {"a", "b"}


class TestPaperBookTop:
    @pytest.mark.asyncio
    async def test_rest_without_feed_and_ws_with_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rest_calls: list[str] = []

        async def fake_rest(client, token_id):
            rest_calls.append(token_id)
            return BookTop(0.47, 1.0, 0.53, 1.0)

        monkeypatch.setattr(paper, "_fetch_clob_book", fake_rest)
        monkeypatch.setattr(paper, "_clob_feed", None)
        book, ws = await paper._book_top_with_source(None, UP)  # type: ignore[arg-type]
        assert (book.best_bid, ws) == (0.47, False)

        feed, _ = _feed()
        feed.handle_message(_book(UP, [("0.48", "30")], [("0.52", "12")]))
        monkeypatch.setattr(paper, "_clob_feed", feed)
        monkeypatch.setattr(paper, "_book_reads", {})
        book, ws = await paper._book_top_with_source(None, UP)  # type: ignore[arg-type]
        assert (book.best_bid, book.best_ask, ws) == (0.48, 0.52, True)
        assert rest_calls == [UP]

    @pytest.mark.asyncio
    async def test_periodic_check_distrusts_a_wrong_book(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def fake_rest(client, token_id):
            return BookTop(0.40, 1.0, 0.45, 1.0)

        feed, _ = _feed()
        feed.handle_message(_book(UP, [("0.48", "30")], [("0.52", "12")]))
        monkeypatch.setattr(paper, "_fetch_clob_book", fake_rest)
        monkeypatch.setattr(paper, "_clob_feed", feed)
        monkeypatch.setattr(paper, "_book_reads", {UP: clob_ws.VERIFY_EVERY_TICKS - 1})
        book, ws = await paper._book_top_with_source(None, UP)  # type: ignore[arg-type]
        assert (book.best_bid, ws) == (0.40, False)
        assert feed.top(UP) is None and feed.stats["mismatches"] == 1

    @pytest.mark.asyncio
    async def test_live_mode_never_uses_the_socket(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def fake_rest(client, token_id):
            return BookTop(0.47, 1.0, 0.53, 1.0)

        feed, _ = _feed()
        feed.handle_message(_book(UP, [("0.48", "30")], [("0.52", "12")]))
        monkeypatch.setattr(paper, "_fetch_clob_book", fake_rest)
        monkeypatch.setattr(paper, "_clob_feed", feed)
        monkeypatch.setattr(paper, "_live_executor", object())
        _top, ws = await paper._book_top_with_source(None, UP)  # type: ignore[arg-type]
        assert ws is False


class TestCrossCheckRotation:
    @pytest.mark.asyncio
    async def test_every_token_gets_checked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        checked: list[str] = []

        async def fake_rest(client, token_id):
            checked.append(token_id)
            return BookTop(0.48, 1.0, 0.52, 1.0)

        feed, _ = _feed()
        feed.want("m15", ("333", "444"))
        feed._subscribed = feed.wanted()
        for tok in (UP, DOWN, "333", "444"):
            feed.handle_message(_book(tok, [("0.48", "30")], [("0.52", "12")]))
        monkeypatch.setattr(paper, "_fetch_clob_book", fake_rest)
        monkeypatch.setattr(paper, "_clob_feed", feed)
        monkeypatch.setattr(paper, "_book_reads", {})
        for _tick in range(clob_ws.VERIFY_EVERY_TICKS):
            for tok in (UP, DOWN, "333", "444"):
                await paper._book_top_with_source(None, tok)  # type: ignore[arg-type]
        assert sorted(checked) == sorted([UP, DOWN, "333", "444"])


class TestAgainstALocalServer:
    @pytest.mark.asyncio
    async def test_subscribe_book_change_ping_and_resubscribe(self) -> None:
        """A real socket: the feed subscribes, applies the book and changes,
        answers keepalive, and reconnects with the new tokens on a new window."""
        import websockets

        subscriptions: list[dict] = []

        async def handler(ws):
            async for msg in ws:
                if msg == "PING":
                    await ws.send("PONG")
                    continue
                sub = json.loads(msg)
                subscriptions.append(sub)
                for asset in sub["assets_ids"]:
                    await ws.send(json.dumps(_book(asset, [("0.48", "30")], [("0.52", "12")])))
                await ws.send(json.dumps(_change(sub["assets_ids"][0], "0.50", "4", "BUY")))

        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            feed = clob_ws.ClobBookFeed(url=f"ws://127.0.0.1:{port}")
            feed._connect = lambda mod: mod.connect(feed._url)  # no browser headers locally
            feed.want("main", (UP, DOWN))
            task = asyncio.create_task(feed.run())
            try:
                for _ in range(100):
                    if feed.top(UP) and feed.top(UP)[0] == 0.50:
                        break
                    await asyncio.sleep(0.02)
                assert subscriptions[0] == {"assets_ids": sorted([UP, DOWN]), "type": "market"}
                assert feed.top(UP)[0] == 0.50 and feed.top(DOWN)[0] == 0.48
                feed.want("main", ("333", "444"))
                for _ in range(200):
                    if feed.top("333"):
                        break
                    await asyncio.sleep(0.02)
                assert len(subscriptions) == 2 and feed.top("333") is not None
                assert feed.top(UP) is None  # old window's tokens are dropped
            finally:
                feed.stop()
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
