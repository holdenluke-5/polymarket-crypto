"""Only one copy of the bot may run per app folder (runlock.py)."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

import pytest

from pmus import cli, runlock
from pmus.ledger import Ledger
from pmus.status_server import serve

ROOT = Path(__file__).resolve().parents[1]
HOLD = ("import sys, time; from pathlib import Path; from pmus import runlock; "
        "f = runlock.acquire(Path(sys.argv[1]), wait=0); print('held' if f else 'refused', flush=True); time.sleep(60)")


@pytest.fixture
def other_copy(home):
    p = subprocess.Popen([sys.executable, "-c", HOLD, str(home)], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "held"
        yield p
    finally:
        p.kill()
        p.wait()
        p.stdout.close()


def test_a_second_process_is_refused_until_the_first_is_gone(home, other_copy):
    waits = []
    assert runlock.acquire(home, wait=0.2, on_wait=lambda: waits.append(1), sleep=lambda s: None) is None
    assert waits == [1]
    other_copy.kill()   # a crash: nothing cleans up, yet the next start works
    other_copy.wait()
    f = runlock.acquire(home, wait=10)
    assert f is not None
    f.close()


def test_run_refuses_before_touching_anything(home, other_copy, monkeypatch, capsys):
    ledger = Ledger(home / "data" / "pmus.db")
    ledger.set("stop_requested", True)   # meant for the running copy: must survive
    monkeypatch.setattr(runlock, "WAIT_SECONDS", 0.0)
    monkeypatch.setattr(cli, "_run", lambda args: pytest.fail("a second copy started"))
    assert cli.cmd_run(argparse.Namespace(no_browser=True)) == cli.ALREADY_RUNNING
    assert "already running" in capsys.readouterr().out
    assert ledger.get("stop_requested") is True


def test_run_holds_the_lock_while_running(home, monkeypatch):
    seen = []

    def fake_run(args):
        seen.append(subprocess.run([sys.executable, "-c", HOLD.replace("time.sleep(60)", "pass"), str(home)],
                                   cwd=ROOT, capture_output=True, text=True).stdout.strip())
        return 0

    monkeypatch.setattr(cli, "_run", fake_run)
    try:
        assert cli.cmd_run(argparse.Namespace(no_browser=True)) == 0
        assert seen == ["refused"]
    finally:
        cli._run_lock.close()


def test_the_status_port_cannot_be_shared():
    a = serve(lambda: {}, {}, 0, "5m")
    try:
        with pytest.raises(OSError):
            serve(lambda: {}, {}, a.server_address[1], "5m")
    finally:
        a.shutdown()
        a.server_close()
