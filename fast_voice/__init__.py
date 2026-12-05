"""快速语音（级联流式）模块。"""

from fast_voice.config import FastSettings, load_settings, save_settings
from fast_voice.pipeline import FastVoiceSession

__all__ = ["FastSettings", "FastVoiceSession", "load_settings", "save_settings"]
