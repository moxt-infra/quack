import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from quack.exceptions import CommandTerminatedError
from quack.models.command import running_process_groups
from quack.services import shutdown
from quack.services.workspace import WorkspaceAccess


def hold(access_context, release: threading.Event) -> threading.Thread:
    entered = threading.Event()

    def run():
        with access_context():
            entered.set()
            release.wait()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    entered.wait()
    return thread


def test_close_waits_for_a_write_and_then_refuses_new_access():
    workspace = WorkspaceAccess()
    release = threading.Event()
    hold(workspace.write, release)

    assert workspace.close(timeout=0.1) is False
    release.set()
    assert workspace.close(timeout=1) is True
    with pytest.raises(CommandTerminatedError), workspace.write():
        pass
    with pytest.raises(CommandTerminatedError), workspace.read():
        pass


def test_close_does_not_wait_for_a_read():
    """Reads (archiving outputs) leave the workspace unchanged, so shutdown may abandon them."""
    workspace = WorkspaceAccess()
    release = threading.Event()
    hold(workspace.read, release)

    assert workspace.close(timeout=0.1) is True
    release.set()


@pytest.mark.parametrize(("depth", "grace"), [(0, 5.0), (1, 4.0), (2, 3.0), (9, 1.0)])
def test_each_nesting_level_gets_a_shorter_grace_period(monkeypatch, depth, grace):
    monkeypatch.setattr(shutdown, "_nesting_depth", depth)
    assert shutdown.grace_seconds() == grace


def test_close_racing_a_starting_write_waits_for_it_or_stops_it():
    """close() may run between a writer taking the lock and checking the flag; it must not report drained then."""
    workspace = WorkspaceAccess()
    check = workspace._raise_if_closed
    results = []

    def close_during_check():
        closing = threading.Thread(target=lambda: results.append(workspace.close(timeout=2)))
        closing.start()
        closing.join(timeout=0.2)
        assert results == [], "close() returned while a write was starting"
        check()

    workspace._raise_if_closed = close_during_check
    with pytest.raises(CommandTerminatedError), workspace.write():
        pass
    deadline = time.monotonic() + 2
    while not results and time.monotonic() < deadline:
        time.sleep(0.01)
    assert results == [True]


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="zombies are told apart through /proc")
def test_a_group_of_only_zombies_counts_as_stopped():
    process = subprocess.Popen(["true"], start_new_session=True)
    deadline = time.monotonic() + 5
    while running_process_groups({process.pid}) and time.monotonic() < deadline:
        time.sleep(0.01)
    try:
        # Exited but not yet reaped: signal 0 still reaches the group, yet nothing in it is running.
        os.killpg(process.pid, 0)
        assert running_process_groups({process.pid}) == set()
    finally:
        process.wait()


def test_a_running_group_counts_as_running():
    process = subprocess.Popen(["sleep", "5"], start_new_session=True)
    try:
        assert running_process_groups({process.pid}) == {process.pid}
    finally:
        process.kill()
        process.wait()
