"""麦克风采集与扬声器播放（sounddevice）。

输入：16kHz / 单声道 / int16，每 20ms 一块（320 采样 = 640 字节）。
输出：24kHz / 单声道 / int16 PCM（与 session.create 的配置一致）。
"""

from __future__ import annotations

import queue
import threading
import time
from typing import Optional

try:
    import sounddevice as sd
except ImportError:  # 允许在没装 sounddevice 时仍能看 --help
    sd = None

from .config import Device

MIC_RATE = 16000
MIC_BLOCK = 320          # 20ms
SPK_RATE = 24000


class AudioIO:
    def __init__(self, input_device: Device = None, output_device: Device = None):
        self.input_device = input_device
        self.output_device = output_device
        self.mic_queue: "queue.Queue[bytes]" = queue.Queue(maxsize=32)
        self._play_queue: "queue.Queue[Optional[bytes]]" = queue.Queue()
        self._running = False
        self._mic_stream = None
        self._spk_stream = None
        self._play_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if sd is None:
            raise RuntimeError("缺少 sounddevice，请先执行：pip install sounddevice")
        self._running = True
        self._mic_stream = sd.InputStream(
            samplerate=MIC_RATE,
            channels=1,
            dtype="int16",
            blocksize=MIC_BLOCK,
            device=self.input_device,
            callback=self._on_mic,
        )
        self._spk_stream = sd.RawOutputStream(
            samplerate=SPK_RATE,
            channels=1,
            dtype="int16",
            device=self.output_device,
        )
        self._mic_stream.start()
        self._spk_stream.start()
        self._play_thread = threading.Thread(target=self._play_worker, daemon=True)
        self._play_thread.start()

    def _on_mic(self, indata, frames, time_info, status) -> None:
        if not self._running:
            return
        data = indata.tobytes()
        try:
            self.mic_queue.put_nowait(data)
        except queue.Full:
            # 延迟过大时丢掉最旧的一块，保证实时性
            try:
                self.mic_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.mic_queue.put_nowait(data)
            except queue.Full:
                pass

    def _play_worker(self) -> None:
        while self._running:
            try:
                data = self._play_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if data is None:
                break
            try:
                self._spk_stream.write(data)
            except Exception:
                break

    def play(self, data: bytes) -> None:
        if self._running and data:
            self._play_queue.put(data)

    def clear_playback(self) -> None:
        """用户开口时清掉还没播完的 AI 音频，模拟打断。"""
        while True:
            try:
                self._play_queue.get_nowait()
            except queue.Empty:
                return

    def stop(self) -> None:
        self._running = False
        try:
            self._play_queue.put_nowait(None)
        except queue.Full:
            pass
        for stream in (self._mic_stream, self._spk_stream):
            if stream is None:
                continue
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass
        if self._play_thread is not None:
            self._play_thread.join(timeout=1.0)
        self._mic_stream = None
        self._spk_stream = None
        self._play_thread = None


def play_ringback(duration: float, device=None) -> None:
    """响铃音：一声 440Hz 短鸣 + 静音，重复到接近 duration。"""
    duration = max(0.0, float(duration))
    if duration <= 0:
        return
    if sd is None:
        time.sleep(duration)
        return
    try:
        import numpy as np

        rate = 24000
        t = np.arange(int(rate * 0.35)) / rate
        beep = (0.15 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
        pattern = np.concatenate(
            [beep, np.zeros(int(rate * 0.65), dtype=np.float32)]
        )
        repeats = max(1, int(duration))
        sd.play(np.tile(pattern, repeats), rate, device=device)
        sd.wait()
        remaining = duration - repeats
        if remaining > 0:
            time.sleep(remaining)
    except Exception:
        time.sleep(duration)


def format_devices() -> str:
    if sd is None:
        return "缺少 sounddevice，无法列出设备"
    lines = []
    default_in, default_out = sd.default.device
    for index, info in enumerate(sd.query_devices()):
        marks = []
        if index == default_in:
            marks.append("默认输入")
        if index == default_out:
            marks.append("默认输出")
        mark = f"  [{'/'.join(marks)}]" if marks else ""
        lines.append(
            f"{index:>2}  {info['name']}  "
            f"in={info['max_input_channels']} out={info['max_output_channels']}{mark}"
        )
    return "\n".join(lines)
