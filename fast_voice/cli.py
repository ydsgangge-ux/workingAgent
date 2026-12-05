"""命令行入口：python -m fast_voice

用本地声卡测试快速语音：VAD 判停 → STT → 流式 LLM → 句级 TTS。
"""

from __future__ import annotations

import argparse
import asyncio

from fast_voice.config import load_settings


def main() -> None:
    parser = argparse.ArgumentParser(description="快速语音（级联流式）")
    parser.add_argument("--vad", type=float, help="VAD 能量阈值，默认 350")
    parser.add_argument("--silence", type=float, help="静音判停秒数，默认 0.5")
    parser.add_argument("--min-speech", type=float, help="最短说话秒数，默认 0.25")
    parser.add_argument("--filler", type=str, help="等待时的填充语，留空关闭")
    parser.add_argument("--no-memory", action="store_true", help="不读写记忆库")
    parser.add_argument("--list-devices", action="store_true", help="列出音频设备")
    parser.add_argument("--input-device", help="输入设备编号或名称")
    parser.add_argument("--output-device", help="输出设备编号或名称")
    args = parser.parse_args()

    if args.list_devices:
        from realtime_voice.audio import format_devices

        print(format_devices())
        return

    settings = load_settings()
    if args.vad is not None:
        settings.vad_threshold = args.vad
    if args.silence is not None:
        settings.silence_seconds = args.silence
    if args.min_speech is not None:
        settings.min_speech_seconds = args.min_speech
    if args.filler is not None:
        settings.filler = args.filler
    if args.no_memory:
        settings.memory_enabled = False
    if args.input_device is not None:
        settings.main["_input_device"] = args.input_device
    if args.output_device is not None:
        settings.main["_output_device"] = args.output_device

    from fast_voice.pipeline import FastVoiceSession
    from realtime_voice.audio import AudioIO

    def _device(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return value

    audio = AudioIO(
        _device(settings.main.get("_input_device")),
        _device(settings.main.get("_output_device")),
    )

    def on_event(kind: str, text: str) -> None:
        if kind == "user":
            print(f"\n你：{text}")
        elif kind == "ai":
            print(f"\nAI：{text}")
        elif kind == "error":
            print(f"\n[错误] {text}")
        else:
            print(f"[快速语音] {text}")

    session = FastVoiceSession(settings, audio=audio, on_event=on_event)
    try:
        asyncio.run(session.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
