"""Keep the PC awake while the paper bot should be running (Windows only).

2026-11-19..23: the bot made no trades for ~4 days because the PC went to
sleep. Every thread in the app stopped at the same moment (the per-minute
regime monitor went silent too), so no watchdog inside the app could help.

Windows lets a program ask the system not to sleep while it works, the same
request a video player makes during a film: ``SetThreadExecutionState`` with
``ES_CONTINUOUS | ES_SYSTEM_REQUIRED``. That stops *idle* sleep only. Closing
a laptop lid, pressing the power button, or choosing Sleep in the Start menu
still put the PC to sleep, and the screen may still turn off (that's fine).

The request belongs to the thread that made it, so :func:`apply` must always
be called from the same long-lived thread (the controller's watchdog thread).
On other systems, or with ``KEEP_PC_AWAKE=off``, nothing is called.
"""
from __future__ import annotations

import sys
from typing import Any, Callable

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

# "on" (asked Windows to stay awake), "off" (not asking), "unsupported"
# (not Windows), "disabled" (KEEP_PC_AWAKE=off) or "error".
_state = "off"


def _default_api() -> Callable[[int], int] | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        return ctypes.windll.kernel32.SetThreadExecutionState  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 — never break the watchdog over this
        return None


def apply(want_awake: bool, *, enabled: bool = True, api: Any = None) -> str:
    """Ask Windows to stay awake (or release the request). Returns the state.

    Idempotent: the system call is only made when the wanted state changes.
    ``api`` is injectable for tests; by default it is the Windows function.
    """
    global _state
    if not enabled:
        if _state == "on":
            _call(api, ES_CONTINUOUS)
        _state = "disabled"
        return _state
    fn = api if api is not None else _default_api()
    if fn is None:
        _state = "unsupported"
        return _state
    target = "on" if want_awake else "off"
    if _state == target:
        return _state
    flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED if want_awake else ES_CONTINUOUS
    try:
        ok = fn(flags)
    except Exception:  # noqa: BLE001
        ok = 0
    _state = target if ok else "error"
    return _state


def _call(api: Any, flags: int) -> None:
    fn = api if api is not None else _default_api()
    if fn is None:
        return
    try:
        fn(flags)
    except Exception:  # noqa: BLE001
        pass


def state() -> str:
    """The last state :func:`apply` reached (for the screen)."""
    return _state


def _reset_for_tests() -> None:
    global _state
    _state = "off"
