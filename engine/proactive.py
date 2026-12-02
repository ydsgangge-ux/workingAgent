"""主动消息投递路由。

- 桌面窗口可见 → 交给 UI
- 否则 → 按固定优先级转发到该人已绑定的外部账号
- 桌面端写心跳，后台服务据此判断"桌面是否在跑"，避免两边重复发言
- 各渠道都把用户活跃时间写到同一个文件，供空闲判断共用
"""

import json
import os
import time
from pathlib import Path
from typing import Callable, Optional

from engine import channel_bus

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
HEARTBEAT_FILE = DATA_DIR / "desktop_heartbeat.json"
ACTIVITY_FILE = DATA_DIR / "last_activity.json"
HEARTBEAT_TTL = 90     # 秒；桌面端每 30 秒刷新一次

_ui_visible: Optional[Callable[[], bool]] = None
_ui_deliver: Optional[Callable[[str, str], None]] = None


def _write_json(path: Path, data: dict):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


# ── 桌面端心跳 ─────────────────────────────────────────
def touch_desktop_heartbeat():
    _write_json(HEARTBEAT_FILE, {"pid": os.getpid(), "ts": time.time()})


def clear_desktop_heartbeat():
    try:
        HEARTBEAT_FILE.unlink()
    except Exception:
        pass


def desktop_alive() -> bool:
    """桌面进程是否还活着（心跳未过期）"""
    try:
        return time.time() - float(_read_json(HEARTBEAT_FILE).get("ts", 0)) < HEARTBEAT_TTL
    except (TypeError, ValueError):
        return False


# ── 用户最近活跃时间 ───────────────────────────────────
def mark_user_activity(person_id: str = ""):
    _write_json(ACTIVITY_FILE, {"person_id": person_id, "ts": time.time()})


def last_user_activity_ts() -> float:
    try:
        return float(_read_json(ACTIVITY_FILE).get("ts", 0))
    except (TypeError, ValueError):
        return 0.0


# ── 投递 ──────────────────────────────────────────────
def set_ui_sink(is_visible: Callable[[], bool],
                deliver: Callable[[str, str], None]):
    """桌面端注册 UI 投递口；后台服务不注册，直接走外部渠道"""
    global _ui_visible, _ui_deliver
    _ui_visible, _ui_deliver = is_visible, deliver


def owner_person_id(auth) -> str:
    """主动消息的主身份：已认证用户，否则第一个注册用户（管理员）"""
    try:
        if auth and auth.is_verified() and auth.user_id:
            return auth.user_id
        users = auth.list_users() if auth else []
        return users[0].user_id if users else ""
    except Exception:
        return ""


def has_channel_delivery(person_id: str, identity) -> bool:
    """该人是否有可用的外部渠道（已绑定且机器人已注册发送器）"""
    if not person_id or not identity:
        return False
    try:
        links = identity.links(person_id)
    except Exception:
        return False
    return any(channel_bus.can_send(l.get("external_id", ""), l.get("channel", ""))
               for l in links)


def deliver(person_id: str, identity, text: str,
            kind: str = "proactive") -> str:
    """投递一条主动消息；返回 'ui' / 渠道名 / 空串（没发出去）"""
    if not text:
        return ""
    if _ui_visible and _ui_visible() and _ui_deliver:
        try:
            _ui_deliver(text, kind)
            return "ui"
        except Exception as e:
            print(f"[Proactive] UI 投递失败: {e}")

    links = []
    if person_id and identity:
        try:
            links = identity.links(person_id)
        except Exception:
            links = []
    for channel in channel_bus.PRIORITY:
        for link in links:
            if link.get("channel") != channel:
                continue
            if channel_bus.send(link.get("external_id", ""), channel, text):
                return channel
    return ""
