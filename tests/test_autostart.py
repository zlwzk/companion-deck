"""开机自启命令行构造测试。"""

from pathlib import Path

from deck.autostart import _startup_command


def test_startup_command_includes_config_and_cwd():
    cmd = _startup_command(config_path="D:/cfg/config.json", cwd="D:/app")
    assert "--no-wizard" in cmd
    assert "--config" in cmd
    assert str(Path("D:/cfg/config.json")) in cmd
    assert "cd /d" in cmd
    assert str(Path("D:/app")) in cmd


def test_startup_command_defaults():
    cmd = _startup_command()
    assert "--no-wizard" in cmd
