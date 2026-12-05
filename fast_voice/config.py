"""快速语音（级联流式）配置。

与全双工实时语音并存：LLM / STT / TTS 复用主配置，
只在 config.json 的 fast_voice 段保存 VAD 和播报偏好。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict

SECTION = "fast_voice"


@dataclass
class FastSettings:
    # VAD
    vad_threshold: float = 350.0
    silence_seconds: float = 0.5
    min_speech_seconds: float = 0.25
    interrupt: bool = True
    # 模式：fast=快速对话 + HA 快捷指令；agent=完整 Agent（全部工具，较慢）
    mode: str = "fast"
    ha_default_light: str = ""
    ha_default_climate: str = ""
    ha_default_cover: str = ""
    # LLM
    max_tokens: int = 300
    temperature: float = 0.7
    # TTS（留空则继承主配置）
    tts_voice: str = ""
    tts_rate: int = 0
    # 播报
    greeting: str = ""
    filler: str = "嗯"
    filler_delay: float = 0.9
    # 音频设备（留空=系统默认；数字=设备索引）
    input_device: str = ""
    output_device: str = ""
    # 记忆
    memory_enabled: bool = True
    preload_rounds: int = 10
    user_id: str = ""
    user_name: str = ""
    # 本地流式 ASR
    asr_backend: str = "auto"
    asr_model_dir: str = ""
    asr_num_threads: int = 2
    # 豆包云端实时 ASR（付费可选，留口子）
    asr_volc_api_key: str = ""
    asr_volc_endpoint: str = ""
    asr_volc_model: str = ""
    asr_volc_delay: str = "low"
    asr_volc_silence_ms: int = 500
    asr_volc_keywords: str = ""
    # 主配置快照（api_provider / api_keys / tts_* 等）
    main: Dict[str, Any] = field(default_factory=dict)


def _main_config() -> Dict[str, Any]:
    try:
        from desktop.config import load_config

        return load_config()
    except Exception:
        return {}


def load_settings() -> FastSettings:
    main = _main_config()
    settings = FastSettings(main=main)
    try:
        from realtime_voice.store import read_section

        data = read_section(SECTION)
    except Exception:
        data = {}

    for key, value in (data or {}).items():
        if value is None or not hasattr(settings, key):
            continue
        try:
            if key in ("vad_threshold", "filler_delay"):
                setattr(settings, key, float(value))
            elif key in ("silence_seconds", "min_speech_seconds", "temperature"):
                setattr(settings, key, float(value))
            elif key in ("max_tokens", "preload_rounds", "tts_rate", "asr_num_threads", "asr_volc_silence_ms"):
                setattr(settings, key, int(float(value)))
            elif key in ("interrupt", "memory_enabled"):
                setattr(settings, key, bool(value))
            else:
                setattr(settings, key, str(value))
        except (TypeError, ValueError):
            continue

    settings.preload_rounds = max(0, min(int(settings.preload_rounds), 20))
    return settings


def save_settings(values: Dict[str, Any]) -> None:
    from realtime_voice.store import write_section

    write_section(values, SECTION)
