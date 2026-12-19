"""
摄像头来源抽象层
================================
统一管理固定摄像头、手机摄像头、宇树 GO2 机器狗摄像头等来源。
每个来源有独立的 camera_id / 名称 / 位置 / 运动状态，便于多摄像头观测。
"""
from __future__ import annotations

import base64
import threading
from typing import Any, Dict, List, Optional

import cv2
import numpy as np
import requests

from .ha_camera import HACamera


class CameraSource:
    """摄像头来源基类"""

    def __init__(self, config: Optional[dict] = None):
        self.config: Dict[str, Any] = dict(config or {})
        self.camera_id: str = str(
            self.config.get("camera_id") or self.config.get("id") or "default"
        )
        self.name: str = str(
            self.config.get("name") or self.config.get("camera_name") or self.camera_id
        )
        self.source_type: str = str(
            self.config.get("source_type") or self.config.get("type") or "fixed"
        ).lower()
        self.location: str = str(self.config.get("location") or "")
        self.observer_id: str = str(self.config.get("observer_id") or "")
        self.model: str = str(self.config.get("model") or "")
        self.enabled: bool = bool(self.config.get("enabled", True))
        self.mobile: bool = bool(
            self.config.get("mobile", self.source_type in ("robot", "phone"))
        )
        self._last_error: str = ""
        self._pose: Dict[str, Any] = dict(self.config.get("pose") or {})
        self._pose_lock = threading.Lock()

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def is_mobile(self) -> bool:
        return self.mobile

    def capture(self) -> Optional[bytes]:
        raise NotImplementedError

    def get_pose(self) -> Optional[dict]:
        with self._pose_lock:
            return dict(self._pose) if self._pose else None

    def update_pose(self, pose: Optional[dict]) -> None:
        if not isinstance(pose, dict):
            return
        with self._pose_lock:
            self._pose.update(pose)

    def is_moving(self) -> bool:
        """机器人/移动摄像头是否正在运动"""
        pose = self.get_pose() or {}
        if "moving" in pose:
            return bool(pose.get("moving"))
        try:
            vx = abs(float(pose.get("vx", 0) or 0))
            vy = abs(float(pose.get("vy", 0) or 0))
            if vx + vy > 0.05:
                return True
            yaw_rate = abs(float(pose.get("yaw_rate", pose.get("wz", 0)) or 0))
            if yaw_rate > 0.1:
                return True
        except (TypeError, ValueError):
            pass
        return False

    def describe(self) -> Dict[str, Any]:
        pose = self.get_pose() or {}
        return {
            "camera_id": self.camera_id,
            "name": self.name,
            "source_type": self.source_type,
            "location": self.location,
            "observer_id": self.observer_id,
            "model": self.model,
            "enabled": self.enabled,
            "mobile": self.mobile,
            "moving": self.is_moving() if self.mobile else False,
            "pose": pose or None,
        }


def _decode_image_to_jpeg(data: Any) -> Optional[bytes]:
    """把 SDK 返回的 bytes / numpy 图像统一转为 JPEG bytes"""
    try:
        if data is None:
            return None
        if isinstance(data, (bytes, bytearray)):
            return bytes(data)
        if isinstance(data, str):
            # 兼容 base64 字符串
            try:
                return base64.b64decode(data)
            except Exception:
                return None
        if isinstance(data, np.ndarray):
            img = data
            if img.dtype != np.uint8:
                img = img.astype(np.uint8)
            ok, buf = cv2.imencode(".jpg", img)
            return buf.tobytes() if ok else None
    except Exception:
        return None
    return None


class HACameraSource(CameraSource):
    """固定/手机/HA/RTSP 摄像头，复用 HACamera 的抓帧逻辑"""

    def __init__(self, config: Optional[dict] = None,
                 camera_config: Optional[dict] = None,
                 legacy: bool = False):
        super().__init__(config or {})
        self._legacy = legacy or camera_config is None
        if self._legacy:
            self._cam = HACamera()
        else:
            merged = dict(camera_config or {})
            merged.setdefault("camera_id", self.camera_id)
            self._cam = HACamera(config=merged)

    def capture(self) -> Optional[bytes]:
        try:
            img = self._cam.capture()
            if img:
                return img
        except Exception as e:
            self._last_error = str(e)
        return None


# Unitree GO2 SDK 初始化全局锁（同一进程只需初始化一次通信通道）
_GO2_SDK_LOCK = threading.Lock()
_GO2_SDK_READY = False
_GO2_SDK_INTERFACE = ""


class Go2CameraSource(CameraSource):
    """宇树 GO2 机器狗摄像头

    抓帧优先级由 config.mode 控制：
      - auto（默认）：unitree_sdk2py VideoClient → snapshot_url → rtsp_url
      - sdk：仅 unitree_sdk2py
      - snapshot / http：仅 HTTP 抓图地址（兼容 go2rtc 等桥接）
      - rtsp：仅 RTSP 流
    位姿由 config.pose 或外部 update_pose() 注入（如传感器/里程计线程）。
    """

    def __init__(self, config: Optional[dict] = None):
        super().__init__(config or {})
        self.ip: str = str(self.config.get("ip") or "192.168.123.161")
        self.interface: str = str(self.config.get("interface") or "")
        self.mode: str = str(self.config.get("mode") or "auto").lower()
        self.sdk_timeout: float = float(self.config.get("sdk_timeout") or 3.0)
        self.snapshot_url: str = str(self.config.get("snapshot_url") or "")
        self.rtsp_url: str = str(self.config.get("rtsp_url") or "")
        self._sdk_client = None
        self.source_type = self.source_type or "robot"

    def _ensure_sdk(self) -> bool:
        if self._sdk_client is not None:
            return True
        if self.config.get("sdk") is False:
            return False
        try:
            from unitree_sdk2py.core.channel import ChannelFactoryInitialize
            from unitree_sdk2py.go2.video.video_client import VideoClient
        except Exception as e:
            self._last_error = f"unitree_sdk2py 未安装或不可用: {e}"
            return False

        global _GO2_SDK_READY, _GO2_SDK_INTERFACE
        with _GO2_SDK_LOCK:
            if not _GO2_SDK_READY:
                # ChannelFactoryInitialize 同一进程只能初始化一次
                iface = self.interface or None
                try:
                    if iface:
                        ChannelFactoryInitialize(0, iface)
                    else:
                        ChannelFactoryInitialize(0)
                    _GO2_SDK_READY = True
                    _GO2_SDK_INTERFACE = iface or ""
                except Exception as e:
                    self._last_error = f"GO2 DDS 初始化失败: {e}"
                    return False

        try:
            client = VideoClient()
            if hasattr(client, "SetTimeout"):
                client.SetTimeout(self.sdk_timeout)
            if hasattr(client, "Init"):
                client.Init()
            self._sdk_client = client
            return True
        except Exception as e:
            self._last_error = f"GO2 VideoClient 初始化失败: {e}"
            self._sdk_client = None
            return False

    def _capture_sdk(self) -> Optional[bytes]:
        if not self._ensure_sdk():
            return None
        try:
            result = self._sdk_client.GetImage()
        except Exception as e:
            self._last_error = f"GO2 GetImage 失败: {e}"
            self._sdk_client = None
            return None
        if not isinstance(result, (tuple, list)) or len(result) < 2:
            self._last_error = "GO2 GetImage 返回格式异常"
            return None
        code, data = result[0], result[1]
        if code != 0 or data is None:
            self._last_error = f"GO2 GetImage code={code}"
            return None
        img = _decode_image_to_jpeg(data)
        if img:
            return img
        self._last_error = "GO2 图像解码失败"
        return None

    def _capture_snapshot(self, url: str = "") -> Optional[bytes]:
        target = url or self.snapshot_url
        if not target:
            return None
        try:
            resp = requests.get(target, timeout=5)
            if resp.status_code == 200 and len(resp.content) > 500:
                return resp.content
            self._last_error = f"snapshot HTTP {resp.status_code}"
        except Exception as e:
            self._last_error = f"snapshot 失败: {e}"
        return None

    def _capture_rtsp(self) -> Optional[bytes]:
        if not self.rtsp_url:
            return None
        cap = None
        try:
            cap = cv2.VideoCapture(self.rtsp_url)
            ok, frame = cap.read()
            if ok and frame is not None:
                ok2, buf = cv2.imencode(".jpg", frame)
                if ok2:
                    return buf.tobytes()
            self._last_error = "RTSP 读取失败"
        except Exception as e:
            self._last_error = f"RTSP 失败: {e}"
        finally:
            try:
                if cap is not None:
                    cap.release()
            except Exception:
                pass
        return None

    def capture(self) -> Optional[bytes]:
        if not self.enabled:
            return None
        mode = self.mode
        if mode in ("auto", "sdk", "unitree", "go2"):
            img = self._capture_sdk()
            if img:
                return img
            if mode != "auto":
                return None
        if mode in ("auto", "snapshot", "http", "url"):
            img = self._capture_snapshot()
            if img:
                return img
            if mode not in ("auto",):
                return None
        if mode in ("auto", "rtsp"):
            img = self._capture_rtsp()
            if img:
                return img
        return None


def build_camera_sources(global_config: Optional[dict]) -> List[CameraSource]:
    """根据 ha_config.json 构建摄像头来源列表

    - 有 cameras 数组：按数组配置多个摄像头
    - 没有 cameras 数组：保持旧的单摄像头行为（camera_id=default）
    """
    cfg = dict(global_config or {})
    cameras = cfg.get("cameras")
    sources: List[CameraSource] = []

    if isinstance(cameras, list) and cameras:
        for idx, raw in enumerate(cameras):
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            cid = str(item.get("camera_id") or item.get("id") or f"cam_{idx + 1}")
            item["camera_id"] = cid
            source_type = str(item.get("source_type") or item.get("type") or "fixed").lower()
            model = str(item.get("model") or "").lower()
            is_go2 = (
                source_type == "robot"
                or "go2" in model
                or "unitree" in model
                or item.get("sdk") == "unitree_sdk2py"
            )
            if is_go2:
                sources.append(Go2CameraSource(item))
                continue

            # 固定/手机/HA 摄像头：允许继承全局 HA 地址与 token
            merged = {
                "base_url": cfg.get("base_url", ""),
                "token": cfg.get("token", ""),
            }
            if item.get("inherit_global"):
                for k in ("phone_url", "rtsp_url", "devices"):
                    if k not in item and k in cfg:
                        merged[k] = cfg[k]
            merged.update({k: v for k, v in item.items() if v is not None})
            sources.append(HACameraSource(item, camera_config=merged))
    else:
        legacy_cfg = {
            "camera_id": str(cfg.get("camera_id") or "default"),
            "name": str(cfg.get("camera_name") or "主摄像头"),
            "source_type": "fixed",
            "location": str(cfg.get("location") or ""),
            "enabled": True,
        }
        sources.append(HACameraSource(legacy_cfg, camera_config=None, legacy=True))

    return sources
