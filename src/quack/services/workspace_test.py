import threading
import time

import pytest

from quack.exceptions import CommandTerminatedError
from quack.services.workspace import WorkspaceAccess


def hold(access_context, release: threading.Event) -> threading.Thread:
    entered = threading.Event()

    def run():
        with access_context():
            entered.set()
            release.wait()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert entered.wait(timeout=2), "access was not granted"
    return thread


def wait_until(condition) -> None:
    deadline = time.monotonic() + 2
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.005)


def attempt(access_context) -> tuple[threading.Event, threading.Thread]:
    """Start an access in the background; the returned event is set once it is granted."""
    entered = threading.Event()

    def run():
        with access_context():
            entered.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return entered, thread


def test_shared_writes_and_reads_run_together():
    workspace = WorkspaceAccess()
    release = threading.Event()
    holders = [
        hold(workspace.shared_write, release),
        hold(workspace.shared_write, release),
        hold(workspace.read, release),
    ]

    release.set()
    for thread in holders:
        thread.join(timeout=2)


def test_an_exclusive_write_waits_for_shared_access_to_finish():
    workspace = WorkspaceAccess()
    release = threading.Event()
    holder = hold(workspace.shared_write, release)

    entered, _ = attempt(workspace.write)
    assert not entered.wait(timeout=0.2)
    release.set()
    holder.join(timeout=2)
    assert entered.wait(timeout=2)


def test_shared_access_waits_for_an_exclusive_write_to_finish():
    workspace = WorkspaceAccess()
    release = threading.Event()
    holder = hold(workspace.write, release)

    entered, _ = attempt(workspace.shared_write)
    assert not entered.wait(timeout=0.2)
    release.set()
    holder.join(timeout=2)
    assert entered.wait(timeout=2)


def test_a_waiting_exclusive_write_goes_before_later_shared_access():
    """Shared builds that keep starting must not postpone a restore indefinitely."""
    workspace = WorkspaceAccess()
    release_first = threading.Event()
    first = hold(workspace.shared_write, release_first)
    exclusive_entered, _ = attempt(workspace.write)
    wait_until(lambda: workspace._exclusive_waiting == 1)
    later_entered, _ = attempt(workspace.shared_write)

    assert not later_entered.wait(timeout=0.2)
    release_first.set()
    first.join(timeout=2)
    assert exclusive_entered.wait(timeout=2)
    assert later_entered.wait(timeout=2)


def test_close_waits_for_every_shared_write_and_not_for_reads():
    workspace = WorkspaceAccess()
    release_writes = threading.Event()
    release_read = threading.Event()
    writers = [hold(workspace.shared_write, release_writes) for _ in range(2)]
    hold(workspace.read, release_read)

    assert workspace.close(timeout=0.2) is False
    release_writes.set()
    for thread in writers:
        thread.join(timeout=2)
    assert workspace.close(timeout=1) is True
    release_read.set()


def test_close_refuses_access_that_is_still_waiting():
    workspace = WorkspaceAccess()
    release = threading.Event()
    holder = hold(workspace.write, release)
    errors = []

    def wait_for_write():
        try:
            with workspace.write():
                errors.append(None)
        except CommandTerminatedError as error:
            errors.append(error)

    waiter = threading.Thread(target=wait_for_write, daemon=True)
    waiter.start()
    wait_until(lambda: workspace._exclusive_waiting == 1)
    closing = threading.Thread(target=lambda: workspace.close(timeout=2), daemon=True)
    closing.start()
    waiter.join(timeout=2)
    assert len(errors) == 1 and isinstance(errors[0], CommandTerminatedError)
    release.set()
    holder.join(timeout=2)
    closing.join(timeout=2)


@pytest.mark.parametrize("access", ["write", "shared_write"])
def test_close_never_reports_drained_while_a_write_runs(access):
    """However close() interleaves with writers starting, it returns True only when no write is running."""
    workspace = WorkspaceAccess()
    running = 0
    counter = threading.Lock()
    observed = []

    def writer():
        nonlocal running
        try:
            with getattr(workspace, access)():
                with counter:
                    running += 1
                time.sleep(0.01)
                with counter:
                    running -= 1
        except CommandTerminatedError:
            pass

    threads = [threading.Thread(target=writer, daemon=True) for _ in range(20)]
    for thread in threads:
        thread.start()
    drained = workspace.close(timeout=5)
    with counter:
        observed.append(running)
    for thread in threads:
        thread.join(timeout=2)
    assert drained is True
    assert observed == [0]
