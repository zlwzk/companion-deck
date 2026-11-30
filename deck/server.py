"""CompanionDeck FastAPI 服务：REST API + WebSocket 实时状态推送 + Web UI。"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from deck import __version__
from deck import audio_meter
from deck.adapters import BUILTIN_ADAPTERS
from deck.adapters.base import BaseAdapter, Unsupported
from deck.config import save as save_config
from deck.core.models import AdapterInfo, DeckState, PlaybackInfo, SoundButton
from deck.core.registry import AdapterRegistry
from deck.ptt import LEAD_RANGE, MODES as PTT_MODES, TAIL_RANGE, TAP_RANGE
from deck.ptt import PttController, clamp_ms, normalize_key
from deck.security import make_auth_dep
from deck.tray import is_supported as tray_supported
from deck.paths import web_dir

logger = logging.getLogger("companiondeck")

WEB_DIR = web_dir()


class AdapterSwitch(BaseModel):
    adapter: str


class VolumeSet(BaseModel):
    volume: int


class AudioMeterDevice(BaseModel):
    device_id: Optional[str] = None


class ProfileSwitch(BaseModel):
    profile: str


class SoundPlay(BaseModel):
    id: str


class CategorySelect(BaseModel):
    index: int


class PlayFromCategory(BaseModel):
    category_index: int
    position_in_category: int


class RandomFromCategory(BaseModel):
    category_index: int


class SeekPayload(BaseModel):
    position_ms: int


class JumpPayload(BaseModel):
    delta_ms: int


class PttSettings(BaseModel):
    enabled: Optional[bool] = None
    key: Optional[str] = None
    mode: Optional[str] = None
    lead_ms: Optional[int] = None
    tap_ms: Optional[int] = None
    tail_ms: Optional[int] = None


class ServerApp:
    def __init__(
        self,
        cfg: dict,
        adapters_override: list[type[BaseAdapter]] | None = None,
        config_path: Path | str | None = None,
    ) -> None:
        """config_path 为 None 时不做配置持久化（用于测试）。"""
        self.cfg = cfg
        self.config_path = config_path
        self.registry = AdapterRegistry()

        classes = adapters_override if adapters_override is not None else BUILTIN_ADAPTERS
        for cls in classes:
            adapter_cfg = (cfg.get("adapters") or {}).get(cls.name, {})
            if adapter_cfg.get("enabled", True):
                try:
                    self.registry.register(cls(adapter_cfg))
                except Exception:  # noqa: BLE001 适配器初始化失败不应拖垮整个服务
                    logger.exception("适配器 %s 初始化失败", cls.name)

        self._activate_initial()

        # PTT 自动按键：播放时自动按下游戏语音键
        self.ptt = PttController(lambda: self.cfg.get("ptt") or {})
        self._ptt_monitor_started = False
        # USB 直连（adb reverse）桥接状态：由启动后台线程或网页「重试」更新
        self.usb_status: dict = {"ok": False, "msg": "未尝试", "attempted": False}
        # 适配器在线状态迟滞：连续多次探测失败才判离线，单次成功即恢复在线，
        # 避免管道偶发超时/残留响应导致前端在「在线↔离线」之间反复横跳。
        self._avail_state: dict[str, dict] = {}
        self._avail_ttl = 2.0
        self._avail_fail_threshold = 3

        self.app = FastAPI(title="CompanionDeck", version=__version__)
        self._setup_routes()

    # ---------- 初始化 ----------
    def _activate_initial(self) -> None:
        preferred = self.cfg.get("active_adapter") or "soundpad"
        if self.registry.get(preferred) is not None:
            self.registry.activate(preferred)
        elif self.registry.names():
            self.registry.activate(self.registry.names()[0])

    def _get_token(self) -> Optional[str]:
        auth = self.cfg.get("auth") or {}
        if auth.get("enabled"):
            return auth.get("token")
        return None

    def _meter_device(self) -> Optional[str]:
        audio = self.cfg.get("audio") or {}
        return audio.get("meter_device")

    def _persist(self) -> None:
        if self.config_path is not None:
            save_config(self.cfg, self.config_path)

    def _ptt_state(self) -> dict:
        cfg = self.cfg.get("ptt") or {}
        return {
            "enabled": bool(cfg.get("enabled", False)),
            "key": normalize_key(cfg.get("key")) or "V",
            "mode": cfg.get("mode") if cfg.get("mode") in PTT_MODES else "hold",
            "lead_ms": clamp_ms(cfg.get("lead_ms"), 150, *LEAD_RANGE),
            "tap_ms": clamp_ms(cfg.get("tap_ms"), 60, *TAP_RANGE),
            "tail_ms": clamp_ms(cfg.get("tail_ms"), 500, *TAIL_RANGE),
            "holding": self.ptt.is_holding(),
        }

    def start_ptt_monitor(self, interval: float = 0.6) -> None:
        """后台线程轮询播放状态：Soundpad 侧直接触发的播放也能自动按键。"""
        import atexit
        import threading
        import time

        if self._ptt_monitor_started:
            return
        self._ptt_monitor_started = True
        atexit.register(self.ptt.shutdown)

        def loop() -> None:
            last = False
            while True:
                playing = False
                active = self.registry.active
                if active is not None:
                    try:
                        playing = active.get_playback().status == "playing"
                    except Exception:  # noqa: BLE001
                        playing = False
                if playing != last:
                    self.ptt.on_playback(playing)
                    last = playing
                time.sleep(interval)

        threading.Thread(target=loop, name="ptt-monitor", daemon=True).start()

    def _available(self, adapter: BaseAdapter) -> bool:
        """适配器在线状态：带失败迟滞，避免单次探测抖动触发离线翻转。"""
        import time

        now = time.monotonic()
        state = self._avail_state.get(adapter.name)
        if state and now - state["ts"] < self._avail_ttl:
            return state["online"]
        try:
            result = adapter.available()
        except Exception:  # noqa: BLE001
            result = False
        if result:
            online, fails = True, 0
        else:
            prev_fails = state["fails"] if state else 0
            fails = prev_fails + 1
            was_online = state["online"] if state else False
            # 连续失败达到阈值才置离线；未达阈值期间维持上一次在线结论
            online = was_online and fails < self._avail_fail_threshold
        self._avail_state[adapter.name] = {"online": online, "fails": fails, "ts": now}
        return online

    # ---------- 状态聚合 ----------
    def _state(self) -> DeckState:
        state = DeckState(
            version=__version__,
            auth_enabled=bool(self._get_token()),
        )
        state.ptt_enabled = bool((self.cfg.get("ptt") or {}).get("enabled", False))
        state.ptt_holding = self.ptt.is_holding()
        state.server_url = self._lan_url()
        state.token = self._get_token()
        state.ui = dict(self.cfg.get("ui") or {})
        for adapter in self.registry.all():
            available = self._available(adapter)
            state.adapters.append(
                AdapterInfo(
                    name=adapter.name,
                    display_name=adapter.display_name,
                    description=adapter.description,
                    available=available,
                    capabilities=sorted(adapter.capabilities),
                    actions=adapter.enabled_actions(),
                )
            )

        active = self.registry.active
        if active is None:
            return state
        state.adapter = active.name
        state.adapter_display = active.display_name
        state.adapter_available = self._available(active)

        try:
            state.playback = active.get_playback()
        except Exception:  # noqa: BLE001
            state.playback = PlaybackInfo()

        if "volume" in active.capabilities:
            try:
                state.volume = active.get_volume()
                state.muted = active.get_muted()
            except Exception:  # noqa: BLE001
                pass

        try:
            state.meter_peak = audio_meter.peak(self._meter_device())
        except Exception:  # noqa: BLE001
            state.meter_peak = None
        state.meter_device = self._meter_device()

        if "sounds" in active.capabilities:
            try:
                sounds = active.get_sounds()
                if len(sounds) <= 500:
                    state.sounds = sounds
            except Exception:  # noqa: BLE001
                pass

        if "categories" in active.capabilities:
            try:
                categories = active.get_categories()
                # 限制序列化大小：分类数与每分类声音数都做上限
                state.categories = self._prune_categories(categories)
                cur = active.current_category()
                if cur is not None:
                    state.current_category_index = cur.index
                    state.current_category_name = cur.name
            except Exception:  # noqa: BLE001
                pass

        try:
            state.profile = active.current_profile()
            state.profiles = active.profiles()
        except Exception:  # noqa: BLE001
            pass

        try:
            state.audio_devices = audio_meter.list_devices()
        except Exception:  # noqa: BLE001
            state.audio_devices = []

        return state

    def _live_snapshot(self) -> dict:
        """轻量快照：仅播放进度、音量、电平与在线状态，供高频 WS 推送，避免重复拉取列表/分类树。"""
        snap: dict = {}
        active = self.registry.active
        if active is None:
            return snap
        try:
            snap["playback"] = active.get_playback().model_dump()
        except Exception:  # noqa: BLE001
            pass
        if "volume" in active.capabilities:
            try:
                snap["volume"] = active.get_volume()
                snap["muted"] = active.get_muted()
            except Exception:  # noqa: BLE001
                pass
        try:
            snap["meter_peak"] = audio_meter.peak(self._meter_device())
        except Exception:  # noqa: BLE001
            snap["meter_peak"] = None
        snap["adapter_available"] = self._available(active)
        return snap

    @staticmethod
    def _prune_categories(categories: list, max_per_cat: int = 200) -> list:
        """裁剪分类树用于 WebSocket 推送：限制每分类声音数，避免包过大。"""
        out = []
        for cat in categories:
            cat = cat.model_copy(update={"sounds": cat.sounds[:max_per_cat]}) if hasattr(cat, "model_copy") else cat
            out.append(cat)
        return out

    # ---------- 路由 ----------
    def _setup_routes(self) -> None:
        app = self.app
        auth = make_auth_dep(self._get_token)

        @app.get("/")
        def index() -> FileResponse:
            return FileResponse(WEB_DIR / "index.html")

        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

        @app.get("/manifest.json")
        def manifest() -> FileResponse:
            return FileResponse(WEB_DIR / "manifest.json", media_type="application/manifest+json")

        @app.get("/sw.js")
        def service_worker() -> Response:
            return Response(
                (WEB_DIR / "sw.js").read_text(encoding="utf-8"),
                media_type="text/javascript",
            )

        @app.get("/api/state")
        def api_state(_=Depends(auth)) -> dict:
            return self._state().model_dump()

        @app.get("/api/tracks")
        def api_tracks(_=Depends(auth)) -> list[dict]:
            active = self.registry.active
            if active is None:
                return []
            try:
                tracks = active.get_tracks()
            except Unsupported:
                raise HTTPException(status_code=400, detail="该适配器不支持声音列表")
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="读取声音列表失败")
            return [t.model_dump() for t in tracks]

        @app.get("/api/categories")
        def api_categories(_=Depends(auth)) -> list[dict]:
            active = self.registry.active
            if active is None or "categories" not in active.capabilities:
                raise HTTPException(status_code=400, detail="当前适配器不支持分类")
            try:
                cats = active.get_categories()
            except Unsupported:
                raise HTTPException(status_code=400, detail="不支持分类")
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="读取分类失败")
            return [c.model_dump() for c in cats]

        @app.post("/api/adapter")
        def api_adapter(payload: AdapterSwitch, _=Depends(auth)) -> dict:
            try:
                self.registry.activate(payload.adapter)
            except KeyError:
                raise HTTPException(status_code=404, detail="适配器不存在")
            self.cfg["active_adapter"] = payload.adapter
            self._persist()
            return self._state().model_dump()

        @app.post("/api/transport/{action}")
        def api_transport(action: str, _=Depends(auth)) -> dict:
            active = self.registry.active
            if active is None:
                raise HTTPException(status_code=503, detail="没有可用适配器")
            try:
                if not active.available():
                    raise HTTPException(status_code=503, detail="目标软件未运行（离线）")
            except HTTPException:
                raise
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=503, detail="目标软件不可用")
            fn = getattr(active, action, None)
            if fn is None or action not in active.enabled_actions():
                raise HTTPException(status_code=400, detail=f"操作 {action} 不可用")
            try:
                fn()
            except Unsupported:
                raise HTTPException(status_code=400, detail=f"操作 {action} 不受支持")
            except Exception:  # noqa: BLE001
                logger.exception("执行 %s 失败", action)
                raise HTTPException(status_code=502, detail="执行失败（目标软件可能未运行）")
            return {"ok": True}

        @app.post("/api/volume")
        def api_volume(payload: VolumeSet, _=Depends(auth)) -> dict:
            active = self.registry.active
            if active is None or "volume" not in active.capabilities:
                raise HTTPException(status_code=400, detail="当前适配器不支持音量")
            try:
                active.set_volume(payload.volume)
            except Unsupported:
                raise HTTPException(status_code=400, detail="不支持音量调节")
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="音量调节失败")
            result: dict = {"ok": True}
            try:
                result["volume"] = active.get_volume()
                result["muted"] = active.get_muted()
            except Exception:  # noqa: BLE001
                pass
            return result

        @app.get("/api/audio-devices")
        def api_audio_devices(_=Depends(auth)) -> list[dict]:
            return audio_meter.list_devices(force=True)

        @app.post("/api/audio-meter-device")
        def api_audio_meter_device(payload: AudioMeterDevice, _=Depends(auth)) -> dict:
            self.cfg.setdefault("audio", {})["meter_device"] = payload.device_id
            self._persist()
            return {"ok": True, "meter_device": payload.device_id}

        @app.post("/api/profile")
        def api_profile(payload: ProfileSwitch, _=Depends(auth)) -> dict:
            active = self.registry.active
            if active is None:
                raise HTTPException(status_code=503, detail="没有可用适配器")
            try:
                active.switch_profile(payload.profile)
            except Unsupported:
                raise HTTPException(status_code=400, detail="当前适配器不支持热键方案")
            if payload.profile in active.profiles():
                self.cfg.setdefault("adapters", {}).setdefault(active.name, {})[
                    "active_profile"
                ] = payload.profile
                self._persist()
            return self._state().model_dump()

        def _resolve_sound(active: BaseAdapter, sound_id: str):
            """统一解析播放目标：优先声音按钮 id，回退 Track 索引/名称匹配。"""
            try:
                sounds = active.get_sounds()
            except Exception:  # noqa: BLE001
                sounds = []
            sound = next((s for s in sounds if s.id == sound_id), None)
            if sound is not None:
                return sound
            # 回退：按 Track 索引匹配（声音列表卡片传入的是索引字符串）
            try:
                tracks = active.get_tracks()
            except Exception:  # noqa: BLE001
                tracks = []
            track = next(
                (t for t in tracks if str(t.index) == sound_id or t.name == sound_id),
                None,
            )
            if track is not None and track.index is not None:
                return SoundButton(
                    id=str(track.index),
                    name=track.name,
                    kind="index",
                    index=track.index,
                    category=track.category,
                    category_index=track.category_index,
                    position_in_category=track.position_in_category,
                )
            return None

        @app.post("/api/sound/play")
        def api_sound_play(payload: SoundPlay, _=Depends(auth)) -> dict:
            active = self.registry.active
            if active is None:
                raise HTTPException(status_code=503, detail="没有可用适配器")
            sound = _resolve_sound(active, payload.id)
            if sound is None:
                raise HTTPException(status_code=404, detail="声音不存在")
            try:
                self.ptt.before_play()  # 先按住语音键（含提前量）再触发播放
                active.play_sound(sound)
            except Unsupported:
                raise HTTPException(status_code=400, detail="该声音无法播放")
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="播放失败")
            return {"ok": True}

        # ---------- 分类操作 ----------
        @app.post("/api/category/select")
        def api_category_select(payload: CategorySelect, _=Depends(auth)) -> dict:
            active = self.registry.active
            if active is None or "categories" not in active.capabilities:
                raise HTTPException(status_code=400, detail="当前适配器不支持分类")
            try:
                active.select_category(payload.index)
            except Unsupported:
                raise HTTPException(status_code=400, detail="不支持分类切换")
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="切换分类失败")
            return self._state().model_dump()

        @app.post("/api/category/next")
        def api_category_next(_=Depends(auth)) -> dict:
            active = self.registry.active
            if active is None or "categories" not in active.capabilities:
                raise HTTPException(status_code=400, detail="当前适配器不支持分类")
            try:
                active.next_category()
            except Unsupported:
                raise HTTPException(status_code=400, detail="不支持分类切换")
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="切换分类失败")
            return self._state().model_dump()

        @app.post("/api/category/prev")
        def api_category_prev(_=Depends(auth)) -> dict:
            active = self.registry.active
            if active is None or "categories" not in active.capabilities:
                raise HTTPException(status_code=400, detail="当前适配器不支持分类")
            try:
                active.prev_category()
            except Unsupported:
                raise HTTPException(status_code=400, detail="不支持分类切换")
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="切换分类失败")
            return self._state().model_dump()

        @app.post("/api/sound/play-from-category")
        def api_play_from_category(payload: PlayFromCategory, _=Depends(auth)) -> dict:
            active = self.registry.active
            if active is None or "categories" not in active.capabilities:
                raise HTTPException(status_code=400, detail="当前适配器不支持分类")
            try:
                self.ptt.before_play()
                active.play_from_category(payload.category_index, payload.position_in_category)
            except Unsupported:
                raise HTTPException(status_code=400, detail="不支持按分类播放")
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="播放失败")
            return {"ok": True}

        # ---------- 随机播放 ----------
        @app.post("/api/sound/random")
        def api_random(_=Depends(auth)) -> dict:
            active = self.registry.active
            if active is None or "random" not in active.capabilities:
                raise HTTPException(status_code=400, detail="当前适配器不支持随机播放")
            try:
                self.ptt.before_play()
                active.play_random()
            except Unsupported:
                raise HTTPException(status_code=400, detail="不支持随机播放")
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="随机播放失败")
            return {"ok": True}

        @app.post("/api/sound/random-from-category")
        def api_random_from_category(payload: RandomFromCategory, _=Depends(auth)) -> dict:
            active = self.registry.active
            if active is None or "random" not in active.capabilities:
                raise HTTPException(status_code=400, detail="当前适配器不支持随机播放")
            try:
                self.ptt.before_play()
                active.play_random_from_category(payload.category_index)
            except Unsupported:
                raise HTTPException(status_code=400, detail="不支持分类内随机播放")
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="随机播放失败")
            return {"ok": True}

        # ---------- 进度跳转 ----------
        @app.post("/api/seek")
        def api_seek(payload: SeekPayload, _=Depends(auth)) -> dict:
            active = self.registry.active
            if active is None or "seek" not in active.capabilities:
                raise HTTPException(status_code=400, detail="当前适配器不支持进度跳转")
            try:
                active.seek_ms(payload.position_ms)
            except Unsupported:
                raise HTTPException(status_code=400, detail="不支持进度跳转")
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="跳转失败")
            return {"ok": True}

        @app.post("/api/jump")
        def api_jump(payload: JumpPayload, _=Depends(auth)) -> dict:
            active = self.registry.active
            if active is None or "seek" not in active.capabilities:
                raise HTTPException(status_code=400, detail="当前适配器不支持进度跳转")
            try:
                active.jump_ms(payload.delta_ms)
            except Unsupported:
                raise HTTPException(status_code=400, detail="不支持进度跳转")
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="跳转失败")
            return {"ok": True}

        @app.post("/api/play-current-again")
        def api_play_current_again(_=Depends(auth)) -> dict:
            active = self.registry.active
            if active is None or "seek" not in active.capabilities:
                raise HTTPException(status_code=400, detail="当前适配器不支持此操作")
            try:
                self.ptt.before_play()
                active.play_current_again()
            except Unsupported:
                raise HTTPException(status_code=400, detail="不支持重新播放")
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="重新播放失败")
            return {"ok": True}

        @app.get("/api/qr")
        def api_qr(url: str = "", _=Depends(auth)) -> Response:
            """为给定 URL 生成 SVG QR 码（依赖 qrcode 库）。"""
            target = url or self._lan_url()
            if not target:
                raise HTTPException(status_code=400, detail="无可用的局域网地址")
            from deck.qrcode import is_available, to_svg

            if not is_available():
                raise HTTPException(status_code=502, detail="二维码库未安装（pip install qrcode）")
            try:
                svg = to_svg(target)
            except Exception:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="二维码生成失败")
            return Response(svg, media_type="image/svg+xml")

        @app.get("/api/tray-supported")
        def api_tray_supported() -> dict:
            return {"supported": tray_supported()}

        @app.get("/api/ping")
        def api_ping() -> dict:
            """无鉴权存活探针：单实例检测用（不泄露口令与状态）。"""
            return {"app": "CompanionDeck", "version": __version__}

        @app.get("/api/connection")
        def api_connection(_=Depends(auth)) -> dict:
            """连接中心数据：通道地址、扫码 URL、口令、USB 与目标软件状态。"""
            return self._connection_info()

        @app.post("/api/usb-bridge")
        def api_usb_bridge(_=Depends(auth)) -> dict:
            """网页一键重试 USB 直连（adb reverse，后台自动检测失败时手动补救）。"""
            from deck import adb

            if not adb.adb_path():
                self.usb_status = {
                    "ok": False,
                    "msg": "未找到 adb：请安装 Android platform-tools（或把 adb.exe 加入 PATH）后重试",
                    "attempted": True,
                }
                return dict(self.usb_status)
            port = int((self.cfg.get("server") or {}).get("port") or 8390)
            ok, msg = adb.reverse_with_retry(port, attempts=2, delay=1.0)
            self.usb_status = {"ok": ok, "msg": msg, "attempted": True}
            return dict(self.usb_status)

        @app.get("/api/version")
        def api_version(_=Depends(auth)) -> dict:
            """当前版本 + GitHub 最新 Release 检查（带缓存，失败静默降级）。"""
            from deck.update import check_latest

            return check_latest()

        # ---------- PTT 自动按键 ----------
        @app.get("/api/ptt")
        def api_ptt_get(_=Depends(auth)) -> dict:
            return self._ptt_state()

        @app.post("/api/ptt")
        def api_ptt_set(payload: PttSettings, _=Depends(auth)) -> dict:
            if payload.key is not None and normalize_key(payload.key) is None:
                raise HTTPException(
                    status_code=400,
                    detail=f"无法识别的按键「{payload.key}」（支持 A-Z、0-9、SPACE、ENTER、F1-F12 等）",
                )
            if payload.mode is not None and payload.mode not in PTT_MODES:
                raise HTTPException(status_code=400, detail="mode 只能是 hold（长按）或 tap（点按）")
            for field, rng in (("lead_ms", LEAD_RANGE), ("tap_ms", TAP_RANGE), ("tail_ms", TAIL_RANGE)):
                value = getattr(payload, field)
                if value is not None and not (rng[0] <= value <= rng[1]):
                    raise HTTPException(
                        status_code=400,
                        detail=f"{field} 需在 {rng[0]}~{rng[1]} 毫秒之间",
                    )
            ptt = self.cfg.setdefault("ptt", {})
            if payload.enabled is not None:
                ptt["enabled"] = payload.enabled
            if payload.key is not None:
                ptt["key"] = normalize_key(payload.key)
            if payload.mode is not None:
                ptt["mode"] = payload.mode
            for field in ("lead_ms", "tap_ms", "tail_ms"):
                value = getattr(payload, field)
                if value is not None:
                    ptt[field] = value
            self._persist()
            if not self._ptt_state()["enabled"]:
                self.ptt.release()  # 关闭时确保按键被松开
            return self._ptt_state()

        @app.post("/api/ptt/test")
        def api_ptt_test(_=Depends(auth)) -> dict:
            """设置页「试按一下」：短按一次当前配置的按键，免进游戏验证。"""
            key = self.ptt.test_press()
            return {"ok": True, "key": key}

        @app.websocket("/ws")
        async def ws_endpoint(websocket: WebSocket) -> None:
            expected = self._get_token()
            if expected is not None:
                import hmac

                provided = websocket.query_params.get("token")
                if not provided or not hmac.compare_digest(provided, expected):
                    await websocket.close(code=4401)
                    return
            await websocket.accept()
            loop = asyncio.get_running_loop()
            tick = 0
            try:
                while True:
                    await asyncio.sleep(0.5)
                    if tick % 3 == 0:
                        state = await loop.run_in_executor(None, self._state)
                        await websocket.send_json(state.model_dump())
                    else:
                        snap = await loop.run_in_executor(None, self._live_snapshot)
                        await websocket.send_json(snap)
                    tick += 1
            except WebSocketDisconnect:
                pass
            except Exception:  # noqa: BLE001
                logger.warning("WebSocket 连接异常结束", exc_info=True)

    def _connection_info(self) -> dict:
        """聚合连接中心所需信息（启动横幅的网页版）。"""
        port = int((self.cfg.get("server") or {}).get("port") or 8390)
        channels: list[dict] = []
        try:
            from deck.lan import urls_by_channel

            channels = urls_by_channel(port)
        except Exception:  # noqa: BLE001
            channels = []
        if self.usb_status.get("ok"):
            channels.insert(
                0,
                {
                    "channel": "USB 直连",
                    "url": f"http://127.0.0.1:{port}",
                    "hint": "手机浏览器直接打开（流量走数据线）",
                },
            )
        # 推荐通道：直连链路（热点/USB）优先，其次局域网，最后 IPv6
        order = {"电脑热点": 0, "USB 直连": 1, "USB 共享": 2, "局域网": 3, "IPv6 直连": 4}
        channels.sort(key=lambda c: order.get(c.get("channel"), 9))
        token = self._get_token()
        recommended = channels[0] if channels else None
        qr_url = None
        if recommended:
            qr_url = recommended["url"] + (f"?token={token}" if token else "")
        active = self.registry.active
        return {
            "version": __version__,
            "port": port,
            "local_url": f"http://127.0.0.1:{port}",
            "channels": channels,
            "recommended": recommended["channel"] if recommended else None,
            "qr_url": qr_url,
            "token": token,
            "usb": dict(self.usb_status),
            "adapter": active.name if active else None,
            "adapter_display": active.display_name if active else None,
            "adapter_available": self._available(active) if active else False,
        }

    def _lan_url(self) -> Optional[str]:
        """返回首选局域网访问 URL（端口取配置）。

        优先级：电脑热点 > USB 共享 > 局域网 —— 手机只能在直连链路（热点/USB）
        上稳定回访电脑；校园网等上游局域网地址会被 NAT/防火墙挡住，故排最后。
        """
        try:
            from deck.lan import lan_ips, hotspot_ips, usb_ips

            port = int((self.cfg.get("server") or {}).get("port") or 8390)
            for ip in hotspot_ips() + usb_ips() + lan_ips():
                if ip:
                    return f"http://{ip}:{port}"
        except Exception:  # noqa: BLE001
            pass
        return None
