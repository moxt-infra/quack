#!/usr/bin/env python3

import unittest
from unittest.mock import Mock, patch

import pytest

from quack.models.command import Command
from quack.services.command_manager import CommandManager


class CommandManagerTest(unittest.TestCase):
    def setUp(self):
        # 每个测试前重置单例
        CommandManager._instance = None
        self.manager = CommandManager.get()

    def test_singleton(self):
        """测试 CommandManager 的单例模式"""
        # 直接实例化应该抛出异常
        with self.assertRaises(RuntimeError):
            CommandManager()

        # 通过 get() 获取的实例应该是同一个
        manager1 = CommandManager.get()
        manager2 = CommandManager.get()
        self.assertIs(manager1, manager2)

    def test_register_and_unregister(self):
        """测试命令的注册和取消注册"""
        command = Mock(spec=Command)

        # 测试注册
        self.manager.register(command)
        self.assertIn(command, self.manager._active_commands)
        self.assertEqual(len(self.manager._active_commands), 1)

        # 测试取消注册
        self.manager.unregister(command)
        self.assertNotIn(command, self.manager._active_commands)
        self.assertEqual(len(self.manager._active_commands), 0)

        # 测试取消注册不存在的命令
        self.manager.unregister(command)  # 不应该抛出异常
        self.assertEqual(len(self.manager._active_commands), 0)

    def test_terminate_all(self):
        """测试终止所有命令"""
        # 创建多个mock命令
        commands = [Mock(spec=Command) for _ in range(3)]
        for cmd in commands:
            self.manager.register(cmd)

        # 测试正常终止
        self.manager.terminate_all()
        for cmd in commands:
            cmd.terminate.assert_called_once()
        # Commands stay registered so a second signal can still force-stop them.
        self.assertEqual(self.manager._active_commands, commands)

    def test_terminate_all_with_errors(self):
        """测试终止命令时出现错误的情况"""
        # 创建一个正常命令和一个会抛出异常的命令
        normal_cmd = Mock(spec=Command)
        error_cmd = Mock(spec=Command)
        error_cmd.terminate.side_effect = Exception("Mock error")

        self.manager.register(normal_cmd)
        self.manager.register(error_cmd)

        # 即使有命令终止失败，也应该继续终止其他命令
        with patch("loguru.logger.error") as mock_logger:
            self.manager.terminate_all()

            # 验证日志记录
            mock_logger.assert_called_once()
            self.assertIn("Mock error", mock_logger.call_args[0][0])

        # 验证所有命令都被尝试终止
        normal_cmd.terminate.assert_called_once()
        error_cmd.terminate.assert_called_once()

        # 命令保持登记，第二次信号仍可强制结束它们
        self.assertEqual(len(self.manager._active_commands), 2)


if __name__ == "__main__":
    unittest.main()


def test_concurrent_registration_keeps_one_instance_and_a_consistent_list():
    import threading
    from unittest.mock import Mock

    from quack.models.command import Command
    from quack.services.command_manager import CommandManager

    CommandManager._instance = None
    instances, commands = [], [Mock(spec=Command) for _ in range(200)]
    barrier = threading.Barrier(20)

    def worker(chunk):
        barrier.wait()
        manager = CommandManager.get()
        instances.append(manager)
        for command in chunk:
            manager.register(command)
            manager.unregister(command)

    threads = [threading.Thread(target=worker, args=(commands[i::20],)) for i in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len({id(instance) for instance in instances}) == 1
    assert CommandManager.get()._active_commands == []


def test_commands_are_refused_once_termination_begins():
    from unittest.mock import Mock

    import pytest

    from quack.exceptions import CommandTerminatedError
    from quack.models.command import Command
    from quack.services.command_manager import CommandManager

    CommandManager._instance = None
    manager = CommandManager.get()
    started = Mock(spec=Command)
    manager.start(started, Mock())

    manager.terminate_all()

    started.terminate.assert_called_once()
    spawn = Mock()
    with pytest.raises(CommandTerminatedError):
        manager.start(Mock(spec=Command), spawn)
    spawn.assert_not_called()
    assert manager.terminating
    CommandManager._instance = None


def test_commands_stay_registered_once_terminating_so_shutdown_can_reap_their_groups():
    CommandManager._instance = None
    manager = CommandManager.get()
    command = Mock(spec=Command)
    manager.register(command)

    manager._terminating = True
    manager.unregister(command)

    assert manager.terminate_all() == [command]
    command.terminate.assert_called_once()
    CommandManager._instance = None


def test_a_second_termination_request_force_stops_commands():
    CommandManager._instance = None
    manager = CommandManager.get()
    command = Mock(spec=Command)
    manager.register(command)

    for _ in range(2):
        with pytest.raises(SystemExit):
            manager.request_termination(130)

    command.terminate.assert_called_once()
    command.kill.assert_called_once()
    CommandManager._instance = None
