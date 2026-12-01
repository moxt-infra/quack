#!/usr/bin/env python3

import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from loguru import logger
from pydantic import Field, computed_field, field_validator, model_validator

from quack.exceptions import CommandTerminatedError
from quack.models.base import BaseModel


class Command(BaseModel):
    command: str
    base_path: Path = Field(default_factory=Path)
    path: Path = Field(default_factory=Path)
    variables: dict[str, str] = Field(default_factory=dict)

    _process: subprocess.Popen | None = None
    # The command runs in its own session, so its process group ID equals its PID. Kept separately because children
    # can outlive the shell that started them, and the group must still be signalled after the shell is reaped.
    _process_group: int | None = None

    @model_validator(mode="before")
    @classmethod
    def validate_model(cls, data: dict[str, Any]) -> dict[str, Any]:
        if isinstance(data, str):
            return {"command": data}
        else:
            return data

    @field_validator("variables")
    @classmethod
    def validate_variables(cls, v: dict[str, str]) -> dict[str, str]:
        environ = dict(os.environ)
        environ.update(v)
        return environ

    @computed_field
    @property
    def cwd(self) -> Path:
        return self.base_path.joinpath(self.path).resolve()

    def execute(self, args: list[str] | None = None) -> None:
        """Run with the terminal as its output."""
        self._run(args, label=None)

    def execute_labeled(self, label: str) -> None:
        """Run alongside other commands, prefixing each output line with `label` so their output stays readable."""
        self._run(None, label=label)

    def _run(self, args: list[str] | None, label: str | None) -> None:
        from quack.services.command_manager import CommandManager

        command = " && ".join(self.command.strip().split("\n"))
        if args:
            command = " ".join((command, *args))

        # None inherits the terminal; a labeled command's output is relayed with its label.
        stdout = None if label is None else subprocess.PIPE
        stderr = None if label is None else subprocess.STDOUT

        def spawn() -> subprocess.Popen[bytes]:
            logger.info(f"正在执行命令 `{command}`...")
            # Assigned inside the manager's lock so terminate_all always sees the process it snapshots.
            self._process = subprocess.Popen(
                command,
                cwd=self.cwd,
                env=self.variables,
                shell=True,
                start_new_session=True,
                stdout=stdout,
                stderr=stderr,
            )
            self._process_group = self._process.pid
            return self._process

        try:
            manager = CommandManager.get()
            process = manager.start(self, spawn)
            if label is not None:
                try:
                    _LabeledRelay(process, f"[{label}] ".encode()).run()
                except BaseException:
                    # Never leave a running build behind: the caller releases the workspace once this returns.
                    self._stop_unrelayed(process)
                    raise
            returncode = process.wait()
            if returncode != 0:
                if manager.terminating:
                    # Stopped by Quack's own shutdown, not a build failure; callers must not report it as one.
                    raise CommandTerminatedError(f"Command stopped by shutdown: {command}")
                raise subprocess.CalledProcessError(returncode, command)
        finally:
            CommandManager.get().unregister(self)

    def _stop_unrelayed(self, process: subprocess.Popen[bytes]) -> None:
        """Stop a build whose output relay failed: SIGTERM, discard output so it cannot block, SIGKILL after grace."""
        from quack.services.shutdown import grace_seconds

        assert process.stdout is not None
        self.terminate()
        deadline = time.monotonic() + grace_seconds()
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while process.poll() is None and time.monotonic() < deadline:
                if selector.select(0.1) and not os.read(process.stdout.fileno(), 65536):
                    break
        if process.poll() is None:
            self.kill()
        process.wait()
        process.stdout.close()

    def terminate(self) -> None:
        """Ask the command's whole process group to stop."""
        self._signal_group(signal.SIGTERM)

    def kill(self) -> None:
        """Force-stop the command's whole process group, including children that ignore SIGTERM."""
        self._signal_group(signal.SIGKILL)

    @property
    def process_group(self) -> int | None:
        return self._process_group

    def reap(self) -> None:
        """Reap the shell if it exited, so it no longer counts as a member of its group."""
        if self._process is not None:
            _ = self._process.poll()

    def _signal_group(self, signum: signal.Signals) -> None:
        if self._process_group is not None:
            # The group may already be empty.
            with suppress(ProcessLookupError):
                os.killpg(self._process_group, signum)


_OUTPUT_LOCK = threading.Lock()


# After the command exits, read what it left until the output goes quiet. A background child that inherited the pipe
# may keep it open or keep writing; it must not outlive a non-exclusive build, so stop reading after the limit.
_QUIET_SECONDS = 0.2
_DRAIN_LIMIT_SECONDS = 2.0
# A line longer than this is written in pieces, so output without newlines cannot grow without bound.
_MAX_PENDING_BYTES = 64 * 1024


class _LabeledRelay:
    """Copies a process's output to stdout line by line with a label prefix."""

    def __init__(self, process: subprocess.Popen[bytes], prefix: bytes) -> None:
        assert process.stdout is not None
        self._process = process
        self._stream = process.stdout
        self._prefix = prefix
        self._pending = bytearray()
        self._discarding = False

    def run(self) -> None:
        """Relay until the output ends, or until the process has exited and its output is quiet."""
        with selectors.DefaultSelector() as selector:
            selector.register(self._stream, selectors.EVENT_READ)
            exited_at: float | None = None
            while True:
                chunk = self._read(selector, _QUIET_SECONDS)
                if chunk is None:
                    self._finish()
                    return
                # Decided before noting the exit, so output written just before the exit is read in one more round.
                if exited_at is not None and (not chunk or time.monotonic() - exited_at >= _DRAIN_LIMIT_SECONDS):
                    break
                if exited_at is None and self._process.poll() is not None:
                    exited_at = time.monotonic()
        self._finish()

    def _read(self, selector: selectors.BaseSelector, timeout: float) -> bytes | None:
        """Relay what is available within `timeout`; return the bytes read, or None at the end of the output."""
        if not selector.select(timeout):
            return b""
        chunk = os.read(self._stream.fileno(), 65536)
        if not chunk:
            return None
        self._pending += chunk
        end = self._pending.rfind(b"\n")
        if end >= 0:
            self._write(bytes(self._pending[:end]).split(b"\n"))
            del self._pending[: end + 1]
        if len(self._pending) > _MAX_PENDING_BYTES:
            self._write([bytes(self._pending)])
            self._pending.clear()
        return chunk

    def _finish(self) -> None:
        if self._pending:
            self._write([bytes(self._pending)])
            self._pending.clear()
        self._stream.close()

    def _write(self, lines: list[bytes]) -> None:
        if self._discarding or not lines:
            return
        try:
            with _OUTPUT_LOCK:
                _write_stdout(b"".join(self._prefix + line + b"\n" for line in lines))
        except (OSError, ValueError, AttributeError) as error:
            # Losing the log must not change the build: keep reading so the command never blocks on a full pipe.
            self._discarding = True
            logger.warning(
                f"无法写出 {self._prefix.decode(errors='replace').strip()} 的输出，后续输出将丢弃：{error!r}"
            )


def _write_stdout(data: bytes) -> None:
    """Write to the stdout file descriptor directly when there is one.

    A write blocked on a reader that stopped reading then holds no lock of Python's stdout buffer, which the interpreter
    flushes at exit and would abort on.
    """
    try:
        descriptor = sys.stdout.fileno()
    except (AttributeError, OSError, ValueError):
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return
    sys.stdout.flush()
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view) :]


def running_process_groups(groups: set[int]) -> set[int]:
    """Return the groups that still have a member that is not a zombie.

    Orphaned members become zombies until their new parent reaps them, which never happens when nothing reaps
    orphans (Quack as a container's PID 1, or a container whose PID 1 is `tail`). On Linux the process table shows
    their state, read once for all groups; elsewhere signal 0 is the best available check and counts zombies.
    """
    proc = Path("/proc")
    if not proc.is_dir():
        return {group for group in groups if _signal_zero_reaches(group)}
    running: set[int] = set()
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            # The process exited while being listed.
            continue
        # Fields after the parenthesised command name: state, parent PID, process group.
        fields = stat[stat.rindex(")") + 2 :].split()
        group = int(fields[2])
        if group in groups and fields[0] not in ("Z", "X"):
            running.add(group)
    return running


def _signal_zero_reaches(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
