"""快速语音里的 HomeAssistant 快捷指令。

只处理常用、低风险的家居指令，命中就直接调现有 HA 工具，
不再走完整 Agent；没命中就交给普通对话。
"""

from __future__ import annotations

import re
from typing import Optional

from fast_voice.config import FastSettings

_SCENES = {
    "sleep": ("晚安", "睡觉", "我要睡了", "睡眠模式", "困了"),
    "morning": ("早上好", "早安", "起床", "晨间模式"),
    "focus": ("专注", "工作模式", "学习模式"),
}
_ROOMS = ("客厅", "卧室", "主卧", "次卧", "书房", "餐厅", "厨房", "卫生间", "阳台", "儿童房")
_QUERY = ("吗", "么", "多少", "几度", "状态", "开着没", "关着没", "开着吗", "关着吗")


def _ha_ready() -> bool:
    try:
        from engine.tools import _get_ha

        ha = _get_ha() or {}
        return bool(ha.get("base_url") and ha.get("token"))
    except Exception:
        return False


def _devices() -> dict:
    try:
        from engine.tools import _get_ha

        ha = _get_ha()
        return ((ha or {}).get("devices") or {})
    except Exception:
        return {}


def _pick(settings: FastSettings, attr: str, domain: str, names) -> str:
    explicit = str(getattr(settings, attr, "") or "").strip()
    if explicit:
        return explicit
    devices = _devices()
    for name in names:
        if name in devices:
            return name
    for name, entity in devices.items():
        if str(entity).startswith(domain + "."):
            return name
    return names[0]


def _name_in_text(text: str, domain: str, fallback: str) -> str:
    for name, entity in _devices().items():
        if str(entity).startswith(domain + ".") and name in text:
            return name
    return fallback


def _light_device(text: str, settings: FastSettings) -> str:
    for room in _ROOMS:
        if room + "灯" in text:
            return room + "灯"
    for name in ("台灯", "床头灯", "落地灯", "吸顶灯", "吊灯"):
        if name in text:
            return name
    fallback = _pick(settings, "ha_default_light", "light", ("客厅灯", "客厅的灯", "主灯"))
    return _name_in_text(text, "light", fallback)


def _climate_device(text: str, settings: FastSettings) -> str:
    fallback = _pick(settings, "ha_default_climate", "climate", ("空调", "客厅空调", "主卧空调"))
    return _name_in_text(text, "climate", fallback)


def _cover_device(text: str, settings: FastSettings) -> str:
    fallback = _pick(settings, "ha_default_cover", "cover", ("窗帘", "客厅窗帘", "主卧窗帘"))
    return _name_in_text(text, "cover", fallback)


def _result(data) -> str:
    if not isinstance(data, dict):
        return ""
    if data.get("ok") is False:
        return "没成功：" + str(data.get("error") or data.get("message") or "未知错误")
    return str(data.get("message") or "").strip()


def _scene(text: str) -> Optional[str]:
    for scene, words in _SCENES.items():
        if any(word in text for word in words):
            return scene
    return None


def _percent(text: str) -> Optional[int]:
    for pattern in (r"(\d{1,3})\s*%", r"百分之\s*(\d{1,3})", r"开到\s*(\d{1,3})", r"调到\s*(\d{1,3})"):
        match = re.search(pattern, text)
        if match:
            value = int(match.group(1))
            if 0 <= value <= 100:
                return value
    return None


def _temperature(text: str) -> Optional[int]:
    for pattern in (r"(\d{2})\s*(?:度|℃)", r"调到\s*(\d{2})", r"设置\s*(\d{2})"):
        match = re.search(pattern, text)
        if match:
            value = int(match.group(1))
            if 16 <= value <= 32:
                return value
    return None


def _state(text: str, settings: FastSettings) -> Optional[str]:
    if not any(word in text for word in _QUERY):
        return None
    from engine.tools import ha_get_state

    if "灯" in text:
        return _result(ha_get_state(_light_device(text, settings)))
    if "空调" in text:
        return _result(ha_get_state(_climate_device(text, settings)))
    if "窗帘" in text:
        return _result(ha_get_state(_cover_device(text, settings)))
    return None


def try_home_command(text: str, settings: FastSettings) -> Optional[str]:
    """命中家居指令返回一句可直接播报的话；没命中返回 None。"""
    text = re.sub(r"\s+", "", text or "")
    if not text:
        return None

    scene = _scene(text)
    if scene:
        if not _ha_ready():
            return None
        from engine.tools import ha_scene

        return _result(ha_scene(scene))

    if not _ha_ready():
        if any(word in text for word in ("灯", "空调", "窗帘")):
            return "HomeAssistant 还没配置，请先在系统设置里填 HA 地址和 Token。"
        return None

    state = _state(text, settings)
    if state is not None:
        return state

    if "灯" in text and any(word in text for word in ("开", "关", "调", "亮", "暗")):
        from engine.tools import ha_light_control

        device = _light_device(text, settings)
        percent = _percent(text)
        if "关" in text:
            return _result(ha_light_control(device=device, action="off"))
        if percent is not None:
            return _result(
                ha_light_control(device=device, action="brightness", brightness=percent)
            )
        if any(word in text for word in ("调暗", "暗一点", "暗点", "暗一些")):
            return _result(
                ha_light_control(device=device, action="brightness", brightness=30)
            )
        if any(word in text for word in ("调亮", "亮一点", "亮点", "亮一些")):
            return _result(
                ha_light_control(device=device, action="brightness", brightness=80)
            )
        if "开" in text or "亮" in text:
            return _result(ha_light_control(device=device, action="on"))
        return None

    if "空调" in text and any(word in text for word in ("开", "关", "度", "调")):
        from engine.tools import ha_climate_control

        device = _climate_device(text, settings)
        if "关" in text:
            return _result(ha_climate_control(device=device, action="off"))
        temperature = _temperature(text)
        mode = None
        if "制热" in text or "暖气" in text:
            mode = "heat"
        elif "送风" in text:
            mode = "fan_only"
        elif "自动" in text:
            mode = "auto"
        if temperature is not None:
            return _result(
                ha_climate_control(
                    device=device,
                    action="on",
                    temperature=temperature,
                    mode=mode or "cool",
                )
            )
        if "开" in text:
            return _result(ha_climate_control(device=device, action="on", mode=mode or "cool"))
        return None

    if "窗帘" in text and any(word in text for word in ("开", "关", "拉", "合", "闭")):
        from engine.tools import ha_cover_control

        device = _cover_device(text, settings)
        percent = _percent(text)
        if percent is not None:
            return _result(
                ha_cover_control(device=device, action="position", position=percent)
            )
        if any(word in text for word in ("关", "拉上", "合上", "闭合")):
            return _result(ha_cover_control(device=device, action="close"))
        if any(word in text for word in ("开", "拉开", "打开")):
            return _result(ha_cover_control(device=device, action="open"))
        return None

    return None
