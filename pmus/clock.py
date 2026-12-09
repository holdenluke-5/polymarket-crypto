"""Window math and Polymarket US slugs for the BTC up/down series."""

from __future__ import annotations

from datetime import datetime, timezone


def window_start(now: float, seconds: int) -> int:
    return int(now // seconds) * seconds


def event_slug(start_ts: int, timeframe: str) -> str:
    """e.g. btc-updown-5m-2026-12-08-0715z (verified against the gateway 2026-12-08)."""
    d = datetime.fromtimestamp(start_ts, timezone.utc)
    return f"btc-updown-{timeframe}-{d:%Y-%m-%d-%H%M}z"


def utc_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def next_utc_midnight(ts: float) -> float:
    return (int(ts // 86_400) + 1) * 86_400.0


def slug_start(slug: str) -> int | None:
    """Window start from an event slug like btc-updown-5m-2026-12-09-0125z."""
    try:
        stamp = slug.rsplit("-", 4)[-4:]
        d = datetime.strptime("-".join(stamp).rstrip("z"), "%Y-%m-%d-%H%M")
    except (ValueError, IndexError):
        return None
    return int(d.replace(tzinfo=timezone.utc).timestamp())
