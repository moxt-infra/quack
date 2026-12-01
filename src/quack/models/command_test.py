#!/usr/bin/env python3

import contextlib
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from quack.models.command import Command


class TestCommand:
    @patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=True)
    def test_command_init(self):
        base_path = Path("/base")

        # 测试基本初始化
        command = Command(
            command="echo test",
            base_path=base_path,
            path=Path("tmp"),
            variables={"TEST": "value"},
        )
        assert command.command == "echo test"
        assert command.path == Path("tmp")
        assert command.cwd == base_path.joinpath("tmp").resolve()
        assert command.variables["TEST"] == "value"
        assert command.variables["PATH"] == "/usr/bin:/bin"

        # 测试默认值
        command = Command(command="echo test", base_path=base_path)
        assert command.path == Path()
        assert command.variables["PATH"] == "/usr/bin:/bin"

        # 测试使用字符串初始化
        command = Command.model_validate("echo test")
        assert command.command == "echo test"
        assert command.base_path == Path()
        assert command.variables["PATH"] == "/usr/bin:/bin"

        # 测试使用字典初始化
        command = Command.model_validate({"command": "echo test"})
        assert command.command == "echo test"
        assert command.base_path == Path()
        assert command.variables["PATH"] == "/usr/bin:/bin"

    @patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=True)
    @patch("subprocess.Popen")
    def test_command_execute_success(self, mock_popen):
        # 模拟进程执行成功
        mock_process = MagicMock()
        mock_process.wait.return_value = 0
        mock_popen.return_value = mock_process

        # 测试不带参数的执行
        command = Command(
            command="echo hello",
            path=Path("tmp"),
            variables={"TEST": "value"},
            base_path=Path("/base"),
        )
        command.execute()

        # 验证 Popen 调用
        expected_env = {
            "PATH": "/usr/bin:/bin",
            "TEST": "value",
        }
        mock_popen.assert_called_once_with(
            "echo hello",
            shell=True,
            cwd=command.cwd,
            env=expected_env,
            start_new_session=True,
            stdout=None,
            stderr=None,
        )
        assert command._process == mock_process

        # 重置 mock
        mock_popen.reset_mock()

        # 测试带参数的执行
        command.execute(["world", "--flag"])
        mock_popen.assert_called_once_with(
            "echo hello world --flag",
            shell=True,
            cwd=Path("/base") / "tmp",
            env=expected_env,
            start_new_session=True,
            stdout=None,
            stderr=None,
        )

    @patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=True)
    @patch("subprocess.Popen")
    def test_command_execute_failure(self, mock_popen):
        # 模拟进程执行失败
        mock_process = MagicMock()
        mock_process.wait.return_value = 1
        mock_popen.return_value = mock_process

        command = Command(command="false", base_path=Path("/base"))
        with pytest.raises(subprocess.CalledProcessError) as exc_info:
            command.execute()
        assert exc_info.value.returncode == 1

    @patch("os.killpg")
    def test_command_terminate_and_kill_signal_the_recorded_group(self, mock_killpg):
        command = Command(command="sleep 100", base_path=Path("/base"))
        # Recorded at spawn, so the group is still reachable after its shell has exited and been reaped.
        command._process_group = 12345
        command.terminate()
        command.kill()

        assert mock_killpg.call_args_list == [((12345, signal.SIGTERM),), ((12345, signal.SIGKILL),)]

    @patch("os.killpg")
    def test_command_terminate_no_process(self, mock_killpg):
        command = Command(command="echo test", base_path=Path("/base"))
        command.terminate()  # 不应该抛出异常
        mock_killpg.assert_not_called()

    @patch("os.killpg")
    def test_command_terminate_process_not_found(self, mock_killpg):
        mock_process = MagicMock()
        mock_process.pid = 12345
        mock_killpg.side_effect = ProcessLookupError()

        command = Command(command="echo test", base_path=Path("/base"))
        command._process = mock_process
        command._process_group = 12345
        command.terminate()  # 不应该抛出异常
        mock_killpg.assert_called_once()


class TestLabeledOutput:
    """Commands that run alongside others prefix every output line so concurrent output stays readable."""

    def test_every_line_of_stdout_and_stderr_is_labeled(self, capsysbinary):
        Command(command="echo one; echo two >&2; printf 'three'").execute_labeled("pkg:lint")

        out = capsysbinary.readouterr().out.decode().splitlines()
        assert out == ["[pkg:lint] one", "[pkg:lint] two", "[pkg:lint] three"]

    def test_output_written_right_before_exit_is_kept(self, capsysbinary):
        Command(command="sleep 0.3; printf 'last line'").execute_labeled("late")

        assert capsysbinary.readouterr().out.decode() == "[late] last line\n"

    def test_a_background_child_holding_the_output_does_not_block_the_command(self, capsysbinary, tmp_path):
        pid_file = tmp_path / "child.pid"
        command = Command(command=f"sleep 30 & echo $! > {pid_file}; echo started")
        try:
            started = time.monotonic()
            command.execute_labeled("bg")
            assert time.monotonic() - started < 5
            assert capsysbinary.readouterr().out.decode() == "[bg] started\n"
        finally:
            with contextlib.suppress(ProcessLookupError, FileNotFoundError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)

    def test_a_failing_labeled_command_raises(self, capsysbinary):
        with pytest.raises(subprocess.CalledProcessError):
            Command(command="echo failing; exit 3").execute_labeled("bad")

        assert capsysbinary.readouterr().out.decode() == "[bad] failing\n"

    def test_concurrent_labeled_lines_are_never_split(self, capsysbinary):
        script = "for i in $(seq 1 200); do echo line-$i-abcdefghijklmnopqrstuvwxyz; done"
        threads = [
            threading.Thread(target=Command(command=script).execute_labeled, args=(f"t{index}",)) for index in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        lines = capsysbinary.readouterr().out.decode().splitlines()
        assert len(lines) == 800
        assert all(re.fullmatch(r"\[t\d\] line-\d+-abcdefghijklmnopqrstuvwxyz", line) for line in lines)

    def test_a_broken_output_does_not_change_the_build(self, monkeypatch, tmp_path):
        class Broken:
            def write(self, _data: bytes) -> int:
                raise BrokenPipeError

            def flush(self) -> None:
                raise BrokenPipeError

        class BrokenStdout:
            buffer = Broken()

        monkeypatch.setattr(sys, "stdout", BrokenStdout())
        marker = tmp_path / "done"
        Command(command=f"echo first; seq 1 100000; touch {marker}").execute_labeled("broken")

        assert marker.exists()

    def test_a_relay_failure_stops_the_build(self, monkeypatch):
        from quack.models import command as command_module

        def fail(_self) -> None:
            raise RuntimeError("relay failed")

        monkeypatch.setattr(command_module._LabeledRelay, "run", fail)
        command = Command(command="sleep 30")
        with pytest.raises(RuntimeError, match="relay failed"):
            command.execute_labeled("x")

        assert command._process is not None and command._process.poll() is not None

    def test_output_without_newlines_is_written_in_bounded_pieces(self, capsysbinary):
        Command(command="head -c 200000 /dev/zero | tr '\\\\0' 'a'").execute_labeled("big")

        lines = capsysbinary.readouterr().out.split(b"\n")[:-1]
        assert all(line.startswith(b"[big] ") for line in lines)
        assert sum(len(line) - len(b"[big] ") for line in lines) == 200000
        assert max(len(line) for line in lines) <= len(b"[big] ") + 64 * 1024 + 65536

    @pytest.mark.parametrize("on_term", ["trap '' TERM", "trap 'seq 1 100000; exit 1' TERM"])
    def test_a_relay_failure_stops_a_build_that_resists_termination(self, monkeypatch, on_term):
        from quack.models import command as command_module
        from quack.services import shutdown

        def fail(_self) -> None:
            raise RuntimeError("relay failed")

        monkeypatch.setattr(command_module._LabeledRelay, "run", fail)
        monkeypatch.setattr(shutdown, "grace_seconds", lambda: 0.5)
        command = Command(command=f"{on_term}; while :; do sleep 0.05; done")
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="relay failed"):
            command.execute_labeled("stubborn")

        assert time.monotonic() - started < 5
        assert command._process is not None and command._process.poll() is not None

    def test_labeled_output_is_written_to_the_stdout_descriptor(self, capfdbinary):
        Command(command="echo one; printf 'two'").execute_labeled("fd")

        assert capfdbinary.readouterr().out.decode().splitlines() == ["[fd] one", "[fd] two"]
