"""audio_meter 缓存与降级逻辑测试（不依赖真实音频设备）。"""

from __future__ import annotations

import time

from deck import audio_meter


def _reset_best():
    audio_meter._best_resolved = False
    audio_meter._best_ts = 0.0
    audio_meter._best_id = None


def test_best_device_prefers_capture_cable(monkeypatch):
    _reset_best()
    monkeypatch.setattr(audio_meter, "list_devices", lambda force=False: [
        {"id": "r1", "name": "CABLE Output (VB-Audio Virtual Cable)", "flow": "render"},
        {"id": "c1", "name": "CABLE Output (VB-Audio Virtual Cable)", "flow": "capture"},
        {"id": "m1", "name": "Realtek Microphone", "flow": "capture"},
    ])
    assert audio_meter._best_device_id() == "c1"


def test_best_device_falls_back_to_microphone(monkeypatch):
    _reset_best()
    monkeypatch.setattr(audio_meter, "list_devices", lambda force=False: [
        {"id": "r1", "name": "Speakers", "flow": "render"},
    ])

    class Mic:
        id = "mic-1"

    monkeypatch.setattr(audio_meter, "_default_capture", lambda: Mic())
    assert audio_meter._best_device_id() == "mic-1"


def test_best_device_selection_cached(monkeypatch):
    _reset_best()
    calls = {"n": 0}

    def fake_list(force=False):
        calls["n"] += 1
        return [{"id": "c1", "name": "CABLE Output", "flow": "capture"}]

    monkeypatch.setattr(audio_meter, "list_devices", fake_list)
    assert audio_meter._best_device_id() == "c1"
    assert audio_meter._best_device_id() == "c1"
    assert calls["n"] == 1  # TTL 内不再重复枚举


def test_peak_returns_none_without_device(monkeypatch):
    _reset_best()
    monkeypatch.setattr(audio_meter, "list_devices", lambda force=False: [])
    monkeypatch.setattr(audio_meter, "_default_capture", lambda: None)
    assert audio_meter.peak() is None


def test_peak_drops_meter_cache_on_error(monkeypatch):
    _reset_best()
    monkeypatch.setattr(audio_meter, "_best_resolved", True)
    monkeypatch.setattr(audio_meter, "_best_ts", time.monotonic())
    monkeypatch.setattr(audio_meter, "_best_id", "dev-x")
    monkeypatch.setattr(audio_meter, "_find_device", lambda dev_id: object())

    def boom(dev_id, dev):
        raise RuntimeError("device lost")

    audio_meter._meter_cache["dev-x"] = (object(), time.monotonic())
    monkeypatch.setattr(audio_meter, "_meter_iface", boom)
    assert audio_meter.peak() is None
    assert "dev-x" not in audio_meter._meter_cache  # 异常后缓存被丢弃，下次重建


def test_peak_clamps_value(monkeypatch):
    _reset_best()
    monkeypatch.setattr(audio_meter, "_best_resolved", True)
    monkeypatch.setattr(audio_meter, "_best_ts", time.monotonic())
    monkeypatch.setattr(audio_meter, "_best_id", "dev-y")
    monkeypatch.setattr(audio_meter, "_find_device", lambda dev_id: object())

    class Iface:
        def GetPeakValue(self):
            return 1.7

    monkeypatch.setattr(audio_meter, "_meter_iface", lambda dev_id, dev: Iface())
    assert audio_meter.peak() == 1.0
