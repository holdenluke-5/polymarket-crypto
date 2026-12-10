"""A small WebSocket client (RFC 6455) on the standard library.

Only what the Bitcoin price streams need: ws:// and wss:// URLs, text
messages, ping/pong and close. No compression extension is offered, so
servers send plain frames. Frames the client sends are masked, as the RFC
requires. One reader thread per connection; ``send_text`` may be called from
another thread.
"""

from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
import threading
from urllib.parse import urlsplit

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE_BYTES = 4 * 1024 * 1024
MAX_HEADER_BYTES = 16 * 1024
USER_AGENT = "pmus-bot/0.2 (+polymarket-us beta; personal use)"


class WebSocketError(Exception):
    """The connection failed or the server broke the protocol."""


class WebSocketClosed(WebSocketError):
    """The server closed the connection."""


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + GUID).encode("ascii")).digest()).decode("ascii")


class WebSocket:
    def __init__(self, url: str, *, timeout: float = 10.0, headers: dict[str, str] | None = None,
                 ssl_context: ssl.SSLContext | None = None) -> None:
        self.url = url
        self.timeout = timeout
        self.headers = dict(headers or {})
        self.ssl_context = ssl_context
        self.sock: socket.socket | None = None
        self._buf = b""
        self._send_lock = threading.Lock()

    # -- connection ------------------------------------------------------------
    def connect(self) -> "WebSocket":
        parts = urlsplit(self.url)
        if parts.scheme not in ("ws", "wss") or not parts.hostname:
            raise WebSocketError(f"not a websocket URL: {self.url}")
        secure = parts.scheme == "wss"
        port = parts.port or (443 if secure else 80)
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        sock = socket.create_connection((parts.hostname, port), timeout=self.timeout)
        try:
            if secure:
                ctx = self.ssl_context or ssl.create_default_context()
                sock = ctx.wrap_socket(sock, server_hostname=parts.hostname)
            sock.settimeout(self.timeout)
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            host = parts.hostname if parts.port is None else f"{parts.hostname}:{parts.port}"
            lines = [
                f"GET {path} HTTP/1.1",
                f"Host: {host}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {key}",
                "Sec-WebSocket-Version: 13",
                f"User-Agent: {USER_AGENT}",
            ] + [f"{k}: {v}" for k, v in self.headers.items()]
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = sock.recv(4096)
                if not chunk:
                    raise WebSocketError("the server closed the connection during the handshake")
                raw += chunk
                if len(raw) > MAX_HEADER_BYTES:
                    raise WebSocketError("handshake reply too long")
            head, _, rest = raw.partition(b"\r\n\r\n")
            text = head.decode("latin-1")
            status_line, *header_lines = text.split("\r\n")
            parts_status = status_line.split(" ", 2)
            if len(parts_status) < 2 or parts_status[1] != "101":
                raise WebSocketError(f"handshake refused: {status_line[:120]}")
            got = {}
            for line in header_lines:
                name, _, value = line.partition(":")
                got[name.strip().lower()] = value.strip()
            if got.get("sec-websocket-accept") != accept_key(key):
                raise WebSocketError("handshake reply had the wrong accept key")
            self.sock, self._buf = sock, rest
            return self
        except BaseException:
            sock.close()
            raise

    def close(self) -> None:
        sock, self.sock = self.sock, None
        if sock is None:
            return
        try:
            with self._send_lock:
                sock.sendall(self._frame(0x8, struct.pack("!H", 1000)))
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    # -- sending ---------------------------------------------------------------
    @staticmethod
    def _frame(opcode: int, payload: bytes) -> bytes:
        head = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack("!Q", n)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return head + mask + masked

    def _send(self, opcode: int, payload: bytes) -> None:
        if self.sock is None:
            raise WebSocketError("not connected")
        with self._send_lock:
            try:
                self.sock.sendall(self._frame(opcode, payload))
            except OSError as exc:
                raise WebSocketError(f"send failed: {exc}") from exc

    def send_text(self, text: str) -> None:
        self._send(0x1, text.encode("utf-8"))

    def ping(self, payload: bytes = b"") -> None:
        self._send(0x9, payload[:125])

    # -- receiving -------------------------------------------------------------
    # A read can time out half way through a frame. Nothing is taken out of the
    # buffer until a whole frame is in it, and a message split over several
    # frames is kept on the object, so the next recv() carries on where the
    # timed-out one stopped.
    def _fill(self, n: int) -> None:
        while len(self._buf) < n:
            if self.sock is None:
                raise WebSocketError("not connected")
            chunk = self.sock.recv(max(4096, n - len(self._buf)))  # may raise socket.timeout
            if not chunk:
                raise WebSocketClosed("the server closed the connection")
            self._buf += chunk

    def _read_frame(self) -> tuple[bool, int, bytes]:
        self._fill(2)
        b0, b1 = self._buf[0], self._buf[1]
        if b0 & 0x70:
            raise WebSocketError("the server used an extension that wasn't offered")
        n = b1 & 0x7F
        off = 2
        if n == 126:
            self._fill(4)
            n = struct.unpack("!H", self._buf[2:4])[0]
            off = 4
        elif n == 127:
            self._fill(10)
            n = struct.unpack("!Q", self._buf[2:10])[0]
            off = 10
        if n > MAX_MESSAGE_BYTES:
            raise WebSocketError(f"frame of {n} bytes is too large")
        masked = bool(b1 & 0x80)
        mask_at = off
        if masked:
            off += 4
        self._fill(off + n)
        mask = self._buf[mask_at:mask_at + 4] if masked else b""
        payload = self._buf[off:off + n]
        self._buf = self._buf[off + n:]
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return bool(b0 & 0x80), b0 & 0x0F, payload

    _parts: list[bytes] | None = None

    def recv(self) -> str:
        """The next text (or binary, decoded) message. Answers pings itself.

        Raises ``socket.timeout`` (TimeoutError) when nothing arrives within
        the timeout, ``WebSocketClosed`` when the server closes.
        """
        while True:
            fin, opcode, payload = self._read_frame()
            if opcode == 0x9:  # ping
                self._send(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                try:
                    self._send(0x8, payload[:2])
                except WebSocketError:
                    pass
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else None
                raise WebSocketClosed(f"the server closed the connection (code {code})")
            if opcode in (0x1, 0x2):
                if self._parts is not None:
                    raise WebSocketError("a new message started before the last one ended")
                self._parts = [payload]
            elif opcode == 0x0:
                if self._parts is None:
                    raise WebSocketError("a continuation frame without a message")
                self._parts.append(payload)
            else:
                raise WebSocketError(f"unknown frame type {opcode}")
            if sum(len(p) for p in self._parts) > MAX_MESSAGE_BYTES:
                raise WebSocketError("message too large")
            if fin:
                parts, self._parts = self._parts, None
                return b"".join(parts).decode("utf-8", errors="replace")
