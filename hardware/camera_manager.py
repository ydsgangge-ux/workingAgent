"""
多摄像头管理器
================================
从 ha_config.json 读取 cameras 列表，为每个摄像头维护独立的
CameraSource + VisionPipeline 状态（帧差、空间计时、失败退避）。

- 定时抓帧：capture_due(interval) 按摄像头各自 interval 触发
- 主动抓拍：capture(camera_id, force=True) 供 A 层/工具调用
- 默认摄像头：第一个 enabled 的摄像头，可通过文本匹配名称/位置指定
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from .camera_source import CameraSource, build_camera_sources
from .memory_schema import VisualMemory


class CameraManager:
    def __init__(
        self,
        config: Optional[dict],
        phone_sensor=None,
        store=None,
        on_frame: Optional[Callable] = None,
    ):
        self._config = dict(config or {})
        self._phone_sensor = phone_sensor
        self._store = store
        self._on_frame = on_frame
        self.sources: Dict[str, CameraSource] = {}
        self.pipelines: Dict[str, object] = {}
        self._cam_locks: Dict[str, threading.Lock] = {}
        self._last_run: Dict[str, float] = {}
        self._last_result: Dict[str, VisualMemory] = {}
        self._fail_until: Dict[str, float] = {}
        self._default_camera_id: str = ""
        self.reload(self._config)

    # ── 配置加载 ─────────────────────────────────────

    def reload(self, config: Optional[dict] = None):
        if config is not None:
            self._config = dict(config or {})
        try:
            sources = build_camera_sources(self._config)
        except Exception as e:
            print(f"[CameraManager] 加载摄像头配置失败: {e}")
            sources = []

        self.sources = {}
        for src in sources:
            cid = src.camera_id or "default"
            src.camera_id = cid
            if cid in self.sources:
                # 防止配置里出现重复 camera_id
                n = 2
                while f"{cid}_{n}" in self.sources:
                    n += 1
                cid = f"{cid}_{n}"
                src.camera_id = cid
            self.sources[cid] = src
            self._cam_locks.setdefault(cid, threading.Lock())
            self._last_run.setdefault(cid, 0.0)
            self._fail_until.setdefault(cid, 0.0)

            try:
                from .vision_pipeline import VisionPipeline
                self.pipelines[cid] = VisionPipeline(
                    phone_sensor=self._phone_sensor,
                    camera=src,
                    store=self._store,
                )
            except Exception as e:
                print(f"[CameraManager] 初始化摄像头失败({cid}): {e}")

        enabled = [cid for cid, s in self.sources.items() if s.enabled]
        self._default_camera_id = (
            enabled[0] if enabled else (next(iter(self.sources), ""))
        )

    # ── 查询 ─────────────────────────────────────────

    @property
    def default_camera_id(self) -> str:
        return self._default_camera_id

    def get_camera_ids(self, include_disabled: bool = False) -> List[str]:
        return [
            cid for cid, s in self.sources.items()
            if include_disabled or s.enabled
        ]

    def get_source(self, camera_id: Optional[str] = None) -> Optional[CameraSource]:
        cid = camera_id or self._default_camera_id
        return self.sources.get(cid)

    def list_cameras(self) -> List[dict]:
        items = []
        for cid, src in self.sources.items():
            item = src.describe()
            item["default"] = (cid == self._default_camera_id)
            item["has_pipeline"] = cid in self.pipelines
            last = self._last_run.get(cid, 0.0)
            item["last_capture_ago"] = (
                round(time.time() - last, 1) if last else None
            )
            items.append(item)
        return items

    def resolve_camera_id(self, camera_id: Optional[str] = None,
                          text: str = "") -> str:
        """根据显式 camera_id 或用户文本中的摄像头名/位置选择摄像头"""
        if camera_id:
            if camera_id in self.sources:
                return camera_id
            for cid, src in self.sources.items():
                if cid.lower() == str(camera_id).lower():
                    return cid
        q = str(text or "").strip().lower()
        if q:
            for cid, src in self.sources.items():
                keys = [cid, src.name, src.location, src.observer_id, src.model]
                if src.source_type == "robot" or "go2" in (src.model or "").lower():
                    keys.extend(["机器狗", "宇树", "机器人", "go2"])
                elif src.source_type == "phone":
                    keys.extend(["手机", "phone"])
                for k in keys:
                    if k and k.lower() in q:
                        return cid
        return self._default_camera_id

    # ── 抓帧 ─────────────────────────────────────────

    def _notify_frame(self, camera_id: str, ts: float):
        if not self._on_frame:
            return
        try:
            self._on_frame(ts, camera_id)
        except TypeError:
            try:
                self._on_frame(ts)
            except Exception:
                pass
        except Exception:
            pass

    def capture(self, camera_id: Optional[str] = None, force: bool = True,
                text: str = "") -> Optional[VisualMemory]:
        cid = self.resolve_camera_id(camera_id, text)
        src = self.sources.get(cid)
        if not src:
            print(f"[CameraManager] 未找到摄像头: {cid}")
            return None
        if not src.enabled:
            print(f"[CameraManager] 摄像头未启用: {cid}（{src.name}）")
            return None
        pipeline = self.pipelines.get(cid)
        if pipeline is None:
            return None

        lock = self._cam_locks.setdefault(cid, threading.Lock())
        with lock:
            try:
                def _on_frame(ts: float):
                    self._notify_frame(cid, ts)

                result = pipeline.run_once(force=force, on_frame=_on_frame)
                self._last_run[cid] = time.time()
                self._fail_until[cid] = 0.0
                if result is not None:
                    self._last_result[cid] = result
                return result
            except Exception as e:
                self._last_run[cid] = time.time()
                self._fail_until[cid] = time.time() + 5.0
                print(f"[CameraManager] 摄像头 {cid} 抓帧失败: {e}")
                return None

    def capture_for_text(self, text: str = "",
                         camera_id: Optional[str] = None) -> Optional[VisualMemory]:
        return self.capture(camera_id=camera_id, force=True, text=text)

    def capture_due(self, default_interval: float) -> List[Tuple[str, VisualMemory]]:
        """按各摄像头自己的 interval 判断是否到期并抓帧"""
        now = time.time()
        results: List[Tuple[str, VisualMemory]] = []
        for cid, src in self.sources.items():
            if not src.enabled:
                continue
            if cid not in self.pipelines:
                continue
            if now < self._fail_until.get(cid, 0.0):
                continue
            try:
                interval = float(src.config.get("interval") or default_interval)
            except (TypeError, ValueError):
                interval = default_interval
            last = self._last_run.get(cid, 0.0)
            if last and now - last < interval:
                continue
            result = self.capture(cid, force=False)
            if result is not None:
                results.append((cid, result))
        return results

    def get_last_result(self, camera_id: Optional[str] = None) -> Optional[VisualMemory]:
        cid = self.resolve_camera_id(camera_id)
        return self._last_result.get(cid)

    def get_recent(self, limit: int = 3, camera_id: Optional[str] = None):
        if self._store is None:
            return []
        return self._store.get_recent(limit=limit, camera_id=camera_id)
