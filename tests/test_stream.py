"""The WebSocket client and the live Bitcoin price feed (no internet needed)."""
from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
import time

import pytest

from pmus import spot
from pmus.spot import LiveSpotFeed, StreamSpec
from pmus.ws import GUID, WebSocket, WebSocketClosed, WebSocketError, accept_key


# ------------------------------------------------------------ a tiny server

def _server_frame(opcode: int, payload: bytes, fin: bool = True) -> bytes:
    head = bytes([(0x80 if fin else 0) | opcode])
    n = len(payload)
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack("!H", n)
    else:
        head += bytes([127]) + struct.pack("!Q", n)
    return head + payload


def _read_client_frame(conn: socket.socket) -> tuple[int, bytes]:
    def exact(n: int) -> bytes:
        out = b""
        while len(out) < n:
            chunk = conn.recv(n - len(out))
            if not chunk:
                raise EOFError
            out += chunk
        return out

    b0, b1 = exact(2)
    assert b1 & 0x80, "client frames must be masked"
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack("!H", exact(2))[0]
    elif n == 127:
        n = struct.unpack("!Q", exact(8))[0]
    mask = exact(4)
    data = exact(n)
    return b0 & 0x0F, bytes(b ^ mask[i % 4] for i, b in enumerate(data))


class Server:
    """Accepts websocket clients and runs ``script(conn)`` for each."""

    def __init__(self, script, *, bad_accept: bool = False) -> None:
        self.script = script
        self.bad_accept = bad_accept
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.requests: list[str] = []
        self.received: list[tuple[int, bytes]] = []
        self.connections = 0
        self._stop = False
        threading.Thread(target=self._serve, daemon=True).start()

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/feed?x=1"

    def _serve(self) -> None:
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn: socket.socket) -> None:
        try:
            raw = b""
            while b"\r\n\r\n" not in raw:
                raw += conn.recv(4096)
            text = raw.decode()
            self.requests.append(text)
            key = next(line.split(":", 1)[1].strip() for line in text.split("\r\n")
                       if line.lower().startswith("sec-websocket-key"))
            acc = "wrong" if self.bad_accept else accept_key(key)
            conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                          f"Connection: Upgrade\r\nSec-WebSocket-Accept: {acc}\r\n\r\n").encode())
            self.script(conn, self)
        except (OSError, EOFError):
            pass
        finally:
            conn.close()

    def close(self) -> None:
        self._stop = True
        self.sock.close()


def test_accept_key_matches_the_rfc_example() -> None:
    # RFC 6455 section 1.3.
    assert accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
    assert base64.b64encode(hashlib.sha1(b"x" + GUID.encode()).digest())


def test_handshake_messages_pings_fragments_and_close() -> None:
    def script(conn, srv):
        conn.sendall(_server_frame(0x1, b'{"hello": 1}'))
        conn.sendall(_server_frame(0x9, b"are you there"))             # ping
        srv.received.append(_read_client_frame(conn))                   # the pong
        conn.sendall(_server_frame(0x1, b"frag", fin=False) + _server_frame(0x0, b"mented"))
        srv.received.append(_read_client_frame(conn))                   # client text
        conn.sendall(_server_frame(0x1, b"x" * 70000))                  # 64-bit length
        conn.sendall(_server_frame(0x8, struct.pack("!H", 1001)))

    srv = Server(script)
    try:
        ws = WebSocket(srv.url, timeout=3).connect()
        assert ws.recv() == '{"hello": 1}'
        assert ws.recv() == "fragmented"  # the ping was answered on the way
        ws.send_text("subscribe me")
        assert len(ws.recv()) == 70000
        with pytest.raises(WebSocketClosed, match="1001"):
            ws.recv()
        ws.close()
        assert srv.received[0] == (0xA, b"are you there")
        assert srv.received[1] == (0x1, b"subscribe me")
        req = srv.requests[0]
        assert req.startswith("GET /feed?x=1 HTTP/1.1") and "Sec-WebSocket-Version: 13" in req
        assert "permessage-deflate" not in req
    finally:
        srv.close()


def test_a_wrong_accept_key_is_refused() -> None:
    srv = Server(lambda conn, s: time.sleep(0.2), bad_accept=True)
    try:
        with pytest.raises(WebSocketError, match="accept key"):
            WebSocket(srv.url, timeout=2).connect()
    finally:
        srv.close()


def test_a_read_that_times_out_mid_frame_picks_up_where_it_stopped() -> None:
    def script(conn, srv):
        frame = _server_frame(0x1, b'{"price": "47000.5"}')
        conn.sendall(frame[:5])
        time.sleep(0.6)
        conn.sendall(frame[5:])
        time.sleep(0.3)

    srv = Server(script)
    try:
        ws = WebSocket(srv.url, timeout=0.3).connect()
        with pytest.raises(TimeoutError):
            ws.recv()
        ws.sock.settimeout(2)
        assert ws.recv() == '{"price": "47000.5"}'
        ws.close()
    finally:
        srv.close()


# ------------------------------------------------------------ message parsers

def test_coinbase_ticker_messages() -> None:
    # Shape from docs.cdp.coinbase.com/exchange/websocket-feed/channels (ticker).
    msg = {"type": "ticker", "sequence": 1, "product_id": "BTC-USD", "price": "47012.50",
           "best_bid": "47012.00", "best_bid_size": "0.5", "best_ask": "47013.00",
           "best_ask_size": "1.2", "side": "buy", "time": "2026-12-09T03:00:00.000Z"}
    assert spot._coinbase_ws(msg) == pytest.approx(47012.5)
    assert spot._coinbase_ws({**msg, "product_id": "ETH-USD"}) is None
    assert spot._coinbase_ws({"type": "heartbeat", "product_id": "BTC-USD"}) is None
    assert spot._coinbase_ws({**msg, "best_bid": None, "best_ask": None}) == pytest.approx(47012.5)
    assert spot._coinbase_ws_error({"type": "error", "message": "Failed", "reason": "bad"}) == "Failed: bad"
    assert spot._coinbase_ws_error(msg) is None


def test_kraken_ticker_messages() -> None:
    # Shape from docs.kraken.com/exchange/api-reference/spot-websocket-v2/ticker.
    msg = {"channel": "ticker", "type": "update", "data": [
        {"symbol": "BTC/USD", "bid": 47010.1, "bid_qty": 0.3, "ask": 47010.3, "ask_qty": 1.0,
         "last": 47010.2, "timestamp": "2026-12-09T03:00:00.000Z"}]}
    assert spot._kraken_ws(msg) == pytest.approx(47010.2)
    assert spot._kraken_ws({**msg, "type": "snapshot"}) == pytest.approx(47010.2)
    assert spot._kraken_ws({"channel": "heartbeat"}) is None
    assert spot._kraken_ws({"method": "subscribe", "success": True, "result": {}}) is None
    assert spot._kraken_ws_error({"method": "subscribe", "success": False, "error": "nope"}) == "nope"
    assert spot._kraken_ws_error(msg) is None
    sub = json.loads(spot.STREAMS["kraken"].subscribe[0])
    assert sub["params"] == {"channel": "ticker", "symbol": ["BTC/USD"], "event_trigger": "bbo", "snapshot": True}


# ------------------------------------------------------------ the live feed

class Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeHttp:
    def __init__(self, prices: dict[str, float]) -> None:
        self.prices = prices
        self.urls: list[str] = []

    def get_json(self, url: str):
        self.urls.append(url)
        if "candles" in url:
            return [[i * 60, 0, 0, 0, 47_000 + (i % 3) * 5, 0] for i in range(61)]
        for name, (u, _) in spot.SOURCES.items():
            if u == url:
                p = self.prices[name]
                if name == "kraken":
                    return {"result": {"XXBTZUSD": {"b": [str(p - 0.5)], "a": [str(p + 0.5)], "c": [str(p)]}}}
                if name == "coinbase":
                    return {"bid": p - 0.5, "ask": p + 0.5, "price": p}
                return {"bid": p - 0.5, "ask": p + 0.5, "last": p}
        raise AssertionError(url)


def _feed(clock, prices=None):
    http = FakeHttp(prices or {"coinbase": 47_000.0, "kraken": 47_002.0, "bitstamp": 47_004.0,
                               "gemini": 47_006.0})
    return LiveSpotFeed(http, 50.0, clock, start=False), http


def _cb(price: float) -> str:
    return json.dumps({"type": "ticker", "product_id": "BTC-USD", "best_bid": str(price - 0.5),
                       "best_ask": str(price + 0.5), "price": str(price)})


def test_streams_replace_rest_while_they_are_fresh() -> None:
    clock = Clock(1000.0)
    feed, http = _feed(clock)
    feed.on_message("coinbase", _cb(47_010.0))
    feed.on_message("kraken", json.dumps({"channel": "ticker", "type": "update",
                                          "data": [{"symbol": "BTC/USD", "bid": 47_011.5, "ask": 47_012.5}]}))
    feed.step()
    polled = {u for u in http.urls if "candles" not in u}
    assert polled == {spot.SOURCES["bitstamp"][0], spot.SOURCES["gemini"][0]}  # streams are fresh
    r = feed.read()
    assert r.problem is None and r.how == {"coinbase": "stream", "kraken": "stream",
                                           "bitstamp": "rest", "gemini": "rest"}
    assert r.price == pytest.approx((47_006.0 + 47_010.0) / 2)  # median of 4
    assert feed.sigma() is not None  # volatility fetched in the same pass
    # A stream goes quiet for more than 3 s: its exchange is polled over REST too.
    http.urls.clear()
    clock.t += 3.5
    feed.on_message("kraken", json.dumps({"channel": "ticker", "type": "update",
                                          "data": [{"symbol": "BTC/USD", "bid": 47_011.5, "ask": 47_012.5}]}))
    feed.step()
    assert spot.SOURCES["coinbase"][0] in http.urls and spot.SOURCES["kraken"][0] not in http.urls
    assert feed.read().how["coinbase"] == "rest"


def test_old_prices_are_dropped_and_an_older_rest_reply_never_overwrites_a_stream() -> None:
    clock = Clock(1000.0)
    feed, _ = _feed(clock)
    feed.on_message("coinbase", _cb(47_100.0))
    feed._store("coinbase", 46_000.0, 999.0, "rest")  # asked for before the stream price came
    assert feed.read().sources["coinbase"] == pytest.approx(47_100.0)
    clock.t += 3.1
    r = feed.read()
    assert "coinbase" not in r.sources and r.problem and r.ages["coinbase"] == pytest.approx(3.1)


def test_a_clock_set_back_neither_freezes_prices_nor_scrambles_the_history() -> None:
    wall, mono = Clock(1000.0), Clock(50.0)
    http = FakeHttp({"coinbase": 47_000.0, "kraken": 47_002.0, "bitstamp": 47_004.0, "gemini": 47_006.0})
    feed = LiveSpotFeed(http, 50.0, wall, start=False, mono_fn=mono)
    feed.on_message("coinbase", _cb(47_000.0))
    feed.step()
    wall.t -= 8.0          # Windows set the clock back 8 s
    mono.t += 1.0
    feed.on_message("coinbase", _cb(46_900.0))  # a newer price still replaces the old one
    assert feed.read().sources["coinbase"] == pytest.approx(46_900.0)
    mono.t += 3.5          # and goes stale on time, whatever the wall clock says
    assert "coinbase" not in feed.read().sources
    feed._last_poll.clear()
    feed.step()
    assert feed.price_at(992.0) is not None and feed.price_at(999.0) is None  # history restarted


def test_history_answers_price_at() -> None:
    clock = Clock(1000.0)
    feed, http = _feed(clock)
    for i in range(10):
        http.prices = {k: 47_000.0 + i * 10 for k in http.prices}
        feed._last_poll.clear()
        feed.step()
        clock.t += 0.25
    assert feed.price_at(1000.0) == pytest.approx(47_000.0)
    assert feed.price_at(1001.1) == pytest.approx(47_040.0)
    assert feed.price_at(999.0) is None      # before the history starts
    assert feed.price_at(1010.0) is None     # too long after the last sample


def test_stream_errors_are_reported_not_raised() -> None:
    clock = Clock(1000.0)
    feed, _ = _feed(clock)
    feed.on_message("coinbase", json.dumps({"type": "error", "message": "Failed to subscribe", "reason": "x"}))
    feed.on_message("coinbase", "not json")
    assert "Failed to subscribe" in feed.errors["coinbase stream"]
    assert feed.read().sources == {}


def test_the_background_threads_stream_and_reconnect() -> None:
    """End to end over a real socket: a Coinbase-style stream, dropped once."""
    def script(conn, srv):
        _read_client_frame(conn)  # the subscribe message
        for i in range(3):
            conn.sendall(_server_frame(0x1, _cb(47_200.0 + i).encode()))
            time.sleep(0.05)
        if srv.connections == 1:
            return  # drop the first connection
        while not srv._stop:
            conn.sendall(_server_frame(0x1, _cb(47_300.0).encode()))
            time.sleep(0.1)

    srv = Server(script)
    spec = StreamSpec(srv.url, (json.dumps({"type": "subscribe"}),), spot._coinbase_ws)
    http = FakeHttp({})
    feed = LiveSpotFeed(http, 50.0, sources={}, streams={"coinbase": spec})
    try:
        deadline = time.time() + 6
        while time.time() < deadline:
            r = feed.read()
            if r.sources.get("coinbase") == pytest.approx(47_300.0):
                break
            time.sleep(0.05)
        assert feed.read().sources.get("coinbase") == pytest.approx(47_300.0)
        assert srv.connections >= 2 and feed.stream_state["coinbase"] == "connected"
    finally:
        feed.close()
        srv.close()


def _self_signed(tmp_path):
    """A throwaway certificate for 'localhost' (tests only)."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path / "c.pem", tmp_path / "k.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return cert_path, key_path


def test_wss_over_tls_including_a_timeout_mid_frame(tmp_path) -> None:
    import ssl

    cert, key = _self_signed(tmp_path)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert, key)

    def script(conn, srv):
        frame = _server_frame(0x1, _cb(47_123.0).encode())
        conn.sendall(frame[:7])
        time.sleep(0.6)
        conn.sendall(frame[7:])
        srv.received.append(_read_client_frame(conn))
        time.sleep(0.3)

    class TlsServer(Server):
        def _one(self, conn):
            try:
                conn = server_ctx.wrap_socket(conn, server_side=True)
            except (OSError, ssl.SSLError):
                return
            super()._one(conn)

    srv = TlsServer(script)
    try:
        client_ctx = ssl.create_default_context(cafile=str(cert))
        ws = WebSocket(f"wss://localhost:{srv.port}/ws", timeout=0.3, ssl_context=client_ctx).connect()
        with pytest.raises(TimeoutError):
            ws.recv()
        ws.sock.settimeout(2)
        assert spot._coinbase_ws(json.loads(ws.recv())) == pytest.approx(47_123.0)
        ws.send_text("hello over tls")
        time.sleep(0.2)
        assert srv.received == [(0x1, b"hello over tls")]
        ws.close()
        # The default context refuses a certificate it doesn't trust.
        with pytest.raises(ssl.SSLError):
            WebSocket(f"wss://localhost:{srv.port}/ws", timeout=2).connect()
    finally:
        srv.close()
