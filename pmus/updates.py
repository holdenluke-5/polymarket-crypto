"""Is a newer version of the bot on GitHub? (read-only; for the status page)

The installer writes the commit it installed to ``app/VERSION_COMMIT``. Every
30 minutes this asks GitHub for the newest commit on the bot's branch and, if
it differs, the status page says an update is waiting and to double-click
"Update Polymarket US Bot" on the desktop. Nothing here installs anything:
updating stays the owner's click, because new code shouldn't load into a
real-money bot on its own.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from pmus.http import Client, HttpError

REPO = "holdenluke-5/polymarket-crypto"
BRANCH = "polymarket-us-beta"
EVERY_SECONDS = 1800
VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION_COMMIT"


def installed_commit(path: Path = VERSION_FILE) -> str | None:
    try:
        sha = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return sha if len(sha) >= 7 else None


class UpdateChecker:
    def __init__(self, http: Client | None = None, version_file: Path = VERSION_FILE,
                 clock_fn=time.time) -> None:
        self.http = http or Client(timeout=10.0, retries=0)
        self.version_file = version_file
        self._now = clock_fn
        self.latest: str | None = None
        self.latest_message: str | None = None
        self.checked_at: float | None = None
        self.error: str | None = None

    def check(self) -> None:
        try:
            body = self.http.get_json(f"https://api.github.com/repos/{REPO}/commits/{BRANCH}")
            sha = str((body or {}).get("sha") or "")
            if len(sha) < 7:
                raise ValueError("GitHub gave no commit")
            self.latest = sha
            msg = (((body or {}).get("commit") or {}).get("message") or "").strip().splitlines()
            self.latest_message = msg[0][:120] if msg else None
            self.error = None
        except (HttpError, OSError, ValueError) as exc:
            self.error = str(exc)[:160]
        self.checked_at = self._now()

    def status(self) -> dict[str, Any]:
        mine = installed_commit(self.version_file)
        available = bool(mine and self.latest and mine != self.latest)
        return {"installed": mine[:7] if mine else None, "latest": self.latest[:7] if self.latest else None,
                "available": available, "latest_message": self.latest_message if available else None,
                "checked_at": self.checked_at, "error": self.error}

    def run(self, stop: threading.Event | None = None) -> None:
        while stop is None or not stop.is_set():
            self.check()
            time.sleep(EVERY_SECONDS)


def start() -> UpdateChecker:
    checker = UpdateChecker()
    threading.Thread(target=checker.run, name="updates", daemon=True).start()
    return checker
