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
