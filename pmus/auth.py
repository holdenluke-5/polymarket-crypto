"""Polymarket US API request signing (docs.polymarket.us/api-reference/authentication).

Each authenticated request carries:
- ``X-PM-Access-Key``: the API key ID (a UUID from polymarket.us/developer)
- ``X-PM-Timestamp``: Unix time in milliseconds (must be within 30 s of the server)
- ``X-PM-Signature``: base64 Ed25519 signature of timestamp + METHOD + path,
  concatenated with no separators (path without the query string)

The secret key is base64; its first 32 bytes are the Ed25519 seed. The
``cryptography`` package is needed only here, i.e. only in live mode.
"""

from __future__ import annotations

import base64
import time


class AuthError(Exception):
    pass


class Signer:
    def __init__(self, key_id: str, secret_key_b64: str, clock_fn=time.time) -> None:
        if not key_id or not secret_key_b64:
            raise AuthError("API key ID and secret key are both required for live mode.")
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise AuthError("The 'cryptography' package is missing; re-run the installer.") from exc
        try:
            raw = base64.b64decode(secret_key_b64.strip(), validate=False)
        except (ValueError, TypeError) as exc:
            raise AuthError("The secret key isn't valid base64. Copy it again from polymarket.us/developer.") from exc
        if len(raw) < 32:
            raise AuthError("The secret key is too short. Copy it again from polymarket.us/developer.")
        self._key = Ed25519PrivateKey.from_private_bytes(raw[:32])
        self.key_id = key_id.strip()
        self._now = clock_fn

    def __repr__(self) -> str:  # never show key material
        return "Signer(key_id=***)"

    def headers(self, method: str, path: str) -> dict[str, str]:
        path = path.split("?", 1)[0]
        ts = str(int(self._now() * 1000))
        message = f"{ts}{method.upper()}{path}".encode("utf-8")
        signature = base64.b64encode(self._key.sign(message)).decode("ascii")
        return {
            "X-PM-Access-Key": self.key_id,
            "X-PM-Timestamp": ts,
            "X-PM-Signature": signature,
        }

    def public_key_b64(self) -> str:
        from cryptography.hazmat.primitives import serialization

        raw = self._key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        return base64.b64encode(raw).decode("ascii")
