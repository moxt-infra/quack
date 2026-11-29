#!/usr/bin/env python3

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from quack.exceptions import CommandTerminatedError


class WorkspaceAccess:
    """Serializes access to the shared workspace and lets shutdown drain the write in flight.

    Builds and cache restores write into the shared workspace, and targets do not declare every file they touch
    (tool caches, build info, package installs). Every workspace write therefore runs one at a time; only remote
    cache lookups, downloads and uploads run concurrently. Writes run on daemon worker threads, which the interpreter
    freezes at exit, so shutdown closes the workspace and waits for the current write instead of abandoning it.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._no_write_in_progress = threading.Event()
        self._no_write_in_progress.set()

    @contextmanager
    def write(self) -> Iterator[None]:
        """Write into the workspace; shutdown waits for it to finish."""
        with self._lock:
            # Marked before the check: close() sets the flag and then waits, so it either sees this write or the
            # write sees the flag.
            self._no_write_in_progress.clear()
            try:
                self._raise_if_closed()
                yield
            finally:
                self._no_write_in_progress.set()

    @contextmanager
    def read(self) -> Iterator[None]:
        """Read the workspace while no write runs; shutdown abandons it, since it leaves the workspace unchanged."""
        with self._lock:
            self._raise_if_closed()
            yield

    def close(self, timeout: float) -> bool:
        """Refuse new access and wait up to `timeout` seconds for the current write; return whether it finished."""
        # Closed before waiting, so a writer queued behind the current one backs out instead of starting.
        self._closed = True
        return self._no_write_in_progress.wait(timeout)

    def _raise_if_closed(self) -> None:
        if self._closed:
            raise CommandTerminatedError("Quack is shutting down; the workspace access was skipped")


WORKSPACE = WorkspaceAccess()
