"""系统音频端点电平读取。

用途：在操控台面板上展示一条「他人听到的响度」参考表。Soundpad RC 协议本身
只暴露主音量、不提供采集线电平，因此这里通过 Windows Core Audio（pycaw）读取
所选音频端点的实时峰值（0.0 ~ 1.0）。

线程模型（v0.8.1 起）：
- 所有 COM 调用集中在一个专用工作线程内执行（STA 初始化），调用方通过队列
  提交任务并带超时等待。此前在 FastAPI 线程池的不同线程里各自初始化/复用
  COM 指针，会导致枚举挂起、读数失败甚至进程级崩溃。
- 设备枚举、最优设备选择、电平接口全部带 TTL 缓存，且只在工作线程内触碰。
- 非 Windows 或 pycaw/comtypes 缺失时安静降级，不抛到上层。
"""

from __future__ import annotations

import queue
import threading
import time
from typing import Optional

# 枚举结果短缓存（纯字典，跨线程读取安全）
# 本机实测一次全量枚举可达数秒（虚拟声卡驱动），TTL 放宽到 30s，
# 避免频繁重枚举挤占电平测量；设备热插拔可用面板刷新按钮强制重枚举。
_ENUM_TTL = 30.0
_enum_ts = 0.0
_enum_cache: list[dict] = []
_lock = threading.Lock()

# 以下缓存只在工作线程内读写
_OBJ_TTL = 30.0
_obj_ts = 0.0
_obj_cache: dict[str, object] = {}

_BEST_TTL = 30.0
_best_ts = 0.0
_best_id: Optional[str] = None
_best_resolved = False

_METER_TTL = 30.0
_meter_cache: dict[str, tuple[object, float]] = {}

# ---------- 专用 COM 工作线程 ----------
_tasks: queue.Queue = queue.Queue()
_worker: Optional[threading.Thread] = None
_worker_lock = threading.Lock()


def _worker_loop() -> None:
    try:
        # 默认 STA 初始化：本机虚拟声卡驱动的 COM 对象在 MTA 下枚举会挂起；
        # 所有 COM 调用都集中在本线程，接口指针缓存不跨套间，安全。
        import comtypes  # noqa: F401  导入即完成本线程 COM 初始化
    except Exception:  # noqa: BLE001 缺库时任务仍会执行并各自降级
        pass
    while True:
        fn, args, holder, ev = _tasks.get()
        try:
            holder["result"] = fn(*args)
        except Exception:  # noqa: BLE001
            holder["result"] = None
        finally:
            ev.set()


def _run_on_worker(fn, *args, timeout: float = 2.0):
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_worker_loop, name="audio-meter", daemon=True)
            _worker.start()
    if _tasks.qsize() > 8:  # 积压保护：慢设备场景下不无限排队
        return None
    holder: dict = {}
    ev = threading.Event()
    _tasks.put((fn, args, holder, ev))
    if not ev.wait(timeout):
        return None
    return holder.get("result")


def _list_all() -> list[dict]:
    """枚举全部音频端点：一次遍历同时填充轻量列表与 COM 对象缓存。（仅工作线程内调用）"""
    global _obj_ts, _obj_cache
    devices: list[dict] = []
    objs: dict[str, object] = {}
    try:
        from pycaw.utils import AudioUtilities

        for dev in AudioUtilities.GetAllDevices():
            dev_id = getattr(dev, "id", "") or ""
            name = getattr(dev, "FriendlyName", "") or dev_id
            flow = "capture" if "0.0.1." in dev_id[:14] else "render"
            objs[dev_id] = dev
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
    _obj_cache = objs
    _obj_ts = time.monotonic()
    return devices


def list_devices(force: bool = False) -> list[dict]:
    """返回端点列表（带短缓存）；枚举在专用线程执行，超时返回旧缓存。"""
    global _enum_ts, _enum_cache
    now = time.monotonic()
    with _lock:
        if not force and _enum_cache and now - _enum_ts < _ENUM_TTL:
            return _enum_cache
    if threading.current_thread() is _worker:
        # 已在工作线程内（如 _best_device_id）：直接枚举，避免自排队等待
        result = _list_all()
    else:
        result = _run_on_worker(_list_all, timeout=6.0)
    if result is None:
        return _enum_cache
    with _lock:
        _enum_cache = result
        _enum_ts = time.monotonic()
    return result


def _device_objects() -> dict[str, object]:
    """COM 设备对象缓存；缺失时复用 _list_all 的单次枚举。（仅工作线程内调用）"""
    now = time.monotonic()
    if _obj_cache and now - _obj_ts < _OBJ_TTL:
        return _obj_cache
    _list_all()
    return _obj_cache


def _find_device(device_id: Optional[str]):
    return _device_objects().get(device_id)


def _default_capture():
    from pycaw.utils import AudioUtilities

    try:
        return AudioUtilities.GetMicrophone()
    except Exception:  # noqa: BLE001
        return None


def _best_device_id() -> Optional[str]:
    """优先虚拟声卡采集输出，回退默认麦克风；选择结果带 TTL 缓存。"""
    global _best_ts, _best_id, _best_resolved
    now = time.monotonic()
    if _best_resolved and now - _best_ts < _BEST_TTL:
        return _best_id
    chosen: Optional[str] = None
    for dev in list_devices():
        name = dev.get("name", "")
        if dev.get("flow") == "capture" and ("CABLE Output" in name or "Virtual Cable" in name):
            chosen = dev.get("id")
            break
    if chosen is None:
        try:
            mic = _default_capture()
            chosen = getattr(mic, "id", None) if mic is not None else None
        except Exception:  # noqa: BLE001
            chosen = None
    _best_id = chosen
    _best_ts = now
    _best_resolved = True
    return chosen


def _meter_iface(dev_id: str, dev):
    """按设备缓存电平 COM 接口；过期或缺失时重新 Activate。（仅工作线程内调用）"""
    now = time.monotonic()
    cached = _meter_cache.get(dev_id)
    if cached and now - cached[1] < _METER_TTL:
        return cached[0]
    from comtypes import CLSCTX_ALL
    from pycaw.api.endpointvolume import IAudioMeterInformation

    meter = dev._dev.Activate(IAudioMeterInformation._iid_, CLSCTX_ALL, None)
    iface = meter.QueryInterface(IAudioMeterInformation)
    _meter_cache[dev_id] = (iface, now)
    return iface


def _peak_impl(device_id: Optional[str]) -> Optional[float]:
    dev_id: Optional[str] = None
    try:
        dev_id = device_id or _best_device_id()
        if not dev_id:
            return None
        dev = _find_device(dev_id)
        if dev is None:
            return None
        iface = _meter_iface(dev_id, dev)
        value = iface.GetPeakValue()
        return max(0.0, min(1.0, float(value)))
    except Exception:  # noqa: BLE001
        # 读取异常时丢弃该设备的接口缓存，下次重建（设备拔插/驱动重置场景）
        if dev_id:
            _meter_cache.pop(dev_id, None)
        return None


def peak(device_id: Optional[str] = None) -> Optional[float]:
    """读取指定端点的实时峰值电平（0.0 ~ 1.0）；不可用/超时返回 None。"""
    return _run_on_worker(_peak_impl, device_id, timeout=1.5)
