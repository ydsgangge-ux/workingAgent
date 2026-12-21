"""快速语音（级联流式）会话。

链路：VAD 判停 → 整段 STT → 流式 LLM → 句级 TTS → 边合成边播放。
目标是把“用户说完到第一声回应”压到 1 秒左右，不追求全双工。
"""

from __future__ import annotations

import asyncio
import io
import queue as thread_queue
import threading
import wave
from typing import Any, Dict, List, Optional

import numpy as np

from fast_voice.asr import create_streaming_asr
from fast_voice.config import FastSettings, load_settings
from fast_voice.llm_stream import iter_stream
from fast_voice.memory import (
    detect_memory_intent,
    memory_query,
    pick_filler,
    submit_write,
)
from fast_voice.speaker import StreamingSpeaker
from realtime_voice.audio import AudioIO
from realtime_voice.memory_bridge import MemoryBridge

MIC_RATE = 16000
CHUNK_SECONDS = 0.02
SENTENCE_END = "。！？!?；;\n"


def _device(value):
    if value is None or str(value).strip() in ("", "-1"):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return str(value).strip()


class FastVoiceSession:
    def __init__(self, settings: Optional[FastSettings] = None,
                 audio=None, on_event=None, agent=None):
        self.s = settings or load_settings()
        self._agent = agent
        self.audio = (
            audio
            if audio is not None
            else AudioIO(
                input_device=_device(self.s.input_device),
                output_device=_device(self.s.output_device),
            )
        )
        self._on_event = on_event
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop = asyncio.Event()
        self._turns: List[Dict[str, str]] = []
        self._history: List[Dict[str, str]] = []
        self._system = ""
        self._reply_task: Optional[asyncio.Task] = None
        self._speaker: Optional[StreamingSpeaker] = None
        self._asr = None
        self._asr_live = False
        self._speaking = False
        self._speech = bytearray()
        self._preroll: List[bytes] = []
        self._silence_chunks = 0
        self._voiced_chunks = 0
        self._noise_floor = 250.0
        self._vad_threshold = float(self.s.vad_threshold)
        self._voice_run = 0
        self._level_tick = 0
        self._written = False
        self._last_filler = ""

        self.memory = MemoryBridge(
            personality_path=None,
            user_id=self.s.user_id,
            user_name=self.s.user_name,
            enabled=self.s.memory_enabled,
            preload_rounds=self.s.preload_rounds,
        )
        self._stt = None

    # ── 对外 ─────────────────────────────────────────
    def request_stop(self) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._stop.set)
        else:
            self._stop.set()

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            await self._prepare()
            self.audio.start()
            self._speaker = StreamingSpeaker(self.audio, self.s)
            self._emit("status", "快速语音已接通，直接说话即可")
            if self.s.greeting:
                self._speaker.say(self.s.greeting)

            while not self._stop.is_set():
                chunk = await self._next_chunk()
                if chunk:
                    await self._feed(chunk)
        finally:
            task = self._reply_task
            if task is not None and not task.done():
                task.cancel()
            if self._speaker is not None:
                self._speaker.close()
                self._speaker = None
            if self._asr is not None:
                self._asr.close()
                self._asr = None
            try:
                self.audio.stop()
            except Exception:
                pass
            await self._flush_memory()

    # ── 准备与收尾 ───────────────────────────────────
    async def _prepare(self) -> None:
        try:
            snapshot = await asyncio.to_thread(self.memory.load_snapshot)
            self._history = list(snapshot.dialog_context or [])
            self._system = (
                (snapshot.instructions or "你是一个自然、温柔的语音聊天伙伴。")
                + "\n这是快速语音通话，回答保持口语化、简短，1 到 3 句就够。"
                "不要使用 Markdown、列表或表情符号。"
                "不要输出括号里的动作、表情、笑声或音效描述，例如（笑）、（叹气）、*微笑*；"
                "只输出真正要说的话。"
            )
            if self.s.user_id == "" and snapshot.user_id:
                self.memory.user_id = snapshot.user_id
            if self.s.user_name == "" and snapshot.user_name:
                self.memory.user_name = snapshot.user_name
            self._emit(
                "status",
                f"已载入 {snapshot.rounds} 轮历史" if snapshot.rounds else "新通话",
            )
            self.memory.warmup()
        except Exception as exc:
            print(f"[快速语音/记忆] 准备失败：{exc}")
            self._system = (
                "你是一个自然、温柔的语音聊天伙伴。用口语化中文简短回答。"
                "不要使用 Markdown、列表或表情符号，也不要输出（笑）、（叹气）、*微笑*"
                "这类动作或表情描述，只输出真正要说的话。"
            )

        try:
            from engine.stt_engine import STTEngine

            self._stt = STTEngine(self.s.main)
        except Exception as exc:
            print(f"[快速语音/STT] 初始化失败：{exc}")
            self._stt = None

        self._asr = create_streaming_asr(self.s)

    async def _flush_memory(self) -> None:
        if self._written or not self.s.memory_enabled or not self._turns:
            return
        self._written = True
        try:
            # 交给后台线程评估、压缩并写回，挂断立即返回
            submit_write(self.memory, self._turns)
            print("[快速语音/记忆] 已提交后台整理")
        except Exception as exc:
            print(f"[快速语音/记忆] 提交失败：{exc}")

    # ── 麦克风与 VAD ─────────────────────────────────
    async def _next_chunk(self) -> Optional[bytes]:
        q = self.audio.mic_queue
        try:
            return await asyncio.to_thread(q.get, True, 0.25)
        except thread_queue.Empty:
            return None

    def _is_voice(self, chunk: bytes) -> bool:
        if not chunk:
            return False
        samples = np.frombuffer(chunk, dtype=np.int16)
        if samples.size == 0:
            return False
        rms = float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))
        busy = self._reply_task is not None and not self._reply_task.done()
        if not self._speaking and not busy:
            # 空闲时跟踪环境噪声，阈值跟着抬，避免风扇/空调被当成说话
            self._noise_floor = 0.92 * self._noise_floor + 0.08 * rms
            floor = max(150.0, min(self._noise_floor * 1.6, 2500.0))
            self._vad_threshold = max(float(self.s.vad_threshold), floor)
        threshold = self._vad_threshold
        if busy:
            # AI 正在说话时提高打断门槛，降低扬声器回声误触发
            threshold = max(threshold, self._noise_floor * 3.0)
        if rms >= threshold:
            self._voice_run += 1
        else:
            self._voice_run = 0
        self._level_tick += 1
        if self._level_tick >= 25:
            self._level_tick = 0
            self._emit("level", f"{int(rms)} / {int(self._vad_threshold)}")
        return self._voice_run >= 2

    async def _feed(self, chunk: bytes) -> None:
        voice = self._is_voice(chunk)

        if not self._speaking:
            self._preroll.append(chunk)
            if len(self._preroll) > 6:
                self._preroll.pop(0)
            if not voice:
                return

            self._speaking = True
            self._speech = bytearray()
            asr = self._asr
            asr_ready = bool(asr is not None and asr.start())
            self._asr_live = asr_ready
            for item in self._preroll:
                self._speech += item
                if asr_ready:
                    asr.push(item)
            self._preroll.clear()
            self._silence_chunks = 0
            self._voiced_chunks = 1

            if (
                self.s.interrupt
                and self._reply_task is not None
                and not self._reply_task.done()
            ):
                await self._barge_in()
            self._emit("status", "（在听）")
            return

        self._speech += chunk
        if self._asr_live:
            self._asr.push(chunk)
        if voice:
            self._voiced_chunks += 1
            self._silence_chunks = 0
        else:
            self._silence_chunks += 1

        if self._silence_chunks * CHUNK_SECONDS < self.s.silence_seconds:
            return

        pcm = bytes(self._speech)
        self._speaking = False
        self._speech.clear()
        self._silence_chunks = 0
        voiced = self._voiced_chunks
        self._voiced_chunks = 0
        if voiced * CHUNK_SECONDS < self.s.min_speech_seconds:
            if self._asr_live and self._asr is not None:
                self._asr.cancel()
            self._asr_live = False
            return

        stream_text = ""
        if self._asr_live and self._asr is not None:
            stream_text = await asyncio.to_thread(self._asr.finalize, 1.5)
            self._asr_live = False
        self._reply_task = asyncio.create_task(self._reply(pcm, stream_text))

    async def _barge_in(self) -> None:
        speaker = self._speaker
        if speaker is not None:
            speaker.cancel()
        else:
            try:
                self.audio.clear_playback()
            except Exception:
                pass
        task = self._reply_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self._reply_task = None
        if speaker is not None:
            self._speaker = StreamingSpeaker(self.audio, self.s)

    # ── 一轮回复 ─────────────────────────────────────
    async def _reply(self, pcm: bytes, stream_text: str = "") -> None:
        user_text = (stream_text or "").strip()
        if user_text:
            self._emit("status", "本地识别完成")
        else:
            if self._stt is None:
                self._emit("error", "语音识别未配置")
                return
            try:
                wav = _pcm_to_wav(pcm)
                result = await asyncio.to_thread(
                    self._stt.recognize_bytes, wav, "wav"
                )
            except Exception as exc:
                self._emit("error", f"识别失败：{exc}")
                return
            user_text = str((result or {}).get("text") or "").strip()

        if not user_text:
            self._emit("status", "没听清，请再说一遍")
            return

        self._emit("user", user_text)
        self._turns.append({"role": "user", "text": user_text})
        source = "本地流式" if stream_text else "整段识别"
        print(f"[快速语音] 用户（{self.s.mode}/{source}）：{user_text}")

        if self.s.mode == "agent":
            if self._agent is not None:
                await self._reply_agent(user_text)
                return
            self._emit("status", "未拿到 Agent，改用快速对话")

        if self.s.mode not in ("agent",):
            try:
                from fast_voice.home import try_home_command

                home_reply = await asyncio.to_thread(
                    try_home_command, user_text, self.s
                )
            except Exception as exc:  # noqa: BLE001
                print(f"[快速语音/HA] 快捷指令失败：{exc}")
                home_reply = None
            if home_reply:
                print(f"[快速语音/HA] 命中快捷指令：{home_reply}")
                self._emit("ai", home_reply)
                self._turns.append({"role": "assistant", "text": home_reply})
                self._say(home_reply)
                return

        # 问到“记不记得”时：先播一句过渡语，同时后台检索记忆
        intent = self.s.memory_enabled and detect_memory_intent(user_text)
        memory_block = ""
        if intent:
            filler = pick_filler(self._last_filler)
            self._last_filler = filler
            print(f"[快速语音/记忆] 触发回忆，先播过渡语：{filler}")
            retrieve_task = asyncio.create_task(
                asyncio.to_thread(self.memory.search, memory_query(user_text))
            )
            self._say(filler)
            try:
                memory_block = await asyncio.wait_for(retrieve_task, timeout=8.0)
            except Exception as exc:  # noqa: BLE001
                print(f"[快速语音/记忆] 检索失败：{exc}")
            if memory_block:
                print(f"[快速语音/记忆] 检索结果：\n{memory_block}")
            else:
                print("[快速语音/记忆] 未检索到相关内容")
            self._emit("status", "查了一下记忆")

        messages = self._build_messages(user_text, memory_block)
        reply_parts: List[str] = []
        buf = ""
        first_delta = asyncio.Event()
        filler_task = (
            None if intent else asyncio.create_task(self._maybe_filler(first_delta))
        )

        try:
            async for kind, value in self._llm_stream(messages):
                if kind == "error":
                    print(f"[快速语音/LLM] 失败：{value}")
                    self._emit("error", value)
                    self._say("抱歉，我这边网络不太顺，再说一次好吗？")
                    return
                if kind == "done":
                    break
                if not value:
                    continue
                if not first_delta.is_set():
                    first_delta.set()
                    if filler_task is not None:
                        filler_task.cancel()
                buf += value
                reply_parts.append(value)
                while True:
                    sentence, buf = _take_sentence(buf)
                    if not sentence:
                        break
                    self._say(sentence)
            if buf.strip():
                self._say(buf.strip())
        except asyncio.CancelledError:
            if filler_task is not None:
                filler_task.cancel()
            raise
        finally:
            if filler_task is not None:
                filler_task.cancel()

        full_text = "".join(reply_parts).strip()
        if full_text:
            print(f"[快速语音] AI：{full_text}")
            self._turns.append({"role": "assistant", "text": full_text})
            self._emit("ai", full_text)

    def _build_messages(self, user_text: str, memory_block: str = "") -> List[Dict[str, str]]:
        system_content = self._system
        if memory_block:
            system_content += "\n\n【记忆检索结果】\n" + memory_block
        messages: List[Dict[str, str]] = [
            {"role": "system", "content": system_content}
        ]
        for item in self._history:
            role = "assistant" if item.get("role") == "assistant" else "user"
            text = str(item.get("text") or "").strip()
            if text:
                messages.append({"role": role, "content": text[:1000]})
        for turn in self._turns[:-1]:
            role = "assistant" if turn.get("role") == "assistant" else "user"
            text = str(turn.get("text") or "").strip()
            if text:
                messages.append({"role": role, "content": text})
        messages.append({"role": "user", "content": user_text})
        return messages

    async def _llm_stream(self, messages: List[Dict[str, str]]):
        q: asyncio.Queue = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def worker():
            try:
                for delta in iter_stream(
                    messages,
                    self.s.main,
                    max_tokens=self.s.max_tokens,
                    temperature=self.s.temperature,
                ):
                    loop.call_soon_threadsafe(q.put_nowait, ("delta", delta))
            except Exception as exc:
                loop.call_soon_threadsafe(q.put_nowait, ("error", str(exc)))
            finally:
                loop.call_soon_threadsafe(q.put_nowait, ("done", None))

        threading.Thread(target=worker, daemon=True).start()
        while True:
            kind, value = await q.get()
            yield kind, value
            if kind in ("done", "error"):
                return

    # ── 播报 ─────────────────────────────────────────
    def _say(self, text: str) -> None:
        speaker = self._speaker
        if speaker is not None:
            print(f"[快速语音/TTS] {text}")
            speaker.say(text)

    async def _reply_agent(self, user_text: str) -> None:
        self._emit("status", "全能模式：处理中…")
        try:
            result = await asyncio.to_thread(self._agent.process, user_text)
        except Exception as exc:  # noqa: BLE001
            self._emit("error", f"Agent 处理失败：{exc}")
            return
        reply = str(
            (result or {}).get("response") or (result or {}).get("text") or ""
        ).strip()
        try:
            from engine.agent import strip_internal_markers
            reply = strip_internal_markers(reply).strip()
        except Exception:
            pass
        if not reply:
            self._emit("status", "Agent 没有返回内容")
            return
        print(f"[快速语音] AI（agent）：{reply}")
        self._emit("ai", reply)
        self._turns.append({"role": "assistant", "text": reply})
        for sentence in _split_reply(reply):
            self._say(sentence)

    async def _maybe_filler(self, first_delta: asyncio.Event) -> None:
        try:
            await asyncio.sleep(max(0.2, float(self.s.filler_delay)))
            if first_delta.is_set() or not self.s.filler:
                return
            if not first_delta.is_set():
                self._say(self.s.filler)
        except asyncio.CancelledError:
            pass

    # ── 事件 ─────────────────────────────────────────
    def _emit(self, kind: str, text: str = "") -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(kind, text)
        except Exception:
            pass


def _pcm_to_wav(pcm: bytes, rate: int = MIC_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def _take_sentence(buf: str):
    """从缓冲区取出一个适合 TTS 的短句。"""
    for index, char in enumerate(buf):
        if char in SENTENCE_END:
            return buf[: index + 1].strip(), buf[index + 1:]
    if len(buf) >= 40:
        for mark in ("，", ",", "、"):
            pos = buf.rfind(mark)
            if pos >= 10:
                return buf[: pos + 1].strip(), buf[pos + 1:]
        if len(buf) >= 60:
            return buf[:60].strip(), buf[60:]
    return "", buf


def _split_reply(text: str) -> List[str]:
    parts: List[str] = []
    buf = (text or "").strip()
    while buf:
        sentence, rest = _take_sentence(buf)
        if not sentence:
            parts.append(buf)
            break
        parts.append(sentence)
        buf = rest
    return [part for part in parts if part.strip()]
