"""外部渠道发送总线。

机器人启动时把自己的发送函数注册进来，并在收到消息时记住
"这个账号最近一次可回复的目标"（QQ 用户号 / 企微 chatid / 飞书 chat_id /
QQ官方 route|target）。主动消息在桌面端不可见时靠它转发到手机。

固定优先级：QQ → 企业微信 → 飞书 → QQ官方。
"""

import json
import threading
from pathlib import Path
from typing import Callable, Dict

PRIORITY = ["qq", "wecom", "lark", "qqoff"]

_TARGETS_FILE = Path(__file__).resolve().parent.parent / "data" / "channel_targets.json"

_lock = threading.Lock()
_senders: Dict[str, Callable[[str, str], bool]] = {}
_media_senders: Dict[str, Callable[[str, str, str], bool]] = {}
_targets: Dict[str, str] = {}


def _load_targets():
    global _targets
    try:
        if _TARGETS_FILE.exists():
            _targets = json.loads(_TARGETS_FILE.read_text(encoding="utf-8"))
    except Exception:
        _targets = {}


def _save_targets():
    try:
        _TARGETS_FILE.parent.mkdir(parents=True, exist_ok=True)
        _TARGETS_FILE.write_text(
            json.dumps(_targets, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


_load_targets()


def register_sender(channel: str, fn: Callable[[str, str], bool]):
    """渠道机器人启动时调用；之后发往该渠道的消息交给 fn(target, text)"""
    with _lock:
        _senders[channel] = fn


def register_media_sender(channel: str,
                          fn: Callable[[str, str, str], bool]):
    """注册媒体发送器；fn(target, path, kind)，kind 为 image/file/video"""
    with _lock:
        _media_senders[channel] = fn


def remember_target(external_id: str, target: str):
    """收到消息时记录该账号最近的可回复目标（持久化，重启后仍可用）"""
    if not external_id or not target:
        return
    with _lock:
        if _targets.get(external_id) == target:
            return
        _targets[external_id] = target
        _save_targets()


def _derive_target(external_id: str, channel: str) -> str:
    """没有历史会话时，能从绑定账号直接推出的发送目标"""
    if channel == "qq" and external_id.startswith("qq_") \
            and not external_id.startswith("qq_group"):
        return external_id[3:]                      # qq_12345 → 12345
    if channel == "qqoff" and external_id.startswith("qqoff_"):
        return f"users|{external_id[6:]}"           # qqoff_openid → users|openid
    return ""


def _target_for(external_id: str, channel: str) -> str:
    return _targets.get(external_id) or _derive_target(external_id, channel)


def can_send(external_id: str, channel: str) -> bool:
    with _lock:
        return bool(external_id and channel in _senders
                    and _target_for(external_id, channel))


def can_send_media(external_id: str, channel: str) -> bool:
    with _lock:
        return bool(external_id and channel in _media_senders
                    and _target_for(external_id, channel))


def send_media(external_id: str, channel: str,
               path: str, kind: str = "image") -> bool:
    """向已绑定账号主动发图片/文件，返回是否提交成功"""
    with _lock:
        fn = _media_senders.get(channel)
        target = _target_for(external_id, channel)
    if not fn or not target or not path:
        return False
    try:
        return bool(fn(target, path, kind))
    except Exception as e:
        print(f"[ChannelBus] {channel} 主动媒体发送失败: {e}")
        return False


def send(external_id: str, channel: str, text: str) -> bool:
    """向某个已绑定账号主动发一条文本，返回是否提交成功"""
    with _lock:
        fn = _senders.get(channel)
        target = _target_for(external_id, channel)
    if not fn or not target or not text:
        return False
    try:
        return bool(fn(target, text))
    except Exception as e:
        print(f"[ChannelBus] {channel} 主动发送失败: {e}")
        return False
