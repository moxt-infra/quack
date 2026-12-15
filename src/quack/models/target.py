#!/usr/bin/env python3

from __future__ import annotations

import hashlib
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from enum import Enum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger
from pydantic import Field

from quack.config import Config
from quack.exceptions import (
    CacheCorruptionError,
    CacheMissError,
    CacheSecurityError,
    CloudStorageTransientError,
    CommandTerminatedError,
)
from quack.models.base import BaseModel
from quack.models.command import Command
from quack.models.dependency import Dependency, DependencyTypeTarget
from quack.services.command_manager import CommandManager
from quack.services.workspace import WORKSPACE
from quack.utils.formatter import format_duration

if TYPE_CHECKING:
    from quack.cache import TargetCacheBackendType


class RunAbortedError(Exception):
    """Another target in the same run failed, so this one stopped before starting more work."""


class TargetRun:
    """State shared by one top-level execution across its dependency graph.

    Remote cache lookups, downloads and uploads share the `jobs` budget. A slot is held only around those calls,
    never while waiting for dependencies, so nested waits cannot deadlock. Cache restores and the builds of exclusive
    targets take the workspace alone; builds of non-exclusive targets share it, up to `jobs` at a time. A target
    shared by several dependents executes once; once any target fails, the others start no further work, matching
    sequential execution.
    """

    def __init__(self, jobs: int) -> None:
        self._io_slots = threading.BoundedSemaphore(jobs)
        self._build_slots = threading.BoundedSemaphore(jobs)
        self._executions: dict[str, Future[None]] = {}
        self._lock = threading.Lock()
        self._failed = threading.Event()

    @classmethod
    def from_config(cls, config: Config) -> TargetRun:
        return cls(config.jobs)

    def claim(self, name: str) -> tuple[Future[None], bool]:
        with self._lock:
            execution = self._executions.get(name)
            if execution is not None:
                return execution, False
            execution = Future()
            self._executions[name] = execution
            return execution, True

    def record_failure(self, error: BaseException) -> None:
        if not isinstance(error, (RunAbortedError, CommandTerminatedError)):
            self._failed.set()

    def raise_if_stopped(self) -> None:
        if CommandManager.get().terminating:
            raise CommandTerminatedError("Quack is terminating; remaining work was skipped")
        if self._failed.is_set():
            raise RunAbortedError("Another target failed; remaining work was skipped")

    @contextmanager
    def io_slot(self, timings: dict[str, float], phase: str) -> Iterator[None]:
        with self._io_slots:
            self.raise_if_stopped()
            with _timed(timings, phase):
                yield

    @contextmanager
    def build(self, target: Target, timings: dict[str, float]) -> Iterator[None]:
        if target.exclusive:
            with WORKSPACE.write():
                self.raise_if_stopped()
                with _timed(timings, "构建"):
                    yield
            return
        with self._build_slots, WORKSPACE.shared_write():
            self.raise_if_stopped()
            with _timed(timings, "构建"):
                yield


def run_concurrently(calls: list[Callable[[], None]]) -> list[BaseException]:
    """Run calls on daemon threads and return their errors in submission order.

    Daemon threads let an interrupted Quack exit without waiting for in-flight downloads, as the sequential version
    did; cache files are written to temporary paths and renamed, so an abandoned download leaves no partial entry.
    Workspace writes are not abandoned: shutdown drains them through `WORKSPACE.close`.
    """
    futures: list[Future[None]] = []
    for call in calls:
        future: Future[None] = Future()

        def run(call: Callable[[], None] = call, future: Future[None] = future) -> None:
            try:
                call()
            except BaseException as error:
                future.set_exception(error)
            else:
                future.set_result(None)

        threading.Thread(target=run, daemon=True).start()
        futures.append(future)
    return [error for future in futures if (error := future.exception()) is not None]


@contextmanager
def _timed(timings: dict[str, float], phase: str) -> Iterator[None]:
    start = time.monotonic()
    try:
        yield
    finally:
        timings[phase] = timings.get(phase, 0.0) + time.monotonic() - start


class TargetExecutionMode(Enum):
    NORMAL = "normal"  # 尝试加载，不存在则重新构建
    DEPS_ONLY = "deps-only"  # 类似 normal，但仅构建依赖项
    LOAD_ONLY = "load-only"  # 仅尝试加载缓存，不进行构建
    CACHE_ONLY = "cache-only"  # 按 checksum 加载缓存，未命中时不构建、交由调用方处理


class TargetOutputs(BaseModel):
    paths: set[str] = Field(default_factory=set)
    inherit: bool = Field(default=False)


class TargetOperations(BaseModel):
    build: Command


class Target(BaseModel):
    name: str = Field(max_length=48, pattern=r"^[a-z0-9\-]+:[a-z0-9\-:]+$")
    description: str = Field(max_length=255)
    module_path: Path = Field(default_factory=Path)  # quack.yaml 文件所在目录
    dependencies: list[Dependency] = Field(default_factory=list)
    outputs: TargetOutputs
    operations: TargetOperations
    # False declares that the build writes only the declared outputs and caches no other target uses, so it may run
    # together with other non-exclusive builds. Cache restores and exclusive builds still run alone.
    exclusive: bool = True

    _checksum_value: str | None = None
    expected_archive_checksum: str | None = None

    @property
    def checksum_value(self) -> str:
        if self._checksum_value is None:
            self._checksum_value = self.compute_checksum()
        return self._checksum_value

    @checksum_value.setter
    def checksum_value(self, value: str) -> None:
        if not re.fullmatch(r"[a-f0-9]{64}", value):
            raise CacheSecurityError("Invalid target checksum")
        self._checksum_value = value

    @property
    def cache_path(self) -> str:
        return f"{self.name}/{self.checksum_value[:2]}/{self.checksum_value[2:]}"

    @property
    def cache_archive_filename(self) -> str:
        return f"{self.name}.tar.zst"

    def compute_checksum(self) -> str:
        hash_tuple = [dep.checksum_value for dep in self.dependencies]
        logger.debug(f"Target {self.name} 各依赖 Checksum 值：")
        for dep in self.dependencies:
            logger.debug(f"- {dep.display_name}: {dep.checksum_value}")
        return hashlib.sha256(repr(hash_tuple).encode("utf-8")).hexdigest()

    def _build(self) -> None:
        if self.exclusive:
            self.operations.build.execute()
        else:
            # Runs alongside other builds, so its output is labeled to stay readable.
            self.operations.build.execute_labeled(self.name)

    def prepare_deps(
        self, config: Config, app_name: str, cache_backend: type[TargetCacheBackendType], run: TargetRun
    ) -> None:
        targets = [dep.target for dep in self.dependencies if isinstance(dep, DependencyTypeTarget)]
        errors = run_concurrently(
            [partial(target.execute_once, config, app_name, cache_backend, run) for target in targets]
        )
        primary = [error for error in errors if not isinstance(error, (RunAbortedError, CommandTerminatedError))]
        for error in primary:
            logger.error(f"Target {self.name} 的依赖执行失败：{error!r}")
        if errors:
            raise (primary or errors)[0]

    def execute_once(
        self, config: Config, app_name: str, cache_backend: type[TargetCacheBackendType], run: TargetRun
    ) -> None:
        execution, owner = run.claim(self.name)
        if not owner:
            execution.result()
            return
        try:
            self.execute(config, app_name, cache_backend, run=run)
        except BaseException as error:
            run.record_failure(error)
            execution.set_exception(error)
            raise
        execution.set_result(None)

    def execute(
        self,
        config: Config,
        app_name: str,
        cache_backend: type[TargetCacheBackendType],
        mode: TargetExecutionMode = TargetExecutionMode.NORMAL,
        run: TargetRun | None = None,
    ) -> None:
        from quack.cache import TargetCache

        run = run or TargetRun.from_config(config)
        timings: dict[str, float] = {}

        start_time = time.time()

        logger.info(f"正在执行 Target {self.name}...")
        logger.info(f"Target {self.name} Checksum 值：{self.checksum_value}")

        if mode == TargetExecutionMode.DEPS_ONLY:
            self.prepare_deps(config, app_name, cache_backend, run)
        else:
            logger.info(f"正在查找 Target {self.name} 的缓存...")
            cache = TargetCache(config, app_name, self, cache_backend)
            try:
                with run.io_slot(timings, "查找缓存"):
                    cache_exists = cache.hit()
            except CloudStorageTransientError as e:
                if mode == TargetExecutionMode.LOAD_ONLY:
                    raise
                if mode == TargetExecutionMode.CACHE_ONLY:
                    raise CacheMissError(f"Target {self.name} 缓存命中检查失败：{e}") from e
                logger.warning(f"缓存命中检查失败，将重新生成 Target {self.name}：{e}")
                cache_exists = False

            if mode == TargetExecutionMode.CACHE_ONLY:
                if not cache_exists:
                    raise CacheMissError(f"未找到 Target {self.name} 的缓存")
                logger.info(f"找到 Target {self.name} 的缓存，直接从缓存加载...")
                try:
                    with run.io_slot(timings, "加载缓存"):
                        cache.load()
                except (CloudStorageTransientError, CacheCorruptionError) as e:
                    raise CacheMissError(f"Target {self.name} 缓存加载失败：{e}") from e
            elif mode == TargetExecutionMode.LOAD_ONLY:
                if cache_exists:
                    logger.info(f"找到 Target {self.name} 的缓存，直接从缓存加载...")
                    with run.io_slot(timings, "加载缓存"):
                        cache.load()
                else:
                    logger.error(f"未找到 Target {self.name} 的缓存，无法进行加载")
                    sys.exit(1)
            else:
                if not cache_exists:
                    logger.info(f"未找到对应的缓存，开始重新生成缓存：{self.operations.build.command}")
                    self.prepare_deps(config, app_name, cache_backend, run)
                    with run.build(self, timings):
                        self._build()

                if cache_exists:
                    logger.info(f"找到 Target {self.name} 的缓存，直接从缓存加载...")
                    try:
                        with run.io_slot(timings, "加载缓存"):
                            cache.load()
                    except (CloudStorageTransientError, CacheCorruptionError) as e:
                        logger.warning(f"缓存加载失败，将重新生成 Target {self.name}：{e}")
                        self.prepare_deps(config, app_name, cache_backend, run)
                        with run.build(self, timings):
                            self._build()
                        cache_exists = False

                if not cache_exists:
                    logger.info(f"正在存入 Target {self.name} 的缓存，路径：{self.cache_path}")
                    try:
                        with run.io_slot(timings, "上传缓存"):
                            cache.save()
                    except CloudStorageTransientError as e:
                        logger.warning(f"上传缓存失败，将跳过云端缓存：{e}")

        elapsed = time.time() - start_time
        logger.success(f"Target {self.name} 执行完毕！")
        if timings:
            breakdown = "，".join(f"{phase} {seconds:.2f}s" for phase, seconds in timings.items())
            logger.info(f"Target {self.name} 耗时明细：{breakdown}")
        logger.info(f"执行耗时: {format_duration(elapsed)}")
