#!/usr/bin/env python3

from __future__ import annotations

import os
import time

from loguru import logger

from quack.consts import NESTING_DEPTH_VARIABLE
from quack.models.command import running_process_groups
from quack.services.command_manager import CommandManager
from quack.services.workspace import WORKSPACE

# Matches the usual stop sequence (docker stop, systemd): SIGTERM, a short grace period, then SIGKILL. It stays well
# inside the 7.5 seconds GitHub Actions waits between SIGINT and SIGTERM when it cancels a job.
TERMINATION_GRACE_SECONDS = 5.0
KILL_WAIT_SECONDS = 2.0
_POLL_SECONDS = 0.05

# A build may run Quack again, and that inner Quack starts its commands in their own sessions, out of reach of the
# outer Quack's process-group kill. Each nesting level therefore gets a shorter grace period than its parent, so the
# inner Quack force-stops its own commands before the outer one force-stops it.
NESTED_GRACE_STEP_SECONDS = 1.0
_MIN_GRACE_SECONDS = 1.0


def _inherited_nesting_depth() -> int:
    value = os.environ.get(NESTING_DEPTH_VARIABLE, "")
    return int(value) if value.isdigit() else 0


# Read at import, before export_nesting_depth raises it for child processes.
_nesting_depth = _inherited_nesting_depth()


def export_nesting_depth() -> None:
    """Tell commands, and any Quack they run, that they run one level deeper. Call before commands capture the
    environment."""
    os.environ[NESTING_DEPTH_VARIABLE] = str(_nesting_depth + 1)


def grace_seconds() -> float:
    return max(_MIN_GRACE_SECONDS, TERMINATION_GRACE_SECONDS - NESTED_GRACE_STEP_SECONDS * _nesting_depth)


def shutdown_after_signal() -> None:
    """Stop all work once a signal's SystemExit has unwound the main thread.

    Worker threads are daemons that the interpreter freezes at exit, so before exiting this stops every command
    (including one a worker was still spawning), lets the workspace write in flight finish, and refuses new ones.
    It runs outside the signal handler, so it may take locks and log; another signal interrupts it and exits at once.
    """
    grace = grace_seconds()
    deadline = time.monotonic() + grace
    manager = CommandManager._instance
    commands = manager.terminate_all() if manager is not None else []
    drained = WORKSPACE.close(timeout=_remaining(deadline))

    groups = {group for command in commands if (group := command.process_group) is not None}

    def running() -> set[int]:
        for command in commands:
            command.reap()
        return running_process_groups(groups)

    while running() and _remaining(deadline) > 0:
        time.sleep(_POLL_SECONDS)
    survivors = running()
    # Every group gets SIGKILL, not only those seen running: the process table may not show every member (another
    # PID namespace, or /proc mounted with hidepid), and signalling an empty group is a no-op.
    for command in commands:
        command.kill()
    if survivors:
        logger.warning(f"{len(survivors)} 个命令未在 {grace:g} 秒内响应 SIGTERM，已发送 SIGKILL")

    if not drained:
        drained = WORKSPACE.close(timeout=KILL_WAIT_SECONDS)
    if not drained:
        logger.warning("工作区写入未能在退出前结束，部分输出可能不完整")


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())
