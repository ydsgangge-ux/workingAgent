"""独立实时语音模块（豆包 Seeduplex）。

与主程序代码隔离：不导入 ui / hardware，也不修改 engine 代码；
只读写既有的 memory.db 和 personality.json。
"""

__all__ = ["Settings", "load_settings", "RealtimeVoiceClient"]

from .config import Settings, load_settings  # noqa: E402
from .client import RealtimeVoiceClient  # noqa: E402
