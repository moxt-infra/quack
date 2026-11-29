#!/usr/bin/env python3

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from subprocess import Popen

from loguru import logger

from quack.exceptions import CommandTerminatedError
from quack.models.command import Command


class CommandManager:
    """命令管理器，用于跟踪和管理所有活跃的命令

    Commands start on worker threads, while termination runs inside a signal handler on the main thread. A signal
    handler may interrupt the main thread while it holds any lock, so `request_termination` never takes a lock or
    logs; `start` re-checks the terminating flag after registering, so a command that registers after that snapshot
    stops itself. A worker may still be inside `spawn` when the signal arrives, so once the signal's `SystemExit` has
    unwound, the main thread calls `terminate_all`, which takes the lock and therefore also reaches that command.
    """

    _active_commands: list[Command]
    _instance: CommandManager | None = None
    _instance_lock: threading.Lock = threading.Lock()

    def __init__(self) -> None:
        if CommandManager._instance is not None:
            raise RuntimeError("CommandManager 是单例类，请使用 get() 方法获取实例")
        self._active_commands = []
        self._lock = threading.Lock()
        self._terminating = False
        # Set while the main thread spawns a command; a signal arriving then defers its exit until registration ends.
        self._main_thread_spawning = False
        self._pending_exit_code: int | None = None
        CommandManager._instance = self

    @classmethod
    def get(cls) -> CommandManager:
        instance = cls._instance
        if instance is not None:
            return instance
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = CommandManager()
            return cls._instance

    @property
    def terminating(self) -> bool:
        return self._terminating

    def start(self, command: Command, spawn: Callable[[], Popen[bytes]]) -> Popen[bytes]:
        """Spawn and register a command unless Quack is terminating."""
        if self._terminating:
            raise CommandTerminatedError("Quack is terminating; the command was not started")
        on_main_thread = threading.current_thread() is threading.main_thread()
        with self._lock:
            # Checked under the lock so a command either starts before terminate_all's snapshot or not at all.
            if self._terminating:
                raise CommandTerminatedError("Quack is terminating; the command was not started")
            if on_main_thread:
                self._main_thread_spawning = True
            try:
                process = spawn()
                self._active_commands.append(command)
            except BaseException:
                if on_main_thread and self._pending_exit_code is not None:
                    # A signal deferred its exit while this spawn failed; exit as the signal asked.
                    raise SystemExit(self._pending_exit_code) from None
                raise
            finally:
                if on_main_thread:
                    self._main_thread_spawning = False
        if self._terminating:
            # Termination may have taken its snapshot before this command was registered.
            command.terminate()
            if on_main_thread and self._pending_exit_code is not None:
                raise SystemExit(self._pending_exit_code)
            raise CommandTerminatedError("Quack is terminating; the command was stopped")
        return process

    def register(self, command: Command) -> None:
        """注册一个活跃的命令"""
        with self._lock:
            self._active_commands.append(command)

    def unregister(self, command: Command) -> None:
        """取消注册一个命令"""
        with self._lock:
            # Once terminating, keep the command: its shell may have exited while children that ignore SIGTERM still
            # run, and terminate_all hands it to shutdown, which waits for and kills the whole process group.
            if not self._terminating and command in self._active_commands:
                self._active_commands.remove(command)

    def request_termination(self, exit_code: int) -> None:
        """Signal-handler entry point: stop every command and exit, without taking locks or logging.

        The first signal asks commands to stop (SIGTERM); a second one, as from pressing Ctrl+C twice, force-stops
        them (SIGKILL) before exiting at once.
        """
        force = self._terminating
        self._terminating = True
        # Copying a list is atomic under the GIL, so no lock is needed for the snapshot.
        for command in self._active_commands[:]:
            try:
                command.kill() if force else command.terminate()
            except Exception as error:
                os.write(2, f"终止命令时出错: {error}\n".encode())
        if self._main_thread_spawning:
            self._pending_exit_code = exit_code
            return
        raise SystemExit(exit_code)

    def terminate_all(self) -> list[Command]:
        """Refuse new commands, send SIGTERM to every active one and return them.

        Waits for a command another thread is spawning, so it must not run inside a signal handler. The commands stay
        registered, so a second signal during shutdown can still force-stop them.
        """
        self._terminating = True
        with self._lock:
            commands = self._active_commands[:]
        for cmd in commands:
            try:
                cmd.terminate()
            except Exception as e:
                logger.error(f"终止命令时出错: {e}")
        return commands
