"""启动入口：默认全静默（无控制台窗口，托盘驻留 + 自动打开网页控制台）。

启动信息（通道地址 / 二维码 / 口令 / USB 状态）不再打印终端横幅，
全部通过网页「连接中心」展示（GET /api/connection）。
排错日志写入 exe 旁 logs/companiondeck.log；--console 可切回终端调试模式。
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import socket
import sys
import threading
import urllib.request
import webbrowser
from pathlib import Path
from typing import Optional

import uvicorn

from deck import __app_name__, __version__
from deck.autostart import disable as disable_autostart
from deck.autostart import enable as enable_autostart
from deck.autostart import is_enabled as autostart_enabled
from deck.config import CONFIG_PATH, load as load_config
from deck.paths import config_file
from deck.server import ServerApp
from deck.tray import is_supported as tray_supported

logger = logging.getLogger("companiondeck")


def _setup_logging(console: bool) -> None:
    """console 模式输出终端；静默模式写滚动文件日志（无窗口 exe 的 stdout 为 None）。"""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    handler: logging.Handler
    if console and sys.stdout is not None:
        handler = logging.StreamHandler(sys.stdout)
    else:
        try:
            log_dir = config_file().parent / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            handler = logging.handlers.RotatingFileHandler(
                log_dir / "companiondeck.log",
                maxBytes=1_000_000, backupCount=1, encoding="utf-8",
            )
        except OSError:
            handler = logging.NullHandler()
        # 原生崩溃（COM/驱动层访问违例）不会留 Python 异常，用 faulthandler 落盘备查
        try:
            import faulthandler

            global _crash_file
            _crash_file = open(log_dir / "crash.log", "a", encoding="utf-8")
            faulthandler.enable(file=_crash_file)
        except Exception:  # noqa: BLE001
            pass
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(handler)


_crash_file = None  # 保持 faulthandler 目标文件句柄存活


def _port_in_use(port: int) -> bool:
    """用连接探测端口占用。

    不能用 bind 探测：Windows 下若已有监听 socket 设置了 SO_REUSEADDR，
    新 socket bind 同端口也会成功，导致误判空闲、双实例抢端口。
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.5):
            return True
    except OSError:
        return False


def _is_own_instance(port: int) -> bool:
    """探测占用端口的是否为本软件旧实例（单实例保护）。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=2) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
        return data.get("app") == "CompanionDeck"
    except Exception:  # noqa: BLE001
        return False


def _alert(title: str, msg: str) -> None:
    """无窗口模式下的错误提示：系统对话框（仅端口冲突等启动失败场景）。"""
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, msg, title, 0x10)  # MB_ICONERROR
            return
        except Exception:  # noqa: BLE001
            pass
    logger.error("%s: %s", title, msg)


def _make_listen_socket(ipv4_host: str, port: int) -> tuple[socket.socket, str]:
    """优先创建 IPv6 双栈监听 socket；失败回退 IPv4。

    Windows 下不设 SO_REUSEADDR：该选项在 Windows 语义中允许其他进程
    抢占绑定同端口，会破坏单实例保护（POSIX 语义无此问题，保留以便快速重启）。
    """
    reuse = os.name != "nt"
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)  # 双栈
        if reuse:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("::", port))
        return s, "dual-stack"
    except OSError:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if reuse:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((ipv4_host, port))
        return s, "ipv4"


def main() -> None:
    parser = argparse.ArgumentParser(prog="deck", description=f"{__app_name__} 伴侣操控台")
    parser.add_argument("--port", type=int, default=None, help="监听端口（默认取配置）")
    parser.add_argument("--host", type=str, default=None, help="IPv4 回退监听地址（默认 0.0.0.0）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不打开浏览器")
    parser.add_argument("--no-tray", action="store_true", help="不创建系统托盘图标")
    parser.add_argument("--usb", action="store_true",
                        help="加强 USB 直连自动桥接的重试次数（手机访问 http://127.0.0.1:端口）")
    parser.add_argument("--no-wizard", action="store_true",
                        help="兼容参数：交互向导已移除，启动一律自动检测")
    parser.add_argument("--console", action="store_true",
                        help="终端调试模式：日志输出到终端而非文件")
    parser.add_argument("--autostart", choices=["on", "off", "status"], default=None,
                        help="管理开机自启：on=启用 / off=禁用 / status=查询")
    parser.add_argument("--cwd", type=str, default=None, help="开机自启时的工作目录（仅与 autostart on 配合使用）")
    parser.add_argument("--config", type=str, default=None, help="指定配置文件路径（默认项目根目录 config.json）")
    args = parser.parse_args()

    _setup_logging(console=args.console)

    # ---------- 开机自启子命令 ----------
    if args.autostart:
        from deck import autostart
        if args.autostart == "status":
            logger.info("开机自启：%s", "已启用" if autostart.is_enabled() else "未启用")
        elif args.autostart == "on":
            ok = autostart.enable(cwd=args.cwd, config_path=args.config)
            logger.info("启用开机自启：%s", "成功" if ok else "失败")
        else:
            ok = autostart.disable()
            logger.info("禁用开机自启：%s", "成功" if ok else "失败")
        if args.autostart != "status":
            return
        if args.autostart == "status" and not autostart_enabled():
            return

    cfg = load_config(args.config)
    if args.port:
        cfg["server"]["port"] = args.port
    if args.host:
        cfg["server"]["host"] = args.host

    host = cfg["server"]["host"]
    port = int(cfg["server"]["port"])

    # ---------- 单实例保护 ----------
    if _port_in_use(port):
        if _is_own_instance(port):
            logger.info("已有实例在端口 %s 运行，直接打开控制台", port)
            if not args.no_browser:
                webbrowser.open(f"http://127.0.0.1:{port}")
            return
        _alert(
            f"{__app_name__} 启动失败",
            f"端口 {port} 已被其他程序占用。\n可在 config.json 修改 server.port，"
            f"或用 --port 8391 临时换端口启动。",
        )
        raise SystemExit(1)

    config_path = Path(args.config) if args.config else CONFIG_PATH
    server_app = ServerApp(cfg, config_path=config_path)
    app = server_app.app

    # ---------- USB 直连：后台自动桥接（结果在网页连接中心展示） ----------
    def _auto_bridge() -> None:
        from deck import adb

        server_app.usb_status["attempted"] = True
        if not adb.adb_path():
            server_app.usb_status["msg"] = "未找到 adb（不影响 Wi-Fi/热点连接）"
            return
        attempts = 5 if args.usb else 3
        ok, msg = adb.reverse_with_retry(port, attempts=attempts, delay=1.5)
        server_app.usb_status.update({"ok": ok, "msg": msg})
        logger.info("USB 直连自动桥接：%s（%s）", "成功" if ok else "未成功", msg)

    threading.Thread(target=_auto_bridge, name="usb-bridge", daemon=True).start()

    # ---------- 启动信息（写日志；网页连接中心为准） ----------
    info = server_app._connection_info()
    logger.info("%s v%s 启动，端口 %s", __app_name__, __version__, port)
    for ch in info["channels"]:
        logger.info("通道 %s: %s（%s）", ch["channel"], ch["url"], ch["hint"])
    if info["token"]:
        logger.info("访问口令已启用（见网页连接中心）")

    # ---------- 系统托盘（无窗口模式的主要交互入口） ----------
    if tray_supported() and not args.no_tray:
        try:
            from deck.tray import TrayIcon
            from deck.paths import assets_dir

            icon_path = None
            assets = str(assets_dir())
            if os.path.isdir(assets):
                for name in ("icon.ico", "icon.png"):
                    p = os.path.join(assets, name)
                    if os.path.exists(p):
                        icon_path = p
                        break
            tray = TrayIcon(
                title=f"{__app_name__} v{__version__}",
                url=f"http://127.0.0.1:{port}",
                icon_path=icon_path,
                on_quit=lambda: os._exit(0),
                copy_text=info.get("qr_url") or f"http://127.0.0.1:{port}",
            )
            tray.start()
        except Exception:  # noqa: BLE001 托盘失败不影响主流程
            logger.exception("托盘创建失败")

    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()

    try:
        listen_sock, _ = _make_listen_socket(host, port)
    except OSError as e:
        _alert(f"{__app_name__} 启动失败", f"无法监听端口 {port}：{e}")
        raise SystemExit(1)
    server_app.start_ptt_monitor()  # PTT 自动按键监控（enabled=false 时线程空转，无开销）
    # 预热音频端点枚举（本机虚拟声卡驱动下首次枚举可达数秒），避免首个 state 请求阻塞
    from deck import audio_meter

    threading.Thread(target=audio_meter.list_devices, name="audio-warmup", daemon=True).start()
    config = uvicorn.Config(
        app,
        log_level="warning",
        log_config=None,  # 无窗口 exe 的 stderr 为 None，禁用 uvicorn 默认终端日志
        ws_ping_interval=15.0,
        ws_ping_timeout=20.0,
    )
    server = uvicorn.Server(config)
    try:
        server.run(sockets=[listen_sock])
    except Exception:  # noqa: BLE001 无窗口模式下异常必须落日志，否则静默消失
        logger.exception("服务主循环异常退出")
        raise


if __name__ == "__main__":
    main()
