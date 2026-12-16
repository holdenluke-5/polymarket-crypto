"""One running bot per app folder.

On 2026-12-15 two copies ran for 14 minutes: the installer and the desktop app
each started one, and Windows let both open the same status page port. The
lock is held by the operating system for as long as the process lives, so a
crash or a closed window releases it and no stale file can block a start.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import IO, Callable

LOCK_NAME = "bot.lock"
WAIT_SECONDS = 15.0  # a bot that was just asked to stop needs a few seconds


def _try_lock(f: IO[bytes]) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def acquire(home: Path, wait: float = WAIT_SECONDS, on_wait: Callable[[], None] | None = None,
            sleep=time.sleep) -> IO[bytes] | None:
    """The open lock file (keep it open for the whole run), or None if another
    copy still holds it after ``wait`` seconds."""
    path = home / "data" / LOCK_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+b")
    deadline = time.monotonic() + wait
    told = False
    while not _try_lock(f):
        if time.monotonic() >= deadline:
            f.close()
            return None
        if on_wait is not None and not told:
            told = True
            on_wait()
        sleep(0.5)
    return f
