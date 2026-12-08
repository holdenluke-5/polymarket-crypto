"""A small JSON-over-HTTPS client on the standard library (no installs needed).

``Transport`` is the seam the tests replace. Retries only idempotent GETs, on
429 / 5xx / network errors, with backoff, as the Polymarket US rate-limit page
asks. POSTs are never retried here: order placement handles that itself with
an Idempotency-Key.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Protocol

USER_AGENT = "pmus-bot/0.1 (+polymarket-us beta; personal use)"


@dataclass
class Response:
    status: int
    body: Any  # parsed JSON, or the raw text when it isn't JSON
    headers: dict[str, str]

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def server_time(self) -> float | None:
        """The server's clock from its Date header (seconds), if present."""
        raw = self.headers.get("date") or self.headers.get("Date")
        if not raw:
            return None
        try:
            return parsedate_to_datetime(raw).timestamp()
        except (TypeError, ValueError):
            return None


class Transport(Protocol):
    def request(self, method: str, url: str, headers: dict[str, str],
                body: bytes | None, timeout: float) -> Response: ...


class UrllibTransport:
    def request(self, method: str, url: str, headers: dict[str, str],
                body: bytes | None, timeout: float) -> Response:
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                status = resp.status
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as err:
            raw = err.read() or b""
            status = err.code
            hdrs = {k.lower(): v for k, v in (err.headers or {}).items()}
        text = raw.decode("utf-8", errors="replace")
        try:
            parsed: Any = json.loads(text) if text else None
        except ValueError:
            parsed = text
        return Response(status, parsed, hdrs)


class HttpError(Exception):
    """A request that failed for good (after any retries)."""

    def __init__(self, message: str, status: int | None = None, body: Any = None):
        super().__init__(message)
        self.status = status
        self.body = body


class Client:
    def __init__(self, transport: Transport | None = None, *, timeout: float = 6.0,
                 retries: int = 2, sleep=time.sleep) -> None:
        self.transport = transport or UrllibTransport()
        self.timeout = timeout
        self.retries = retries
        self._sleep = sleep

    def call(self, method: str, url: str, *, headers: dict[str, str] | None = None,
             payload: Any = None) -> Response:
        hdrs = {"Accept": "application/json", "User-Agent": USER_AGENT}
        hdrs.update(headers or {})
        body = None
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        attempts = 1 + (self.retries if method == "GET" else 0)
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                resp = self.transport.request(method, url, hdrs, body, self.timeout)
            except (OSError, urllib.error.URLError) as exc:  # network trouble
                last = exc
                resp = None
            if resp is not None and resp.status not in (429, 500, 502, 503, 504):
                return resp
            if resp is not None:
                last = HttpError(f"HTTP {resp.status} from {url}", resp.status, resp.body)
            if attempt + 1 < attempts:
                self._sleep(min(1.0 * (2 ** attempt), 4.0))
        if isinstance(last, HttpError):
            raise last
        raise HttpError(f"{method} {url} failed: {last}")

    def get_json(self, url: str, headers: dict[str, str] | None = None) -> Any:
        resp = self.call("GET", url, headers=headers)
        if not resp.ok:
            raise HttpError(f"HTTP {resp.status} from {url}", resp.status, resp.body)
        return resp.body
