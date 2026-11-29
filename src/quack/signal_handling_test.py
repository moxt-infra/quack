import json
import os
import subprocess
import sys
import textwrap
import threading
import time
import uuid

import pytest

from quack.services.command_manager import CommandManager


@pytest.fixture
def fresh_manager():
    CommandManager._instance = None
    yield CommandManager.get()
    CommandManager._instance = None


def test_termination_takes_no_lock(fresh_manager):
    """The signal handler interrupts the main thread wherever it is, including while it holds the manager's lock."""
    outcome = []

    def terminate():
        try:
            fresh_manager.request_termination(130)
        except SystemExit as error:
            outcome.append(error.code)

    with fresh_manager._lock:
        thread = threading.Thread(target=terminate)
        thread.start()
        thread.join(timeout=2)

    assert outcome == [130]
    assert fresh_manager.terminating


def run_script(tmp_path, body: str, timeout: float = 20) -> tuple[subprocess.CompletedProcess[str], float]:
    script = tmp_path / "scenario.py"
    script.write_text(textwrap.dedent(body))
    start = time.monotonic()
    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path)], capture_output=True, text=True, timeout=timeout
    )
    return result, time.monotonic() - start


def leftover(marker: str) -> str:
    return subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout


def test_signal_while_the_main_thread_spawns_a_command_exits_and_stops_it(tmp_path):
    marker = f"30.{uuid.uuid4().int % 10**8}"
    result, elapsed = run_script(
        tmp_path,
        f"""
        import os, signal, subprocess
        from quack.__main__ import _signal_handler
        from quack.models.command import Command

        signal.signal(signal.SIGINT, _signal_handler)
        real_popen = subprocess.Popen

        class SignalDuringSpawn(real_popen):
            def __init__(self, *args, **kwargs):
                os.kill(os.getpid(), signal.SIGINT)
                for _ in range(1000):
                    pass
                super().__init__(*args, **kwargs)

        subprocess.Popen = SignalDuringSpawn
        Command(command="sleep {marker}").execute()
        """,
    )
    time.sleep(0.5)

    assert result.returncode == 130, result.stderr
    assert elapsed < 10
    assert leftover(f"sleep {marker}") == ""


def test_signal_during_a_slow_cache_load_exits_without_waiting_for_it(tmp_path):
    result, elapsed = run_script(
        tmp_path,
        """
        import os, signal, sys, threading, time
        from pathlib import Path
        from quack.__main__ import _signal_handler
        from quack.config import Config
        from quack.spec import Spec

        signal.signal(signal.SIGINT, _signal_handler)
        tmp = Path(sys.argv[1])

        class SlowBackend:
            NAME = "slow"
            def __init__(self, config, app_name): pass
            def exists(self, target): return target.name != "x:top"
            def load(self, target): time.sleep(30)
            def save(self, target): pass

        def target(name, deps):
            return {"name": f"x:{name}", "description": name,
                    "dependencies": [{"type": "target", "name": f"x:{dep}"} for dep in deps],
                    "outputs": {"paths": []}, "operations": {"build": {"command": "true"}}}

        spec = Spec.model_validate({"app_name": "t", "cwd": str(tmp), "path": str(tmp / "quack.yaml"),
            "targets": [target("a", []), target("b", []), target("top", ["a", "b"])],
            "scripts": [], "global_dependencies": []})
        spec.post_process()
        for item in spec.targets.values():
            item._checksum_value = "0" * 64
        threading.Timer(0.5, lambda: os.kill(os.getpid(), signal.SIGINT)).start()
        spec.targets["x:top"].execute(Config.model_construct(jobs=8), "t", SlowBackend)
        """,
    )

    assert result.returncode == 130, result.stderr
    assert elapsed < 10


def run_quack(
    tmp_path, targets: list[dict], prelude: str, timeout: float = 30
) -> tuple[subprocess.CompletedProcess[str], float]:
    """Run the real CLI entry point on a spec, after `prelude` patches the process to stage a race."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # The root spec is recognised by its first line; JSON is valid YAML for the rest.
    (workspace / "quack.yaml").write_text(f"app_name: t\ntargets: {json.dumps(targets)}\n")
    script = tmp_path / "scenario.py"
    script.write_text(
        textwrap.dedent(prelude)
        + "\nimport sys\nfrom quack.__main__ import main\nsys.argv = ['quack', 't:top']\nmain()\n"
    )
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "QUACK_CACHE": "false",
    }
    env.pop("QUACK_CONFIG_FILE", None)
    start = time.monotonic()
    result = subprocess.run(
        [sys.executable, str(script)], cwd=workspace, env=env, capture_output=True, text=True, timeout=timeout
    )
    return result, time.monotonic() - start


def target(name: str, command: str, deps: tuple[str, ...] = (), outputs: tuple[str, ...] = ()) -> dict:
    return {
        "name": f"t:{name}",
        "description": name,
        "dependencies": [{"type": "target", "name": f"t:{dep}"} for dep in deps],
        "outputs": {"paths": list(outputs)},
        "operations": {"build": {"command": command}},
    }


@pytest.fixture
def marker():
    """A unique `sleep` duration that identifies a test's processes, killed afterwards even if the test fails."""
    value = f"31.{uuid.uuid4().int % 10**8}"
    yield value
    subprocess.run(["pkill", "-KILL", "-f", f"sleep {value}"], check=False)


# A child that ignores SIGTERM (as tsgo does) in a command whose shell does not; the command signals Quack once the
# child is ready, so the signal never arrives before Quack installs its handlers.
def stubborn_child(marker: str, signal_quack: str) -> str:
    return (
        f"(trap '' TERM; touch ready; exec sleep {marker}) & "
        f"while [ ! -e ready ]; do sleep 0.01; done; {signal_quack}; wait"
    )


def test_signal_while_a_worker_spawns_a_dependency_stops_it(tmp_path, marker):
    """The signal handler cannot see a command a worker has forked but not registered; shutdown must still stop it."""
    result, elapsed = run_quack(
        tmp_path,
        [target("a", f"sleep {marker}"), target("top", "true", deps=("a",))],
        """
        import os, signal, subprocess, time
        real_popen = subprocess.Popen

        class SignalAfterFork(real_popen):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                # The child exists; the worker yields the GIL before registering it, as Popen's own pipe read can.
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(1)

        subprocess.Popen = SignalAfterFork
        """,
    )
    time.sleep(0.5)

    assert result.returncode == 130, result.stderr
    assert elapsed < 10
    assert leftover(f"sleep {marker}") == ""


RESTORING_BACKEND = """
import os, signal, time
from pathlib import Path
from quack import cache
from quack.services.workspace import WORKSPACE

signalled = []

def restore(path):
    with WORKSPACE.write():
        Path(path).mkdir()
        Path(path, "part1").write_text("1")
        if not signalled:
            signalled.append(True)
            os.kill(os.getpid(), signal.SIGINT)
        time.sleep(1)
        Path(path, "part2").write_text("2")

class RestoringBackend:
    NAME = "restoring"
    def __init__(self, config, app_name): pass
    def exists(self, target): return target.name in CACHED
    def load(self, target): restore(next(iter(target.outputs.paths)))
    def save(self, target): pass

cache.TargetCacheBackendTypeMap["false"] = RestoringBackend
"""


def test_signal_during_a_dependency_restore_lets_it_finish_and_starts_no_more(tmp_path):
    """A worker frozen mid-extraction would leave partial outputs and temporary files in the workspace."""
    result, elapsed = run_quack(
        tmp_path,
        [
            target("a", "true", outputs=("a",)),
            target("b", "true", outputs=("b",)),
            target("top", "true", deps=("a", "b")),
        ],
        'CACHED = {"t:a", "t:b"}\n' + RESTORING_BACKEND,
    )

    workspace = tmp_path / "workspace"
    restored = [name for name in ("a", "b") if (workspace / name).exists()]
    assert result.returncode == 130, result.stderr
    assert elapsed < 10
    # The restore in flight completed; the other never started.
    assert len(restored) == 1
    assert sorted(p.name for p in (workspace / restored[0]).iterdir()) == ["part1", "part2"]


def test_signal_during_the_requested_targets_own_restore_lets_it_finish(tmp_path):
    result, elapsed = run_quack(
        tmp_path, [target("top", "true", outputs=("top",))], 'CACHED = {"t:top"}\n' + RESTORING_BACKEND
    )

    assert result.returncode == 130, result.stderr
    assert elapsed < 10
    assert sorted(p.name for p in (tmp_path / "workspace/top").iterdir()) == ["part1", "part2"]


def test_children_that_ignore_sigterm_are_killed_after_the_grace_period(tmp_path, marker):
    result, elapsed = run_quack(
        tmp_path,
        [target("top", stubborn_child(marker, "kill -INT $PPID"))],
        """
        import quack.services.shutdown as shutdown
        shutdown.TERMINATION_GRACE_SECONDS = 1.0
        """,
    )
    time.sleep(0.5)

    assert result.returncode == 130, result.stderr
    assert elapsed < 10
    assert "已发送 SIGKILL" in result.stderr
    # A command stopped by the shutdown is not a build failure.
    assert "执行失败" not in result.stderr
    assert leftover(f"sleep {marker}") == ""


def test_a_nested_quack_stops_its_own_commands_before_the_outer_one_gives_up(tmp_path, marker):
    """The inner Quack starts commands in their own sessions, beyond the outer Quack's process-group kill."""
    result, elapsed = run_quack(
        tmp_path,
        [
            target("inner", stubborn_child(marker, "kill -INT $OUTER_QUACK")),
            target("top", f"OUTER_QUACK=$PPID {sys.executable} -m quack t:inner"),
        ],
        "",
    )
    time.sleep(0.5)

    assert result.returncode == 130, result.stderr
    assert elapsed < 15
    assert leftover(f"sleep {marker}") == ""


def test_a_second_signal_force_stops_commands_at_once(tmp_path, marker):
    # The whole command ignores SIGTERM, so it lives to send the second signal.
    command = "trap '' TERM; " + stubborn_child(marker, "kill -INT $PPID; sleep 0.3; kill -INT $PPID")
    result, elapsed = run_quack(tmp_path, [target("top", command)], "")
    time.sleep(0.5)

    assert result.returncode == 130, result.stderr
    # Well before the 5-second grace period would have ended.
    assert elapsed < 4
    assert leftover(f"sleep {marker}") == ""
