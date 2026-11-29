#!/usr/bin/env python3

import os
import signal
import subprocess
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
        from quack.services.command_manager import CommandManager

        command = " && ".join(self.command.strip().split("\n"))
        if args:
            command = " ".join((command, *args))

        def spawn() -> subprocess.Popen[bytes]:
            logger.info(f"正在执行命令 `{command}`...")
            # Assigned inside the manager's lock so terminate_all always sees the process it snapshots.
            self._process = subprocess.Popen(
                command,
                cwd=self.cwd,
                env=self.variables,
                shell=True,
                start_new_session=True,
            )
            self._process_group = self._process.pid
            return self._process

        try:
            manager = CommandManager.get()
            returncode = manager.start(self, spawn).wait()
            if returncode != 0:
                if manager.terminating:
                    # Stopped by Quack's own shutdown, not a build failure; callers must not report it as one.
                    raise CommandTerminatedError(f"Command stopped by shutdown: {command}")
                raise subprocess.CalledProcessError(returncode, command)
        finally:
            CommandManager.get().unregister(self)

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
