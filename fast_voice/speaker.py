"""句级并发合成 + 顺序播放。

LLM 每产出一句就丢给一个独立线程去流式合成；最多 3 句同时向 TTS
发请求，音频块按句子顺序交给播放器，先到的先播，后面的无缝接上。
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from typing import Optional

from fast_voice.config import FastSettings


class StreamingSpeaker:
    def __init__(self, audio, settings: FastSettings, max_workers: int = 3):
        self.audio = audio
        self.settings = settings
        self._slots = threading.Semaphore(max(1, int(max_workers)))
        self._queues: dict = {}
        self._next_index = 0
        self._submitted = 0
        self._played = 0
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._cancel = threading.Event()
        self._idle = threading.Event()
        self._player: Optional[threading.Thread] = None
        self._closed = False

    # ── 对外 ─────────────────────────────────────────
    def say(self, text: str) -> None:
        from fast_voice.tts import clean_for_speech

        text = clean_for_speech(text)
        if not text or self._closed or self._cancel.is_set():
            return
        with self._cond:
            index = self._next_index
            self._next_index += 1
            work_queue: "queue.Queue" = queue.Queue()
            self._queues[index] = work_queue
            self._submitted += 1
            self._idle.clear()
            self._ensure_player_locked()
            self._cond.notify_all()

        threading.Thread(
            target=self._synthesize,
            args=(index, text, work_queue),
            daemon=True,
            name=f"fv-tts-{index}",
        ).start()

    async def wait_idle(self, timeout: Optional[float] = None) -> None:
        if self._submitted == 0:
            return
        await asyncio.to_thread(self._idle.wait, timeout)

    def cancel(self) -> None:
        self._cancel.set()
        with self._cond:
            for work_queue in list(self._queues.values()):
                try:
                    work_queue.put_nowait(None)
                except Exception:
                    pass
            self._queues.clear()
            self._idle.set()
            self._cond.notify_all()
        try:
            self.audio.clear_playback()
        except Exception:
            pass

    def close(self) -> None:
        self._closed = True
        self.cancel()

    # ── 内部 ─────────────────────────────────────────
    def _ensure_player_locked(self) -> None:
        if self._player is None or not self._player.is_alive():
            self._player = threading.Thread(
                target=self._play_loop, daemon=True, name="fv-playback"
            )
            self._player.start()

    def _synthesize(self, index: int, text: str, work_queue: "queue.Queue") -> None:
        with self._slots:
            if self._cancel.is_set():
                work_queue.put(None)
                return
            try:
                from fast_voice.tts import iter_pcm

                for chunk in iter_pcm(text, self.settings):
                    if self._cancel.is_set():
                        break
                    if chunk:
                        work_queue.put(chunk)
            except Exception as exc:  # noqa: BLE001
                print(f"[快速语音/TTS] 第 {index + 1} 句合成失败：{exc}")
            finally:
                work_queue.put(None)

    def _play_loop(self) -> None:
        while True:
            with self._cond:
                while (
                    not self._cancel.is_set()
                    and not self._closed
                    and self._played >= self._submitted
                ):
                    self._idle.set()
                    self._cond.wait(timeout=0.5)
                if self._cancel.is_set() or self._closed:
                    return
                index = self._played
                work_queue = self._queues.get(index)

            if work_queue is None:
                time.sleep(0.01)
                continue

            while True:
                chunk = work_queue.get()
                if chunk is None:
                    break
                if self._cancel.is_set():
                    return
                try:
                    self.audio.play(chunk)
                except Exception as exc:
                    print(f"[快速语音/播放] {exc}")
                    break

            with self._cond:
                self._queues.pop(index, None)
                self._played += 1
                if self._played >= self._submitted:
                    self._idle.set()
