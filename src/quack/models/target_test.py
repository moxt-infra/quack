import threading
import time
from typing import ClassVar, cast
from unittest import mock

import pytest
from pydantic import ValidationError

from quack.cache import TargetCacheBackendType
from quack.config import Config
from quack.exceptions import CacheCorruptionError, CacheMissError, CloudStorageError, CloudStorageTransientError
from quack.models.target import Target, TargetExecutionMode


class RecordingCacheBackend:
    NAME: ClassVar[str] = "recording"
    exists_result: ClassVar[bool] = False
    exists_error: ClassVar[Exception | None] = None
    load_error: ClassVar[Exception | None] = None
    save_error: ClassVar[Exception | None] = None
    exists_calls: ClassVar[int] = 0
    load_calls: ClassVar[int] = 0
    save_calls: ClassVar[int] = 0

    def __init__(self, _config: Config, _app_name: str) -> None:
        pass

    def exists(self, _target: Target) -> bool:
        type(self).exists_calls += 1
        error = type(self).exists_error
        if error is not None:
            raise error
        return type(self).exists_result

    def load(self, _target: Target) -> None:
        type(self).load_calls += 1
        error = type(self).load_error
        if error is not None:
            raise error

    def save(self, _target: Target) -> None:
        type(self).save_calls += 1
        error = type(self).save_error
        if error is not None:
            raise error


def reset_recording_cache_backend(
    *,
    exists_result: bool = False,
    exists_error: Exception | None = None,
    load_error: Exception | None = None,
    save_error: Exception | None = None,
) -> type[TargetCacheBackendType]:
    RecordingCacheBackend.exists_result = exists_result
    RecordingCacheBackend.exists_error = exists_error
    RecordingCacheBackend.load_error = load_error
    RecordingCacheBackend.save_error = save_error
    RecordingCacheBackend.exists_calls = 0
    RecordingCacheBackend.load_calls = 0
    RecordingCacheBackend.save_calls = 0
    return cast(type[TargetCacheBackendType], RecordingCacheBackend)


class TestTarget:
    def test_init(self):
        with pytest.raises(ValidationError) as exc_info:
            Target.model_validate(
                {
                    "name": "abc:test",
                    "description": "abc abc",
                    "dependencies": [
                        {
                            "type": "unknown",
                        },
                    ],
                    "outputs": {
                        "paths": [],
                    },
                    "operations": {
                        "build": {
                            "command": "",
                        },
                    },
                }
            )
        errors = exc_info.value.errors()
        assert len(errors) == 1
        assert errors[0]["type"] == "union_tag_invalid"

    def test_cache_path(self, mock_test_spec: mock.Mock):
        assert mock_test_spec.targets["quack:test"].cache_path.startswith("quack:test/")

    def test_cache_archive_filename(self, mock_test_spec: mock.Mock):
        assert mock_test_spec.targets["quack:test"].cache_archive_filename == "quack:test.tar.zst"

    def test_execute_deps_only(self, mock_test_spec: mock.Mock):
        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        cache_backend = reset_recording_cache_backend()

        # 当 mode=TargetExecutionMode.DEPS_ONLY 仅构建依赖项
        target.execute(
            config,
            mock_test_spec.app_name,
            cache_backend,
            mode=TargetExecutionMode.DEPS_ONLY,
        )

        assert RecordingCacheBackend.exists_calls == 0
        assert RecordingCacheBackend.load_calls == 0
        assert RecordingCacheBackend.save_calls == 0

    def test_execute_cache_hit(self, mock_test_spec: mock.Mock):
        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        cache_backend = reset_recording_cache_backend(exists_result=True)

        # 当缓存命中时，直接加载缓存
        target.execute(config, mock_test_spec.app_name, cache_backend)
        assert RecordingCacheBackend.load_calls == 1

    def test_execute_rebuilds_after_transient_cache_hit_failure(self, mock_test_spec: mock.Mock):
        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        cache_backend = reset_recording_cache_backend(
            exists_error=CloudStorageTransientError(
                "检查文件是否存在失败",
                "Could not connect to the endpoint URL",
            )
        )

        with mock.patch("quack.models.command.Command.execute") as mock_build:
            target.execute(config, mock_test_spec.app_name, cache_backend)

        mock_build.assert_called_once()
        assert RecordingCacheBackend.load_calls == 0
        assert RecordingCacheBackend.save_calls == 1

    def test_execute_rebuilds_after_transient_cache_load_failure(self, mock_test_spec: mock.Mock):
        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        cache_backend = reset_recording_cache_backend(
            exists_result=True,
            load_error=CloudStorageTransientError(
                "下载文件失败",
                "IncompleteBody",
                code="IncompleteBody",
            ),
        )

        with mock.patch("quack.models.command.Command.execute") as mock_build:
            target.execute(config, mock_test_spec.app_name, cache_backend)

        assert RecordingCacheBackend.load_calls == 1
        mock_build.assert_called_once()
        assert RecordingCacheBackend.save_calls == 1

    def test_execute_rebuilds_after_corrupt_cache_load(self, mock_test_spec: mock.Mock):
        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        cache_backend = reset_recording_cache_backend(
            exists_result=True,
            load_error=CacheCorruptionError("缓存归档解压失败"),
        )

        with mock.patch("quack.models.command.Command.execute") as mock_build:
            target.execute(config, mock_test_spec.app_name, cache_backend)

        assert RecordingCacheBackend.load_calls == 1
        mock_build.assert_called_once()
        assert RecordingCacheBackend.save_calls == 1

    def test_execute_raises_non_transient_cache_load_failure(self, mock_test_spec: mock.Mock):
        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        cache_backend = reset_recording_cache_backend(
            exists_result=True,
            load_error=CloudStorageError(
                "下载文件失败",
                "AccessDenied",
                code="AccessDenied",
            ),
        )

        with mock.patch("quack.models.command.Command.execute") as mock_build, pytest.raises(CloudStorageError):
            target.execute(config, mock_test_spec.app_name, cache_backend)

        mock_build.assert_not_called()
        assert RecordingCacheBackend.save_calls == 0

    def test_execute_ignores_transient_cache_save_failure(self, mock_test_spec: mock.Mock):
        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        cache_backend = reset_recording_cache_backend(
            exists_result=False,
            save_error=CloudStorageTransientError(
                "上传文件失败",
                "IncompleteBody",
                code="IncompleteBody",
            ),
        )

        with mock.patch("quack.models.command.Command.execute") as mock_build:
            target.execute(config, mock_test_spec.app_name, cache_backend)

        mock_build.assert_called_once()
        assert RecordingCacheBackend.save_calls == 1

    def test_execute_raises_non_transient_cache_save_failure(self, mock_test_spec: mock.Mock):
        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        cache_backend = reset_recording_cache_backend(
            exists_result=False,
            save_error=CloudStorageError(
                "上传文件失败",
                "AccessDenied",
                code="AccessDenied",
            ),
        )

        with mock.patch("quack.models.command.Command.execute"), pytest.raises(CloudStorageError):
            target.execute(config, mock_test_spec.app_name, cache_backend)

    def test_execute_load_only(self, mock_test_spec: mock.Mock):
        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        cache_backend = reset_recording_cache_backend(exists_result=False)

        # 当 mode=TargetExecutionMode.LOAD_ONLY 且缓存未命中时，应该退出
        with pytest.raises(SystemExit):
            target.execute(
                config,
                mock_test_spec.app_name,
                cache_backend,
                mode=TargetExecutionMode.LOAD_ONLY,
            )

    def test_execute_cache_only_hit_loads_without_building(self, mock_test_spec: mock.Mock):
        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        cache_backend = reset_recording_cache_backend(exists_result=True)

        with mock.patch("quack.models.command.Command.execute") as mock_build:
            target.execute(config, mock_test_spec.app_name, cache_backend, mode=TargetExecutionMode.CACHE_ONLY)

        mock_build.assert_not_called()
        assert RecordingCacheBackend.load_calls == 1
        assert RecordingCacheBackend.save_calls == 0

    @pytest.mark.parametrize(
        ("exists_result", "exists_error", "load_error"),
        [
            (False, None, None),
            (False, CloudStorageTransientError("检查文件是否存在失败", "Could not connect to the endpoint URL"), None),
            (True, None, CloudStorageTransientError("下载文件失败", "IncompleteBody", code="IncompleteBody")),
            (True, None, CacheCorruptionError("缓存归档解压失败")),
        ],
        ids=["miss", "transient-lookup", "transient-load", "corrupt-load"],
    )
    def test_execute_cache_only_reports_unrestorable_cache_without_building(
        self,
        mock_test_spec: mock.Mock,
        exists_result: bool,
        exists_error: Exception | None,
        load_error: Exception | None,
    ):
        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        cache_backend = reset_recording_cache_backend(
            exists_result=exists_result, exists_error=exists_error, load_error=load_error
        )

        with mock.patch("quack.models.command.Command.execute") as mock_build, pytest.raises(CacheMissError):
            target.execute(config, mock_test_spec.app_name, cache_backend, mode=TargetExecutionMode.CACHE_ONLY)

        mock_build.assert_not_called()
        assert RecordingCacheBackend.save_calls == 0

    def test_execute_cache_only_raises_non_transient_cache_load_failure(self, mock_test_spec: mock.Mock):
        config = Config.model_construct()
        target = mock_test_spec.targets["quack:test"]
        target._checksum_value = ""
        cache_backend = reset_recording_cache_backend(
            exists_result=True,
            load_error=CloudStorageError("下载文件失败", "AccessDenied", code="AccessDenied"),
        )

        with mock.patch("quack.models.command.Command.execute") as mock_build, pytest.raises(CloudStorageError):
            target.execute(config, mock_test_spec.app_name, cache_backend, mode=TargetExecutionMode.CACHE_ONLY)

        mock_build.assert_not_called()

    def test_outputs_inheritance(self, mock_test_spec: mock.Mock):
        """测试 outputs 继承功能"""
        assert "/tmp/quack-output" in mock_test_spec.targets["quack:test:child"].outputs.paths
        assert len(mock_test_spec.targets["quack:test:child"].outputs.paths) == 2

        assert "/tmp/quack-output" not in mock_test_spec.targets["quack:test:child:no-inheritance"].outputs.paths
        assert len(mock_test_spec.targets["quack:test:child:no-inheritance"].outputs.paths) == 1

    def test_global_dependencies(self, mock_test_spec: mock.Mock):
        assert len(mock_test_spec.targets["quack:test"].dependencies) == 2
        assert mock_test_spec.targets["quack:test"].dependencies[0].type == "source"
        assert mock_test_spec.targets["quack:test"].dependencies[1].type == "command"


def build_diamond_spec(tmp_path, monkeypatch, *, failing: str | None = None):
    from quack.spec import Spec

    # Target dependencies resolve through the process-wide spec, which the autouse fixture already claimed.
    monkeypatch.setattr(Spec, "_INSTANCE", None)

    log = tmp_path / "builds.log"

    def target(name: str, deps: list[str]) -> dict:
        exit_code = "exit 1" if name == failing else "true"
        return {
            "name": f"diamond:{name}",
            "description": name,
            "dependencies": [{"type": "target", "name": f"diamond:{dep}"} for dep in deps],
            "outputs": {"paths": []},
            "operations": {
                "build": {"command": f"echo start-{name} >> {log}; sleep 0.2; echo end-{name} >> {log}; {exit_code}"}
            },
        }

    spec = Spec.model_validate(
        {
            "app_name": "quack_test",
            "cwd": str(tmp_path),
            "path": str(tmp_path / "quack.yaml"),
            "targets": [
                target("shared", []),
                target("left", ["shared"]),
                target("right", ["shared"]),
                target("top", ["left", "right"]),
            ],
            "scripts": [],
            "global_dependencies": [],
        }
    )
    spec.post_process()
    for item in spec.targets.values():
        item._checksum_value = item.name
    return spec, log


class TestParallelDependencies:
    def test_shared_dependency_builds_once_and_builds_never_overlap(self, tmp_path, monkeypatch):
        spec, log = build_diamond_spec(tmp_path, monkeypatch)
        cache_backend = reset_recording_cache_backend()

        spec.targets["diamond:top"].execute(Config.model_construct(), spec.app_name, cache_backend)

        events = log.read_text().split()
        assert events.count("start-shared") == 1
        # The build lock serializes commands: every start is immediately followed by its own end.
        assert all(events[i + 1] == "end-" + events[i].removeprefix("start-") for i in range(0, len(events), 2))
        assert events[-2:] == ["start-top", "end-top"]

    def test_dependency_failure_reaches_the_dependent(self, tmp_path, monkeypatch):
        from subprocess import CalledProcessError

        spec, log = build_diamond_spec(tmp_path, monkeypatch, failing="left")
        cache_backend = reset_recording_cache_backend()

        with pytest.raises(CalledProcessError):
            spec.targets["diamond:top"].execute(Config.model_construct(), spec.app_name, cache_backend)
        assert "start-top" not in log.read_text().split()


class ConcurrencyRecordingBackend:
    """Cache backend whose lookups and loads take time, recording how many overlap."""

    NAME: ClassVar[str] = "concurrency"
    misses: ClassVar[set[str]] = set()
    active: ClassVar[int] = 0
    peak: ClassVar[int] = 0
    lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self, _config: Config, _app_name: str) -> None:
        pass

    @classmethod
    def reset(cls, misses: set[str]) -> type[TargetCacheBackendType]:
        cls.misses, cls.active, cls.peak = misses, 0, 0
        return cast(type[TargetCacheBackendType], cls)

    @classmethod
    def _io(cls) -> None:
        with cls.lock:
            cls.active += 1
            cls.peak = max(cls.peak, cls.active)
        time.sleep(0.1)
        with cls.lock:
            cls.active -= 1

    def exists(self, target: Target) -> bool:
        type(self)._io()
        return target.name not in type(self).misses

    def load(self, _target: Target) -> None:
        type(self)._io()

    def save(self, _target: Target) -> None:
        pass


def build_fan_spec(tmp_path, monkeypatch, *, leaves: int, outputs=None):
    from quack.spec import Spec

    monkeypatch.setattr(Spec, "_INSTANCE", None)
    log = tmp_path / "builds.log"
    names = [f"leaf{index}" for index in range(leaves)]

    def target(name: str, deps: list[str]) -> dict:
        return {
            "name": f"fan:{name}",
            "description": name,
            "dependencies": [{"type": "target", "name": f"fan:{dep}"} for dep in deps],
            "outputs": {"paths": (outputs or {}).get(name, [])},
            "operations": {"build": {"command": f"echo start-{name} >> {log}; sleep 0.3; echo end-{name} >> {log}"}},
        }

    spec = Spec.model_validate(
        {
            "app_name": "quack_test",
            "cwd": str(tmp_path),
            "path": str(tmp_path / "quack.yaml"),
            "targets": [target(name, []) for name in names] + [target("top", names)],
            "scripts": [],
            "global_dependencies": [],
        }
    )
    spec.post_process()
    for item in spec.targets.values():
        item._checksum_value = item.name
    return spec, log


class TestConcurrencyLimits:
    def test_cache_io_runs_concurrently_within_the_job_budget(self, tmp_path, monkeypatch):
        spec, _ = build_fan_spec(tmp_path, monkeypatch, leaves=6)
        backend = ConcurrencyRecordingBackend.reset({"fan:top"})

        spec.targets["fan:top"].execute(Config.model_construct(jobs=2), spec.app_name, backend)

        assert ConcurrencyRecordingBackend.peak == 2

    def test_cache_restores_never_overlap_builds(self, tmp_path, monkeypatch):
        """A restore writes into the workspace, so it waits for any running build, as sequential execution did."""
        from quack.services.workspace import WORKSPACE

        spec, _ = build_fan_spec(tmp_path, monkeypatch, leaves=3)
        build_log = tmp_path / "timed-builds.log"
        # leaf0 builds for 0.5s while leaf1 and leaf2 restore from the cache.
        leaf0 = spec.targets["fan:leaf0"]
        leaf0.operations.build.command = (
            f'python3 -c "import time; print(time.time())" >> {build_log}; sleep 0.5; '
            f'python3 -c "import time; print(time.time())" >> {build_log}'
        )
        backend = ConcurrencyRecordingBackend.reset({"fan:top", "fan:leaf0"})
        restore_times = []

        def load(_self, _target):
            # Arrive while leaf0 is building, then extract under the workspace lock as the real local backend does.
            time.sleep(0.25)
            with WORKSPACE.write():
                restore_times.append(time.time())

        monkeypatch.setattr(ConcurrencyRecordingBackend, "load", load)
        spec.targets["fan:top"].execute(Config.model_construct(jobs=8), spec.app_name, backend)

        build_start, build_end = map(float, build_log.read_text().split())
        assert len(restore_times) == 2
        assert all(not build_start < moment < build_end for moment in restore_times)


def build_parallel_spec(tmp_path, monkeypatch, leaves: dict[str, str]):
    """A top target over leaves whose builds log start/end events; `leaves` maps each leaf to its build body."""
    from quack.spec import Spec

    monkeypatch.setattr(Spec, "_INSTANCE", None)
    log = tmp_path / "builds.log"

    def leaf(name: str, body: str, exclusive: bool) -> dict:
        return {
            "name": f"par:{name}",
            "description": name,
            "exclusive": exclusive,
            "outputs": {"paths": []},
            "operations": {"build": {"command": f"echo start-{name} >> {log}; {body}; echo end-{name} >> {log}"}},
        }

    targets = [leaf(name, body, exclusive=not name.startswith("shared")) for name, body in leaves.items()]
    targets.append(
        {
            "name": "par:top",
            "description": "top",
            "dependencies": [{"type": "target", "name": f"par:{name}"} for name in leaves],
            "outputs": {"paths": []},
            "operations": {"build": {"command": "true"}},
        }
    )
    spec = Spec.model_validate(
        {
            "app_name": "quack_test",
            "cwd": str(tmp_path),
            "path": str(tmp_path / "quack.yaml"),
            "targets": targets,
            "scripts": [],
            "global_dependencies": [],
        }
    )
    spec.post_process()
    for item in spec.targets.values():
        item._checksum_value = item.name
    return spec, log


def barrier(directory, name: str, parties: int) -> str:
    """Shell that waits until `parties` builds have arrived and fails after 10 seconds if they never run together."""
    arrived = f"$(ls {directory} | grep -c arrived-)"
    return (
        f"touch {directory}/arrived-{name}; "
        f"for i in $(seq 1 200); do [ {arrived} -ge {parties} ] && break; sleep 0.05; done; "
        f"[ {arrived} -ge {parties} ]"
    )


def max_overlap(events: list[str]) -> int:
    running = peak = 0
    for event in events:
        running += 1 if event.startswith("start-") else -1
        peak = max(peak, running)
    return peak


class TestNonExclusiveBuilds:
    def test_non_exclusive_builds_run_together(self, tmp_path, monkeypatch):
        gate = tmp_path / "gate"
        gate.mkdir()
        leaves = {f"shared{index}": barrier(gate, f"shared{index}", 3) for index in range(3)}
        spec, log = build_parallel_spec(tmp_path, monkeypatch, leaves)

        spec.targets["par:top"].execute(Config.model_construct(jobs=8), spec.app_name, reset_recording_cache_backend())

        assert max_overlap(log.read_text().split()) == 3

    def test_non_exclusive_builds_stay_within_the_job_budget(self, tmp_path, monkeypatch):
        gate = tmp_path / "gate"
        gate.mkdir()
        # The first two builds wait for each other; the budget keeps the others from joining them.
        leaves = {f"shared{index}": barrier(gate, f"shared{index}", 2) for index in range(4)}
        spec, log = build_parallel_spec(tmp_path, monkeypatch, leaves)

        spec.targets["par:top"].execute(Config.model_construct(jobs=2), spec.app_name, reset_recording_cache_backend())

        assert max_overlap(log.read_text().split()) == 2

    def test_an_exclusive_build_runs_alone(self, tmp_path, monkeypatch):
        leaves = {"shared0": "sleep 0.2", "shared1": "sleep 0.2", "exclusive": "sleep 0.2"}
        spec, log = build_parallel_spec(tmp_path, monkeypatch, leaves)

        spec.targets["par:top"].execute(Config.model_construct(jobs=8), spec.app_name, reset_recording_cache_backend())

        events = log.read_text().split()
        start = events.index("start-exclusive")
        assert events[start + 1] == "end-exclusive"


class TestFailFast:
    def test_a_failure_stops_siblings_from_starting_new_builds(self, tmp_path, monkeypatch):
        from subprocess import CalledProcessError

        from quack.spec import Spec

        monkeypatch.setattr(Spec, "_INSTANCE", None)
        log = tmp_path / "builds.log"

        def target(name, deps, command):
            return {
                "name": f"x:{name}",
                "description": name,
                "dependencies": [{"type": "target", "name": f"x:{dep}"} for dep in deps],
                "outputs": {"paths": []},
                "operations": {"build": {"command": f"echo {name} >> {log}; {command}"}},
            }

        spec = Spec.model_validate(
            {
                "app_name": "t",
                "cwd": str(tmp_path),
                "path": str(tmp_path / "quack.yaml"),
                "targets": [
                    target("fail", [], "exit 3"),
                    target("b", [], "sleep 0.2"),
                    target("c", [], "sleep 0.2"),
                    target("d", ["c"], "sleep 0.2"),
                    target("top", ["fail", "b", "d"], "true"),
                ],
                "scripts": [],
                "global_dependencies": [],
            }
        )
        spec.post_process()
        for item in spec.targets.values():
            item._checksum_value = item.name

        with pytest.raises(CalledProcessError):
            spec.targets["x:top"].execute(Config.model_construct(jobs=8), "t", reset_recording_cache_backend())

        builds = log.read_text().split()
        # Builds run one at a time; once "fail" fails, nothing else starts and "top" never builds.
        assert builds[-1] == "fail"
        assert "top" not in builds
