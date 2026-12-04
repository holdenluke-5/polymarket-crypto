"""Uptime record for the paper bot: PC sleep detection and a screen summary.

The controller's watchdog thread wakes every ``WATCHDOG_POLL_SECONDS``. If the
wall clock jumped much further than that between two polls, the whole process
was frozen in between, which on a desktop means the PC was asleep (or the app
was suspended). Before this module the watchdog then reported "no heartbeat
for 332427s ... abandoned the wedged loop", which read like a code hang when
the 2026-11-19..23 outage was really sleep.

Sleep periods are kept in ``config`` (``uptime.sleep_events``, newest last,
capped) so the simple screen and the daily check-in can say how long the bot
was unable to trade. Paper/observability only: nothing here touches trading.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

SLEEP_EVENTS_KEY = "uptime.sleep_events"
MAX_EVENTS = 50
# A poll that arrives this much later than scheduled means the process was
# frozen (sleep / suspend), not merely busy: ordinary scheduling jitter on a
# loaded PC is seconds, not a minute.
SUSPEND_SLACK_SECONDS = 60.0
# The loop beats after every 3 s tick; this long without a beat while the bot
# should be running is shown on the screen (the watchdog respawns at 180 s).
STALL_WARN_SECONDS = 60.0


def suspend_gap(prev_wall: float, now_wall: float, poll_seconds: float) -> float | None:
    """Seconds the process was frozen between two polls, or None if it wasn't."""
    gap = now_wall - prev_wall
    if gap > poll_seconds + SUSPEND_SLACK_SECONDS:
        return gap
    return None


def heartbeat_confirms(heartbeat_age: float, gap: float, poll_seconds: float) -> bool:
    """True when the loop's heartbeat is about as old as the wall-clock gap.

    While the PC sleeps nothing beats, so the heartbeat is at least as old as
    the gap (less one poll of slack). A wall-clock jump with a fresh heartbeat
    is a clock adjustment, not a sleep. A never-beaten loop (inf) confirms.
    """
    return heartbeat_age >= gap - poll_seconds - 5.0


def load_events(raw: str | None) -> list[dict[str, float]]:
    """Parse the stored list; anything malformed is dropped, never raised."""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    out: list[dict[str, float]] = []
    for item in data if isinstance(data, list) else []:
        try:
            start, end = float(item["from_ts"]), float(item["to_ts"])
        except (KeyError, TypeError, ValueError):
            continue
        if end > start:
            out.append({"from_ts": start, "to_ts": end})
    return out


def add_event(raw: str | None, from_ts: float, to_ts: float) -> str:
    events = load_events(raw)
    events.append({"from_ts": round(from_ts, 1), "to_ts": round(to_ts, 1)})
    return json.dumps(events[-MAX_EVENTS:])


def _clock(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M UTC")


def _duration(seconds: float) -> str:
    if seconds >= 2 * 3600:
        return f"{seconds / 3600:.1f} hours"
    if seconds >= 120:
        return f"{seconds / 60:.0f} minutes"
    return f"{seconds:.0f} seconds"


def sleep_message(from_ts: float, to_ts: float) -> str:
    return (
        f"The PC was asleep (or the app was paused) for {_duration(to_ts - from_ts)}, "
        f"from {_clock(from_ts)} to {_clock(to_ts)}. The bot can't trade while the "
        "PC sleeps; it picked up again on wake."
    )


async def record_sleep(from_ts: float, to_ts: float) -> None:
    """Store one sleep period and add it to the screen's Recent activity."""
    from db import get_config, notify, set_config

    raw = await get_config(SLEEP_EVENTS_KEY)
    await set_config(SLEEP_EVENTS_KEY, add_event(raw, from_ts, to_ts))
    await notify(
        "pc_asleep",
        sleep_message(from_ts, to_ts),
        {"from_ts": from_ts, "to_ts": to_ts, "seconds": round(to_ts - from_ts, 1)},
    )


def summarize(
    raw_events: str | None,
    *,
    now: float,
    heartbeat_age: float,
    desired_running: bool,
    keep_awake: str,
) -> dict[str, Any]:
    """Pure summary for ``/api/simple`` (``uptime`` key)."""
    events = load_events(raw_events)
    day_ago = now - 86400.0
    asleep_24h = 0.0
    count_24h = 0
    for ev in events:
        overlap = min(ev["to_ts"], now) - max(ev["from_ts"], day_ago)
        if overlap > 0:
            asleep_24h += overlap
            count_24h += 1
    last = events[-1] if events else None
    finite_age = heartbeat_age if heartbeat_age != float("inf") else None
    return {
        "heartbeat_age_s": None if finite_age is None else round(finite_age, 1),
        "loop_stalled": bool(
            desired_running
            and (finite_age is None or finite_age > STALL_WARN_SECONDS)
        ),
        "keep_awake": keep_awake,
        "last_sleep": None if last is None else {
            "from_ts": last["from_ts"],
            "to_ts": last["to_ts"],
            "seconds": round(last["to_ts"] - last["from_ts"], 1),
        },
        "asleep_last_24h_s": round(asleep_24h, 1),
        "sleeps_last_24h": count_24h,
    }


async def status(*, now: float, heartbeat_age: float, desired_running: bool, keep_awake: str) -> dict[str, Any]:
    from db import get_config

    return summarize(
        await get_config(SLEEP_EVENTS_KEY),
        now=now,
        heartbeat_age=heartbeat_age,
        desired_running=desired_running,
        keep_awake=keep_awake,
    )
