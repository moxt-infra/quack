#!/usr/bin/env python3

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from quack.exceptions import CommandTerminatedError


class WorkspaceAccess:
    """Coordinates access to the shared workspace and lets shutdown drain the writes in flight.

    Most targets do not declare every file their build touches (tool caches, build info, package installs), so their
    builds and every cache restore take exclusive access and run alone. A target declared non-exclusive writes only
    its declared outputs and caches no other target uses; its build takes shared access and may run together with
    other non-exclusive builds and with archiving, which only reads outputs. A waiting exclusive access stops new
    shared access from starting, so a stream of shared builds cannot postpone a restore indefinitely.

    Writes run on daemon worker threads, which the interpreter freezes at exit, so shutdown closes the workspace and
    waits for the writes in flight instead of abandoning them; archiving leaves the workspace unchanged and is not
    waited for.
    """

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._closed = False
        self._exclusive = False
        self._shared = 0
        self._exclusive_waiting = 0
        self._writes = 0

    @contextmanager
    def write(self) -> Iterator[None]:
        """Write into the workspace alone; shutdown waits for it to finish."""
        with self._condition:
            self._exclusive_waiting += 1
            try:
                self._condition.wait_for(lambda: self._closed or not (self._exclusive or self._shared))
            finally:
                self._exclusive_waiting -= 1
                # Shared access held back by this waiter may start now.
                self._condition.notify_all()
            self._raise_if_closed()
            self._exclusive = True
            self._writes += 1
        try:
            yield
        finally:
            with self._condition:
                self._exclusive = False
                self._writes -= 1
                self._condition.notify_all()

    @contextmanager
    def shared_write(self) -> Iterator[None]:
        """Write only files no other access uses, alongside other shared access; shutdown waits for it to finish."""
        with self._shared_access(write=True):
            yield

    @contextmanager
    def read(self) -> Iterator[None]:
        """Read the workspace while no exclusive write runs; shutdown abandons it, since it changes nothing."""
        with self._shared_access(write=False):
            yield

    def close(self, timeout: float) -> bool:
        """Refuse new access and wait up to `timeout` seconds for the writes in flight; return whether they finished."""
        with self._condition:
            # Waiting accesses wake up and back out instead of starting.
            self._closed = True
            self._condition.notify_all()
            return self._condition.wait_for(lambda: self._writes == 0, timeout)

    @contextmanager
    def _shared_access(self, *, write: bool) -> Iterator[None]:
        with self._condition:
            self._condition.wait_for(lambda: self._closed or not (self._exclusive or self._exclusive_waiting))
            self._raise_if_closed()
            self._shared += 1
            self._writes += write
        try:
            yield
        finally:
            with self._condition:
                self._shared -= 1
                self._writes -= write
                self._condition.notify_all()

    def _raise_if_closed(self) -> None:
        if self._closed:
            raise CommandTerminatedError("Quack is shutting down; the workspace access was skipped")


WORKSPACE = WorkspaceAccess()
