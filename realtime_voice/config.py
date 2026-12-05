"""实时语音模块的配置加载。

优先级：代码默认值 < realtime_voice/config.json < 环境变量 < 命令行参数。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

DEFAULT_ENDPOINT = "wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue"
DEFAULT_MODEL = "1.2.6.1"

# Vivi 2.0：官方主推的 S2S 音色，也是文档里明确保证唱歌效果的 4 个音色之一。
# 其它可选：小何 2.0 / 云舟 2.0 / 小天 2.0 / 甜美桃子 2.0。
DEFAULT_VOICE = "zh_female_vv_uranus_bigtts"
DEFAULT_INSTRUCTIONS = (
    "你是一个自然、温柔的语音聊天伙伴。用口语化的中文回答，句子简短，"
    "像真人打电话一样。不要使用 Markdown、列表、括号说明或表情符号。"
)

Device = Optional[Union[int, str]]


@dataclass
class Settings:
    api_key: str = ""
    endpoint: str = DEFAULT_ENDPOINT
    model: str = DEFAULT_MODEL
    voice: str = DEFAULT_VOICE
    instructions: str = DEFAULT_INSTRUCTIONS
    greeting: str = "喂，我在。"
    ring_seconds: float = 2.0
    ringback: bool = True
    enable_music: bool = True
    memory_enabled: bool = True
    db_path: str = ""
    personality_path: str = ""
    user_id: str = ""
    user_name: str = ""
    preload_rounds: int = 20
    prefetch_delay: float = 0.35
    input_device: Device = None
    output_device: Device = None
    verbose: bool = False


def config_path() -> Path:
    return Path(__file__).with_name("config.json")


def _parse_device(value: str) -> Device:
    try:
        return int(value)
    except ValueError:
        return value


def load_settings(path: Optional[Union[str, Path]] = None) -> Settings:
    settings = Settings()

    # 1) 模块自己的 realtime_voice/config.json（旧配置，优先级最低）
    cfg_file = Path(path) if path else config_path()
    if cfg_file.exists():
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise RuntimeError(f"读取配置失败 {cfg_file}: {exc}") from exc
        for key, value in data.items():
            if value is not None and hasattr(settings, key):
                setattr(settings, key, value)

    # 2) 桌面端 / 18765 / 18767 共用的 config.json realtime_voice 段
    try:
        from .store import apply_to_settings, read_section

        apply_to_settings(settings, read_section())
    except Exception:
        pass

    env_map = {
        # 火山引擎语音控制台的 API Key（不是方舟/大模型的 Key）
        "VOLC_SPEECH_API_KEY": "api_key",
        "VOLC_API_KEY": "api_key",
        "VOLC_REALTIME_ENDPOINT": "endpoint",
        "VOLC_REALTIME_MODEL": "model",
        "VOLC_REALTIME_VOICE": "voice",
        "VOLC_REALTIME_INSTRUCTIONS": "instructions",
        "VOLC_REALTIME_GREETING": "greeting",
        "VOLC_REALTIME_RING": "ring_seconds",
        "VOLC_REALTIME_MEMORY": "memory_enabled",
        "VOLC_REALTIME_DB": "db_path",
        "VOLC_REALTIME_PERSONALITY": "personality_path",
        "VOLC_REALTIME_USER_ID": "user_id",
        "VOLC_REALTIME_USER_NAME": "user_name",
        "VOLC_REALTIME_INPUT_DEVICE": "input_device",
        "VOLC_REALTIME_OUTPUT_DEVICE": "output_device",
    }
    for env_name, attr in env_map.items():
        value = os.getenv(env_name)
        if value is None or value == "":
            continue
        if attr == "ring_seconds":
            settings.ring_seconds = float(value)
        elif attr == "memory_enabled":
            settings.memory_enabled = value.strip().lower() not in ("0", "false", "no")
        elif attr in ("input_device", "output_device"):
            setattr(settings, attr, _parse_device(value))
        else:
            setattr(settings, attr, value)

    return settings
