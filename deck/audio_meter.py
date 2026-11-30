"""系统音频端点电平读取。

用途：在操控台面板上展示一条「他人听到的响度」参考表。Soundpad RC 协议本身
只暴露主音量、不提供采集线电平，因此这里通过 Windows Core Audio（pycaw）读取
所选音频端点的实时峰值（0.0 ~ 1.0）。

- 默认计量「默认采集设备」；若存在 VB-Audio Virtual Cable 的 `CABLE Output`，
  优先选它——它正是语音软件读取、别人听到的那一路。
- 所有 pycaw/comtypes 调用均懒加载，非 Windows 或库缺失时安静降级，不抛到上层。
"""

from __future__ import annotations

import threading
from typing import Optional

# 枚举结果短缓存，避免每次推送都重建 COM 设备集合
_ENUM_TTL = 10.0
_enum_ts = 0.0
_enum_cache: list[dict] = []
_lock = threading.Lock()


def _list_all() -> list[dict]:
    """枚举全部音频端点，返回轻量字典列表。"""
    devices: list[dict] = []
    try:
        from pycaw.utils import AudioUtilities

        for dev in AudioUtilities.GetAllDevices():
            dev_id = getattr(dev, "id", "") or ""
            name = getattr(dev, "FriendlyName", "") or dev_id
            flow = "capture" if "0.0.1." in dev_id[:14] else "render"
            devices.append(
                {
                    "id": dev_id,
                    "name": name,
                    "flow": flow,
                    "state": str(getattr(dev, "state", "")),
                }
            )
    except Exception:  # noqa: BLE001 - 音频枚举失败不影响主流程
        return []
    return devices


def list_devices(force: bool = False) -> list[dict]:
    """返回端点列表（带短缓存）。"""
    global _enum_ts, _enum_cache
    now = __import__("time").monotonic()
    with _lock:
        if not force and _enum_cache and now - _enum_ts < _ENUM_TTL:
            return _enum_cache
        _enum_cache = _list_all()
        _enum_ts = now
        return _enum_cache


_obj_ts = 0.0
_obj_cache: dict[str, object] = {}
_OBJ_TTL = 10.0


def _device_objects() -> dict[str, object]:
    """枚举 COM 设备对象并短缓存，避免每次峰值测量都重复枚举。"""
    global _obj_ts, _obj_cache
    now = __import__("time").monotonic()
    if _obj_cache and now - _obj_ts < _OBJ_TTL:
        return _obj_cache
    objs: dict[str, object] = {}
    try:
        from pycaw.utils import AudioUtilities

        for dev in AudioUtilities.GetAllDevices():
            objs[getattr(dev, "id", "") or ""] = dev
    except Exception:  # noqa: BLE001
        return _obj_cache
    _obj_cache = objs
    _obj_ts = now
    return _obj_cache


def _find_device(device_id: Optional[str]):
    return _device_objects().get(device_id)


def _default_capture():
    from pycaw.utils import AudioUtilities

    try:
        return AudioUtilities.GetMicrophone()
    except Exception:  # noqa: BLE001
        return None


def _best_device():
    """优先虚拟声卡采集输出，回退默认麦克风。"""
    for dev in _list_all():
        name = dev.get("name", "")
        if "CABLE Output" in name or "Virtual Cable" in name and dev["flow"] == "capture":
            found = _find_device(dev["id"])
            if found is not None:
                return found
    return _default_capture()


def peak(device_id: Optional[str] = None) -> Optional[float]:
    """读取指定端点的实时峰值电平（0.0 ~ 1.0）；不可用返回 None。"""
    try:
        from pycaw.api.endpointvolume import IAudioMeterInformation
        from comtypes import CLSCTX_ALL

        dev = _find_device(device_id) if device_id else _best_device()
        if dev is None:
            return None
        meter = dev._dev.Activate(IAudioMeterInformation._iid_, CLSCTX_ALL, None)
        meter_iface = meter.QueryInterface(IAudioMeterInformation)
        value = meter_iface.GetPeakValue()
        return max(0.0, min(1.0, float(value)))
    except Exception:  # noqa: BLE001
        return None
