"""实时语音的共享配置存取。

桌面端、18765 管理后台、18767 网页共用同一份
%APPDATA%\\workingAgent\\config.json 里的 realtime_voice 段，
这样 Key 和音色只填一次，三个入口都生效。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict

SECTION = "realtime_voice"


def data_root() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", str(Path.home()))) / "workingAgent"
    return Path.home() / ".workingagent"


def config_path() -> Path:
    return data_root() / "config.json"


def read_section(section: str = SECTION) -> Dict[str, Any]:
    """读取指定配置段；文件不存在或损坏时返回空字典。"""
    path = config_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    value = data.get(section) if isinstance(data, dict) else None
    return dict(value) if isinstance(value, dict) else {}


def write_section(values: Dict[str, Any], section: str = SECTION) -> None:
    """合并写入指定配置段，保留 config.json 里的其它配置。"""
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    current = data.get(section)
    if not isinstance(current, dict):
        current = {}
    current.update(values or {})
    data[section] = current
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _parse_device(value: Any):
    if value is None or value == "":
        return None
    if isinstance(value, (int, str)):
        try:
            return int(value)
        except (TypeError, ValueError):
            return str(value)
    return value


def apply_to_settings(settings, data: Dict[str, Any]):
    """把 realtime_voice 段写进 Settings，做必要的类型转换。"""
    if not isinstance(data, dict):
        return settings
    for key, value in data.items():
        if value is None or not hasattr(settings, key):
            continue
        try:
            if key == "ring_seconds":
                setattr(settings, key, max(0.0, float(value)))
            elif key == "preload_rounds":
                setattr(settings, key, max(0, min(int(value), 20)))
            elif key == "prefetch_delay":
                setattr(settings, key, max(0.0, float(value)))
            elif key in ("memory_enabled", "ringback", "enable_music", "verbose"):
                setattr(settings, key, bool(value))
            elif key in ("input_device", "output_device"):
                setattr(settings, key, _parse_device(value))
            else:
                setattr(settings, key, value)
        except (TypeError, ValueError):
            continue
    return settings
