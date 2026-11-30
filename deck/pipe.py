"""Soundpad Remote Control 命名管道客户端。

协议参考 Soundpad 官方实现 SoundpadRemoteControl.java：
- 连接命名管道 \\\\.\\pipe\\sp_remote_control
- 直接写入 UTF-8 命令文本，例如 "DoTogglePause()"
- 读取响应：以 "R-200" 等 HTTP 风格状态码开头，或返回 XML / 数字 / 状态文本

长连接复用：官方实现保持单条管道句柄持续复用；每条命令重连容易在高频调用时
被服务端节流，出现整批响应丢失。本模块同样缓存句柄，出错后断线重连。
使用 ctypes 实现，零第三方依赖。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
import time

PIPE_NAME = r"\\.\pipe\sp_remote_control"

# 串行化对命名管道的访问：轮询与点播并发时命令/响应不再交叉错乱
_PIPE_LOCK = threading.Lock()
_handle: wt.HANDLE | None = None

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = wt.HANDLE(-1).value

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)

_k32.CreateFileW.restype = wt.HANDLE
_k32.CreateFileW.argtypes = [
    wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE,
]
_k32.WriteFile.argtypes = [wt.HANDLE, wt.LPVOID, wt.DWORD, wt.LPDWORD, wt.LPVOID]
_k32.ReadFile.argtypes = [wt.HANDLE, wt.LPVOID, wt.DWORD, wt.LPDWORD, wt.LPVOID]
_k32.PeekNamedPipe.argtypes = [
    wt.HANDLE, wt.LPVOID, wt.DWORD, wt.LPDWORD, wt.LPDWORD, wt.LPDWORD,
]
_k32.CloseHandle.argtypes = [wt.HANDLE]


def _connect():
    handle = _k32.CreateFileW(
        PIPE_NAME,
        GENERIC_READ | GENERIC_WRITE,
        0,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if handle == INVALID_HANDLE_VALUE:
        return None
    return handle


def _close() -> None:
    global _handle
    if _handle is not None:
        _k32.CloseHandle(_handle)
        _handle = None


def _get_handle():
    """复用长连接；句柄失效时重新建立。"""
    global _handle
    if _handle is None:
        _handle = _connect()
    return _handle


def _read_response(handle, timeout: float = 2.0) -> str | None:
    """收齐管道响应：PeekNamedPipe 分块读取，空闲一小段时间后判定消息结束。"""
    chunks: list[bytes] = []
    available = wt.DWORD(0)
    deadline = time.monotonic() + timeout
    last_data = 0.0
    settled = 0.06  # 距上一字节到达的静默间隔，超过即视为消息结束
    while time.monotonic() < deadline:
        ok = _k32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(available), None)
        if ok and available.value > 0:
            size = int(available.value)
            buf = ctypes.create_string_buffer(size)
            read = wt.DWORD(0)
            if not _k32.ReadFile(handle, buf, size, ctypes.byref(read), None):
                return None
            if read.value:
                chunks.append(buf.raw[: read.value])
                last_data = time.monotonic()
        elif chunks and time.monotonic() - last_data >= settled:
            break
        else:
            time.sleep(0.01)
    # 排空句柄内可能残留的字节，避免残留响应污染下一条命令的解析
    drain_deadline = time.monotonic() + 0.03
    while time.monotonic() < drain_deadline:
        ok = _k32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(available), None)
        if not ok or available.value == 0:
            break
        buf = ctypes.create_string_buffer(int(available.value))
        read = wt.DWORD(0)
        if not _k32.ReadFile(handle, buf, int(available.value), ctypes.byref(read), None):
            break

    if not chunks:
        return None  # 超时
    return b"".join(chunks).decode("utf-8", errors="replace")


def _send_once(command: str, timeout: float) -> str | None:
    handle = _get_handle()
    if handle is None:
        return None
    payload = command.encode("utf-8")
    written = wt.DWORD(0)
    if not _k32.WriteFile(handle, payload, len(payload), ctypes.byref(written), None):
        _close()
        return None
    response = _read_response(handle, timeout)
    if response is None:
        # 读取失败视为连接失效，下次重建
        _close()
    return response


def send(command: str, timeout: float = 2.0) -> str | None:
    """发送一条命令并返回响应文本；无法连接（Soundpad 未运行）时返回 None。"""
    with _PIPE_LOCK:
        response = _send_once(command, timeout)
        if response is None:
            # 断线后用全新连接重试一次，消除偶发重连抖动
            response = _send_once(command, timeout)
        return response
