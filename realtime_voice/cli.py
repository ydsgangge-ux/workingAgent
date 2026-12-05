"""实时语音模块命令行入口。

示例：
  python -m realtime_voice --list-devices
  python -m realtime_voice --api-key sk-xxx
  python -m realtime_voice --ring 3 --voice zh_female_vv_uranus_bigtts
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Optional

from .audio import format_devices
from .client import RealtimeVoiceClient
from .config import load_settings


def _device_value(value: Optional[str]):
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m realtime_voice",
        description="豆包 Seeduplex 实时语音独立模块（读写 memory.db，不改主程序代码）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "音色示例（官方保证唱歌效果的 4 个）：\n"
            "  Vivi 2.0   zh_female_vv_uranus_bigtts（默认）\n"
            "  小何 2.0   zh_female_xiaohe_uranus_bigtts\n"
            "  云舟 2.0   zh_male_m191_uranus_bigtts\n"
            "  小天 2.0   zh_male_taocheng_uranus_bigtts\n"
            "  甜美桃子 2.0  zh_female_tianmeitaozi_uranus_bigtts（不在唱歌保证名单）\n"
        ),
    )
    parser.add_argument("--config", help="配置文件路径，默认 realtime_voice/config.json")
    parser.add_argument("--api-key", help="火山引擎语音控制台 API Key（也可用 VOLC_SPEECH_API_KEY）")
    parser.add_argument("--voice", help="音色 ID，默认 zh_female_vv_uranus_bigtts")
    parser.add_argument("--model", help="模型版本，默认 1.2.6.1")
    parser.add_argument("--instructions", help="系统提示词/人格设定")
    parser.add_argument("--greeting", help='接通后的第一句话，例如 "喂，我在。"')
    parser.add_argument("--no-greeting", action="store_true", help="接通后不主动打招呼")
    parser.add_argument("--ring", type=float, help="响铃等待秒数，默认 2；0 表示秒接")
    parser.add_argument("--no-ringback", action="store_true", help="响铃时不播放回铃音")
    parser.add_argument("--no-music", action="store_true", help="关闭唱歌能力（enable_music）")
    parser.add_argument("--no-memory", action="store_true", help="不接 memory.db，纯语音")
    parser.add_argument("--db-path", help="memory.db 路径，默认 %%APPDATA%%\\workingAgent\\memory.db")
    parser.add_argument("--personality", help="personality.json 路径")
    parser.add_argument("--user-id", help="记忆库里的 user_id；不填自动取对话最多的账号")
    parser.add_argument("--user-name", help="记忆库里的 user_name")
    parser.add_argument("--preload-rounds", type=int, help="预载最近多少轮对话，默认 20，最大 20")
    parser.add_argument("--input-device", help="输入设备编号或名称片段")
    parser.add_argument("--output-device", help="输出设备编号或名称片段")
    parser.add_argument("--list-devices", action="store_true", help="列出音频设备后退出")
    parser.add_argument("--verbose", action="store_true", help="打印原始事件与用量")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_devices:
        print(format_devices())
        return 0

    settings = load_settings(Path(args.config) if args.config else None)

    if args.api_key:
        settings.api_key = args.api_key
    if args.voice:
        settings.voice = args.voice
    if args.model:
        settings.model = args.model
    if args.instructions:
        settings.instructions = args.instructions
    if args.greeting is not None:
        settings.greeting = args.greeting
    if args.no_greeting:
        settings.greeting = ""
    if args.ring is not None:
        settings.ring_seconds = max(0.0, args.ring)
    if args.no_music:
        settings.enable_music = False
    if args.no_ringback:
        settings.ringback = False
    if args.no_memory:
        settings.memory_enabled = False
    if args.db_path:
        settings.db_path = args.db_path
    if args.personality:
        settings.personality_path = args.personality
    if args.user_id:
        settings.user_id = args.user_id
    if args.user_name:
        settings.user_name = args.user_name
    if args.preload_rounds is not None:
        settings.preload_rounds = max(0, min(args.preload_rounds, 20))
    if args.input_device:
        settings.input_device = _device_value(args.input_device)
    if args.output_device:
        settings.output_device = _device_value(args.output_device)
    if args.verbose:
        settings.verbose = True

    if not settings.api_key:
        parser.error(
            "缺少 API Key：请用 --api-key、环境变量 VOLC_SPEECH_API_KEY，"
            "或写入 realtime_voice/config.json"
        )

    client = RealtimeVoiceClient(settings)
    try:
        asyncio.run(client.run())
    except KeyboardInterrupt:
        print("\n[挂断]")
    except Exception as exc:
        print(f"[启动失败] {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
