from __future__ import annotations

import base64
import os
import sys
from pathlib import Path
from typing import Any, Callable

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pmus import config  # noqa: E402
from pmus.http import Client, Response  # noqa: E402
from pmus.ledger import Ledger  # noqa: E402

# A fixed Ed25519 seed for tests only (never a real key).
TEST_SEED = bytes(range(32))
TEST_SECRET = base64.b64encode(TEST_SEED + bytes(32)).decode()
TEST_KEY_ID = "00000000-0000-4000-8000-000000000000"


class FakeTransport:
    """Routes (METHOD, url-without-query or full url) to responses; records calls."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], Any] = {}
        self.calls: list[dict[str, Any]] = []

    def on(self, method: str, url: str, body: Any = None, status: int = 200,
           headers: dict[str, str] | None = None) -> None:
        self.routes[(method, url)] = Response(status, body, headers or {})

    def on_call(self, method: str, url: str, fn: Callable[[dict[str, Any]], Response]) -> None:
        self.routes[(method, url)] = fn

    def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None,
                timeout: float) -> Response:
        call = {"method": method, "url": url, "headers": dict(headers), "body": body}
        self.calls.append(call)
        hit = self.routes.get((method, url))
        if hit is None:  # routes are registered without query strings
            hit = self.routes.get((method, url.split("?", 1)[0]))
        if hit is None:
            return Response(404, {"message": "no route"}, {})
        if callable(hit):
            return hit(call)
        return hit


@pytest.fixture(autouse=True)
def _never_the_real_app_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may read the owner's real config.env or secrets.env."""
    monkeypatch.setenv("PMUS_HOME", str(tmp_path / "pmus-home"))


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def http(transport: FakeTransport) -> Client:
    return Client(transport, retries=1, sleep=lambda s: None)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PMUS_HOME", str(tmp_path))
    for key in list(os.environ):
        if key.startswith("PMUS_") and key != "PMUS_HOME":
            monkeypatch.delenv(key)
    config.ensure_files(tmp_path)
    return tmp_path


@pytest.fixture
def ledger(tmp_path: Path) -> Ledger:
    return Ledger(tmp_path / "data" / "t.db")


def settings(**over: Any) -> config.Settings:
    # Tests use the bot's own model unless they set copy mode themselves.
    base = config.Settings(home=Path("/nonexistent"), strategy="own")
    return config.Settings(**{**base.__dict__, **over})
