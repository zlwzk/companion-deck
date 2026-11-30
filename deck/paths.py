"""打包后的资源路径解析（PyInstaller 单文件 exe 兼容）。"""

from __future__ import annotations

import sys
from pathlib import Path


def resource_root() -> Path:
    """返回资源根目录。

    开发环境：项目根目录（含 deck/ 与 assets/）；
    PyInstaller 单文件：解压临时目录 ``sys._MEIPASS``。
    """
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def web_dir() -> Path:
    return resource_root() / "deck" / "web"


def assets_dir() -> Path:
    return resource_root() / "assets"


def config_file() -> Path:
    """配置文件路径：exe 旁持久化；开发环境为项目根目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / "config.json"
    return Path(__file__).resolve().parent.parent / "config.json"
