"""PC sleep detection, the stay-awake request and the screen's uptime block.

2026-11-19..23: the paper bot made no trades for ~4 days. The log showed the
whole process silent (even the per-minute regime monitor), i.e. the PC slept;
the watchdog then reported "no heartbeat for 332427s ... wedged loop".
"""
from __future__ import annotations

import json

import pytest

import polymarket_bot.controller as controller
from polymarket_bot import keep_awake, uptime


class TestSuspendGap:
    def test_normal_poll_is_not_a_sleep(self) -> None:
        assert uptime.suspend_gap(1000.0, 1021.0, 20.0) is None

    def test_jitter_under_a_minute_is_not_a_sleep(self) -> None:
        assert uptime.suspend_gap(1000.0, 1075.0, 20.0) is None

    def test_long_gap_is_a_sleep(self) -> None:
        assert uptime.suspend_gap(1000.0, 1000.0 + 332427.0, 20.0) == pytest.approx(332427.0)


class TestHeartbeatConfirms:
    def test_sleep_leaves_an_old_heartbeat(self) -> None:
        assert uptime.heartbeat_confirms(332_430.0, 332_427.0, 20.0)
        assert uptime.heartbeat_confirms(float("inf"), 500.0, 20.0)

    def test_clock_jump_with_a_fresh_heartbeat_is_not_sleep(self) -> None:
        assert not uptime.heartbeat_confirms(3.0, 3600.0, 20.0)


class TestEvents:
    def test_add_and_load_round_trip(self) -> None:
        raw = uptime.add_event(None, 100.0, 400.0)
        assert uptime.load_events(raw) == [{"from_ts": 100.0, "to_ts": 400.0}]

    def test_capped_to_newest(self) -> None:
        raw = None
        for i in range(uptime.MAX_EVENTS + 5):
            raw = uptime.add_event(raw, i * 1000.0, i * 1000.0 + 10)
        events = uptime.load_events(raw)
        assert len(events) == uptime.MAX_EVENTS
        assert events[-1]["from_ts"] == (uptime.MAX_EVENTS + 4) * 1000.0

    @pytest.mark.parametrize("raw", ["not json", "{}", json.dumps([{"from_ts": 5}]), ""])
    def test_malformed_is_ignored(self, raw: str) -> None:
        assert uptime.load_events(raw) == []

    def test_message_is_plain_and_has_duration(self) -> None:
        text = uptime.sleep_message(0.0, 8.3 * 3600)
        assert "asleep" in text and "8.3 hours" in text


class TestSummary:
    def test_counts_only_the_last_24_hours(self) -> None:
        now = 1_000_000.0
        raw = uptime.add_event(None, now - 200_000, now - 199_000)  # old
        raw = uptime.add_event(raw, now - 90_000, now - 82_800)  # 2h, 1h inside
        raw = uptime.add_event(raw, now - 3_600, now - 1_800)  # 30 min
        out = uptime.summarize(
            raw, now=now, heartbeat_age=2.0, desired_running=True, keep_awake="on"
        )
        assert out["sleeps_last_24h"] == 2
        assert out["asleep_last_24h_s"] == pytest.approx(3600 + 1800)
        assert out["last_sleep"]["seconds"] == pytest.approx(1800)
        assert out["loop_stalled"] is False
        assert out["keep_awake"] == "on"

    def test_stalled_only_while_running(self) -> None:
        running = uptime.summarize(None, now=0, heartbeat_age=400.0,
                                   desired_running=True, keep_awake="off")
        stopped = uptime.summarize(None, now=0, heartbeat_age=400.0,
                                   desired_running=False, keep_awake="off")
        assert running["loop_stalled"] is True
        assert stopped["loop_stalled"] is False

    def test_never_beaten_is_none_not_infinity(self) -> None:
        out = uptime.summarize(None, now=0, heartbeat_age=float("inf"),
                               desired_running=False, keep_awake="off")
        assert out["heartbeat_age_s"] is None
        json.dumps(out)  # must be JSON-safe


class TestKeepAwake:
    def setup_method(self) -> None:
        keep_awake._reset_for_tests()

    def test_asks_once_and_releases(self) -> None:
        calls: list[int] = []

        def api(flags: int) -> int:
            calls.append(flags)
            return 1

        assert keep_awake.apply(True, api=api) == "on"
        assert keep_awake.apply(True, api=api) == "on"  # idempotent
        assert keep_awake.apply(False, api=api) == "off"
        on = keep_awake.ES_CONTINUOUS | keep_awake.ES_SYSTEM_REQUIRED
        assert calls == [on, keep_awake.ES_CONTINUOUS]

    def test_disabled_never_asks(self) -> None:
        calls: list[int] = []
        assert keep_awake.apply(True, enabled=False, api=calls.append) == "disabled"
        assert calls == []

    def test_failed_call_reports_error(self) -> None:
        assert keep_awake.apply(True, api=lambda flags: 0) == "error"

    def test_unsupported_off_windows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(keep_awake.sys, "platform", "linux")
        assert keep_awake.apply(True) == "unsupported"


class TestWatchdogIgnoresClockJumps:
    def test_fresh_heartbeat_means_no_sleep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = {"t": 1000.0}
        recorded: list[tuple[float, float]] = []
        polls = {"n": 0}

        class _Stop(Exception):
            pass

        def fake_sleep(_s: float) -> None:
            polls["n"] += 1
            if polls["n"] > 1:
                raise _Stop
            clock["t"] += 3600.0  # the clock was set forward an hour

        async def fake_record(a: float, b: float) -> None:
            recorded.append((a, b))

        monkeypatch.setattr(controller.time, "sleep", fake_sleep)
        monkeypatch.setattr(controller.time, "time", lambda: clock["t"])
        monkeypatch.setattr(controller._uptime, "record_sleep", fake_record)
        monkeypatch.setattr(controller._paper, "heartbeat_age_seconds", lambda: 3.0)
        monkeypatch.setattr(controller, "_keep_pc_awake", lambda: None)
        monkeypatch.setattr(controller, "_desired_running", True)
        with pytest.raises(_Stop):
            controller._watchdog_loop()
        assert recorded == []


class TestWatchdogRecordsSleep:
    def test_sleep_gap_is_recorded_and_restart_says_woke(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One watchdog poll after a 4-day sleep: a sleep event plus a
        'PC just woke up' restart message, never 'wedged'."""
        clock = {"t": 1000.0}
        recorded: list[tuple[float, float]] = []
        notes: list[str] = []
        respawned: list[bool] = []

        class _Stop(Exception):
            pass

        polls = {"n": 0}

        def fake_sleep(_s: float) -> None:
            polls["n"] += 1
            if polls["n"] > 1:
                raise _Stop
            clock["t"] += 332_427.0

        async def fake_record(a: float, b: float) -> None:
            recorded.append((a, b))

        async def fake_notify(kind: str, text: str, details: dict | None = None) -> None:
            notes.append(text)

        monkeypatch.setattr(controller.time, "sleep", fake_sleep)
        monkeypatch.setattr(controller.time, "time", lambda: clock["t"])
        monkeypatch.setattr(controller._uptime, "record_sleep", fake_record)
        monkeypatch.setattr(controller, "notify", fake_notify)
        monkeypatch.setattr(controller._paper, "heartbeat_age_seconds", lambda: 332_427.0)
        monkeypatch.setattr(controller._paper, "_beat", lambda: None)
        monkeypatch.setattr(
            controller, "_ensure_runner_started", lambda force=False: respawned.append(force)
        )
        monkeypatch.setattr(controller, "_keep_pc_awake", lambda: None)
        monkeypatch.setattr(controller, "_desired_running", True)
        monkeypatch.setattr(controller, "_mode_cache", "paper")
        with pytest.raises(_Stop):
            controller._watchdog_loop()
        assert recorded == [(1000.0, 1000.0 + 332_427.0)]
        assert respawned == [True]
        assert len(notes) == 1 and "woke up" in notes[0]
