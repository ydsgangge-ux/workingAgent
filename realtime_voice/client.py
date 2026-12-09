"""豆包实时语音 3.0（Seeduplex）客户端。

流程：响铃前预载人格/20 轮历史/近期记忆 → 建立会话 → 麦克风 20ms 上行 →
播放返回音频 → 中间结果预取记忆 → recall_memory 工具按需取用 → 挂断后写回记忆。
"""

from __future__ import annotations

import asyncio
import base64
import json
import queue as thread_queue
import sys
import time
import uuid
from typing import Any, Dict, List, Optional

import websockets

from .audio import AudioIO, play_ringback
from .config import Settings
from .memory_bridge import MemoryBridge

# ── 上行事件 ──────────────────────────────────────────────
EV_SESSION_CREATE = "session.create"
EV_SESSION_CLOSE = "session.close"
EV_AUDIO_APPEND = "input_audio_buffer.append"
EV_SPEECH_COMMIT = "speech_text_buffer.commit"
EV_ITEM_CREATE = "conversation.item.create"

# ── 下行事件 ──────────────────────────────────────────────
EV_SESSION_CREATED = "session.created"
EV_SESSION_UPDATED = "session.updated"
EV_SESSION_CLOSED = "session.closed"
EV_AUDIO_COMMITTED = "input_audio_buffer.committed"
EV_ASR_STARTED = "conversation.item.input_audio_transcription.started"
EV_ASR_DELTA = "conversation.item.input_audio_transcription.delta"
EV_ASR_COMPLETED = "conversation.item.input_audio_transcription.completed"
EV_ASR_FAILED = "conversation.item.input_audio_transcription.failed"
EV_TEXT_DELTA = "response.output_text.delta"
EV_TEXT_DONE = "response.output_text.done"
EV_AUDIO_STARTED = "response.output_audio.started"
EV_AUDIO_DELTA = "response.output_audio.delta"
EV_AUDIO_DONE = "response.output_audio.done"
EV_FUNCTION_CALL = "response.function_call_arguments.done"
EV_RESPONSE_CANCELED = "response.canceled"
EV_RESPONSE_DONE = "response.done"
EV_ERROR = "error"


def _yaml_safe(value: Any) -> Any:
    """火山 session.create 内部按 YAML 解析字符串，单个反斜杠会被当成转义符。

    Windows 路径（d:\\AB）、正则（\\d）、代码片段里的反斜杠都会触发
    “yaml: found unknown escape character”。这里把反斜杠加倍，
    YAML 解析后仍是原来的单个反斜杠，不改变实际内容。
    """
    if isinstance(value, str):
        return value.replace("\\", "\\\\")
    if isinstance(value, list):
        return [_yaml_safe(v) for v in value]
    if isinstance(value, dict):
        return {k: _yaml_safe(v) for k, v in value.items()}
    return value


class RealtimeVoiceClient:
    def __init__(self, settings: Settings, audio=None, on_event=None):
        self.s = settings
        self.ws = None
        # audio 需要提供 start/stop/mic_queue/play/clear_playback 接口：
        # 桌面端用本地 AudioIO，18767 用浏览器转发桥。
        self.audio = audio if audio is not None else AudioIO(
            settings.input_device, settings.output_device
        )
        self._on_event = on_event
        self._loop = None
        self._send_lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._event_seq = 0
        self._session_id = str(uuid.uuid4())
        self._asr_item = ""
        self._asr_buf = ""
        self._text_response = ""
        self._text_buf = ""
        self._last_saved_response = ""
        self._last_user_text = ""
        self._turns: List[Dict[str, str]] = []
        self._memory_written = False
        self._prefetch_task: Optional[asyncio.Task] = None
        self._prefetch: tuple = ("", "")
        self._prefetch_last_start = 0.0
        self.memory = MemoryBridge(
            db_path=settings.db_path or None,
            personality_path=settings.personality_path or None,
            user_id=settings.user_id,
            user_name=settings.user_name,
            enabled=settings.memory_enabled,
            preload_rounds=settings.preload_rounds,
        )
        self._snapshot = None
        self._instructions = settings.instructions

    # ── 对外 ─────────────────────────────────────────────
    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            await self._prepare_memory()

            if self.s.ring_seconds > 0:
                self._emit("status", f"响铃：{self.s.ring_seconds:g}秒后接通")
                print(f"[响铃] {self.s.ring_seconds:g}秒后接通（Ctrl+C 取消）")
                if self.s.ringback:
                    await asyncio.to_thread(
                        play_ringback, self.s.ring_seconds, self.s.output_device
                    )
                else:
                    await asyncio.sleep(self.s.ring_seconds)

            await self._connect()
            await self._create_session()
            self.audio.start()
            self._emit("status", "已接通，直接说话即可")
            print("[接通] 建议戴耳机；直接说话即可，Ctrl+C 挂断")
            if self.s.greeting:
                await self._say_greeting(self.s.greeting)

            receive_task = asyncio.create_task(self._receive_loop())
            mic_task = asyncio.create_task(self._mic_pump())
            await self._stop.wait()
            receive_task.cancel()
            mic_task.cancel()
            await asyncio.gather(receive_task, mic_task, return_exceptions=True)
        finally:
            self.audio.stop()
            await self._close()
            await self._flush_memory()

    async def _prepare_memory(self) -> None:
        if not self.s.memory_enabled:
            return
        try:
            self._snapshot = await asyncio.to_thread(self.memory.load_snapshot)
            if self._snapshot.instructions:
                self._instructions = self._snapshot.instructions
            if self._snapshot.rounds:
                msg = (
                    f"已载入 {self._snapshot.rounds} 轮历史"
                    f"（user={self._snapshot.user_id}）"
                )
                print(f"[记忆] {msg}")
                self._emit("status", msg)
            else:
                print("[记忆] 暂无历史对话，本次作为新通话")
                self._emit("status", "暂无历史对话，本次作为新通话")
            self.memory.warmup()
        except Exception as exc:
            print(f"[记忆] 准备失败，按纯语音继续：{exc}")
            self._snapshot = None

    async def _flush_memory(self) -> None:
        if not self.s.memory_enabled or self._memory_written or not self._turns:
            return
        self._memory_written = True
        try:
            count = await asyncio.wait_for(
                asyncio.to_thread(self.memory.write_call, list(self._turns)),
                timeout=20,
            )
            if count:
                print(f"[记忆] 已写回 {count} 轮通话")
        except Exception as exc:
            print(f"[记忆] 写回失败：{exc}")

    def _emit(self, kind: str, text: str = "") -> None:
        """把状态/文字回调给界面层（桌面弹窗、18767 网页）。"""
        if self._on_event is None:
            return
        try:
            self._on_event(kind, text)
        except Exception:
            pass

    def request_stop(self) -> None:
        """可从其它线程调用（GUI 挂断按钮）。"""
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._stop.set)
        else:
            self._stop.set()

    # ── 连接与会话 ────────────────────────────────────────
    @staticmethod
    def _connect_error_text(exc: Exception) -> str:
        """把 WebSocket 建连失败翻译成人能看懂的鉴权/网络错误。"""
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None)
        body = getattr(resp, "body", b"") or b""
        detail = ""
        try:
            if isinstance(body, (bytes, bytearray)):
                body = bytes(body).decode("utf-8", "replace")
            data = json.loads(body) if body else {}
            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, dict):
                detail = str(err.get("message") or err.get("type") or "")
                code = err.get("code")
                if code:
                    detail += f"（code {code}）"
            elif isinstance(err, str):
                detail = err
            elif isinstance(data, dict) and data.get("message"):
                detail = str(data["message"])
        except Exception:
            detail = ""
        logid = ""
        try:
            logid = resp.headers.get("X-Tt-Logid") or ""
        except Exception:
            pass

        if status == 401:
            text = "实时语音鉴权失败（HTTP 401）"
            if detail:
                text += f"：{detail}"
            text += ("。请确认使用的是火山引擎「语音技术」控制台的 API Key"
                     "（不是方舟/大模型的 Key），且 Key 未删除、账号已开通端到端实时语音")
        elif status == 403:
            text = "实时语音无权限（HTTP 403）"
            if detail:
                text += f"：{detail}"
        elif status:
            text = f"连接实时语音失败（HTTP {status}）"
            if detail:
                text += f"：{detail}"
        else:
            text = f"连接实时语音失败：{exc}"
        if logid:
            text += f"（Logid: {logid}）"
        return text

    async def _connect(self) -> None:
        if not self.s.api_key:
            raise RuntimeError(
                "缺少 API Key：请设置 VOLC_SPEECH_API_KEY，"
                "或写入 realtime_voice/config.json 的 api_key"
            )
        headers = {"X-Api-Key": self.s.api_key}
        common = {"ping_interval": None, "max_size": 16 * 1024 * 1024}
        try:
            try:
                # websockets >= 13 使用 additional_headers
                self.ws = await websockets.connect(
                    self.s.endpoint, additional_headers=headers, **common
                )
            except TypeError:
                # 兼容旧版 websockets
                self.ws = await websockets.connect(
                    self.s.endpoint, extra_headers=headers, **common
                )
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(self._connect_error_text(exc)) from exc
        print(f"[连接] {self.s.endpoint}")
        self._emit("status", "正在连接语音服务…")
        try:
            logid = self.ws.response_headers.get("X-Tt-Logid")
            if logid:
                print(f"[Logid] {logid}")
        except Exception:
            pass

    async def _create_session(self) -> None:
        session = {
            "id": self._session_id,
            "model": self.s.model,
            "instructions": self._instructions,
            "audio": {
                "input": {"format": {"type": "pcm", "rate": 16000}},
                "output": {
                    "format": {"type": "pcm_s16le", "rate": 24000},
                    "voice": self.s.voice,
                },
            },
            "tools": self._build_tools(),
        }
        dialog: Dict[str, Any] = {
            "extra": {
                "enable_music": bool(self.s.enable_music),
                "enable_loudness_norm": True,
            }
        }
        if self._snapshot and self._snapshot.dialog_context:
            dialog["dialog_context"] = self._snapshot.dialog_context
        extension = {"asr": {}, "tts": {}, "dialog": dialog}
        await self._send(
            _yaml_safe(
                {
                    "type": EV_SESSION_CREATE,
                    "event_id": self._next_event_id(),
                    "session": session,
                    "extension": extension,
                }
            )
        )

        while True:
            try:
                event = await asyncio.wait_for(self._recv_event(), timeout=20)
            except asyncio.TimeoutError:
                raise RuntimeError("session.create 超时：请检查网络、API Key 和音色 ID")
            event_type = event.get("type")
            if event_type == EV_SESSION_CREATED:
                self._session_id = event.get("session", {}).get("id") or self._session_id
                print(f"[会话] {self._session_id}")
                self._emit("status", "会话已建立")
                return
            if event_type == EV_ERROR:
                err = event.get("error") or event
                if "InvalidSpeaker" in str(err):
                    print(
                        "[提示] 音色 ID 无效，可试 zh_female_vv_jupiter_bigtts，"
                        "或用 --voice 指定其它音色"
                    )
                raise RuntimeError(f"session.create 失败：{err}")
            if self._handle_event(event):
                raise RuntimeError("会话在创建阶段被关闭")

    async def _say_greeting(self, text: str) -> None:
        await self._send(
            {
                "type": EV_SPEECH_COMMIT,
                "event_id": self._next_event_id(),
                "speech_id": str(uuid.uuid4()),
                "text": text,
            }
        )

    def _build_tools(self) -> List[Dict[str, Any]]:
        if not self.s.memory_enabled:
            return []
        return [
            {
                "type": "function",
                "name": "recall_memory",
                "description": (
                    "当用户提到过去发生的事、偏好、习惯、人物关系、约定，"
                    "或你需要长期记忆才能回答时调用。query 用简短关键词。"
                    "查不到就如实说不知道，不要编造。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "检索关键词，例如：生日、喜欢吃的、上次旅行",
                        }
                    },
                    "required": ["query"],
                },
            }
        ]

    async def _close(self) -> None:
        ws = self.ws
        if ws is None:
            return
        try:
            await self._send({"type": EV_SESSION_CLOSE, "event_id": self._next_event_id()})
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 3.0
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except Exception:
                    break
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "ignore")
                try:
                    event = json.loads(raw)
                except Exception:
                    continue
                if event.get("type") == EV_SESSION_CLOSED:
                    break
        except Exception:
            pass
        finally:
            try:
                await ws.close()
            except Exception:
                pass
            self.ws = None

    # ── 收发 ─────────────────────────────────────────────
    async def _send(self, event: Dict[str, Any]) -> None:
        if self.ws is None:
            return
        payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        async with self._send_lock:
            await self.ws.send(payload)

    async def _recv_event(self) -> Dict[str, Any]:
        raw = await self.ws.recv()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "ignore")
        return json.loads(raw)

    def _next_event_id(self) -> str:
        self._event_seq += 1
        return f"event_{self._event_seq}"

    async def _mic_pump(self) -> None:
        while not self._stop.is_set():
            try:
                data = self.audio.mic_queue.get_nowait()
            except thread_queue.Empty:
                await asyncio.sleep(0.005)
                continue
            await self._send(
                {
                    "type": EV_AUDIO_APPEND,
                    "audio": base64.b64encode(data).decode("ascii"),
                }
            )

    # ── 事件处理 ─────────────────────────────────────────
    async def _receive_loop(self) -> None:
        try:
            while True:
                event = await self._recv_event()
                if self.s.verbose and event.get("type") != EV_AUDIO_DELTA:
                    print(
                        f"[event] {json.dumps(event, ensure_ascii=False)[:400]}",
                        flush=True,
                    )
                if self._handle_event(event):
                    break
        except asyncio.CancelledError:
            raise
        except websockets.ConnectionClosed:
            print("\n[断开] 服务端连接已关闭")
            self._emit("status", "服务端连接已关闭")
        except Exception as exc:
            print(f"\n[错误] {exc}")
            self._emit("error", str(exc))
        finally:
            self._stop.set()

    def _handle_event(self, event: Dict[str, Any]) -> bool:
        event_type = event.get("type")

        if event_type == EV_SESSION_CREATED:
            self._session_id = event.get("session", {}).get("id") or self._session_id
            print(f"[会话] {self._session_id}")
            return False

        if event_type == EV_SESSION_UPDATED:
            if self.s.verbose:
                print("[会话] 配置已更新")
            return False

        if event_type == EV_SESSION_CLOSED:
            print("\n[挂断] 服务端已结束会话")
            self._emit("status", "服务端已结束通话")
            return True

        if event_type == EV_AUDIO_COMMITTED:
            if self.s.verbose:
                print("[音频] 一段输入已提交")
            return False

        if event_type == EV_ASR_STARTED:
            # 用户开口：立刻停掉本地还没播完的 AI 音频，模拟打断
            self.audio.clear_playback()
            self._asr_item = event.get("item_id", "")
            self._asr_buf = ""
            sys.stdout.write("\r[你] ")
            sys.stdout.flush()
            return False

        if event_type == EV_ASR_DELTA:
            item_id = event.get("item_id", "")
            if item_id != self._asr_item:
                self._asr_item = item_id
                self._asr_buf = ""
            self._asr_buf += event.get("delta", "")
            self._show_inline("[你] ", self._asr_buf)
            self._schedule_prefetch(self._asr_buf)
            return False

        if event_type == EV_ASR_COMPLETED:
            text = event.get("transcript") or event.get("text") or self._asr_buf
            sys.stdout.write("\r[你] " + text + "\n")
            sys.stdout.flush()
            self._asr_buf = ""
            self._last_user_text = text
            if text:
                self._turns.append({"role": "user", "text": text})
                self._emit("user", text)
                self._schedule_prefetch(text, immediate=True)
            return False

        if event_type == EV_ASR_FAILED:
            print("\n[识别失败] 没听清这一段")
            self._emit("status", "没听清这一段")
            return False

        if event_type == EV_TEXT_DELTA:
            response_id = event.get("response_id", "")
            if response_id != self._text_response:
                self._text_response = response_id
                self._text_buf = ""
            self._text_buf += event.get("delta", "")
            self._show_inline("[AI] ", self._text_buf)
            return False

        if event_type == EV_TEXT_DONE:
            text = event.get("text") or self._text_buf
            response_id = event.get("response_id", "")
            if text:
                sys.stdout.write("\r[AI] " + text + "\n")
                sys.stdout.flush()
                if response_id != self._last_saved_response:
                    self._last_saved_response = response_id
                    self._turns.append({"role": "assistant", "text": text})
                self._emit("ai", text)
            self._text_buf = ""
            return False

        if event_type == EV_AUDIO_STARTED:
            if self.s.verbose:
                print(f"[AI 说话] response={event.get('response_id')}")
            return False

        if event_type == EV_AUDIO_DELTA:
            delta = event.get("delta") or event.get("audio") or ""
            if delta:
                try:
                    self.audio.play(base64.b64decode(delta))
                except Exception:
                    pass
            return False

        if event_type == EV_AUDIO_DONE:
            return False

        if event_type == EV_FUNCTION_CALL:
            asyncio.create_task(self._handle_function_call(event))
            return False

        if event_type == EV_RESPONSE_CANCELED:
            self.audio.clear_playback()
            return False

        if event_type == EV_RESPONSE_DONE:
            if self.s.verbose and event.get("usage"):
                print(f"[用量] {event.get('usage')}")
            return False

        if event_type == EV_ERROR:
            err = event.get("error") or event
            print(f"\n[错误] {err}")
            self._emit("error", str(err))
            return True

        return False

    def _schedule_prefetch(self, text: str, immediate: bool = False) -> None:
        """用 ASR 中间结果提前检索，模型真调 recall_memory 时直接取缓存。"""
        if not self.s.memory_enabled or len(text.strip()) < 2:
            return
        now = time.monotonic()
        if immediate:
            if self._prefetch_task and not self._prefetch_task.done():
                self._prefetch_task.cancel()
        else:
            # 连续说话时不要每个 delta 都打断检索，最多 0.8 秒一次
            if self._prefetch_task and not self._prefetch_task.done():
                return
            if now - self._prefetch_last_start < 0.8:
                return
        self._prefetch_last_start = now
        try:
            self._prefetch_task = asyncio.create_task(
                self._prefetch_worker(text, immediate)
            )
        except RuntimeError:
            self._prefetch_task = None

    async def _prefetch_worker(self, text: str, immediate: bool) -> None:
        try:
            if not immediate:
                await asyncio.sleep(max(0.0, self.s.prefetch_delay))
            result = await asyncio.wait_for(
                asyncio.to_thread(self.memory.search, text), timeout=2.0
            )
            self._prefetch = (text, result)
            if self.s.verbose:
                print("[记忆] 预取完成")
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def _handle_function_call(self, event: Dict[str, Any]) -> None:
        items = event.get("items") or []
        outputs: List[Dict[str, Any]] = []
        for item in items:
            call_id = str(item.get("call_id") or item.get("id") or "")
            name = str(item.get("name") or "")
            raw_args = item.get("arguments")
            if isinstance(raw_args, dict):
                args = raw_args
            else:
                try:
                    args = json.loads(raw_args or "{}")
                except Exception:
                    args = {}
            query = str(args.get("query") or "").strip() or self._last_user_text
            result = await self._memory_lookup(query)
            if self.s.verbose:
                print(f"[记忆] {name}({query[:40]}) -> {len(result)} 字")
            outputs.append(
                {
                    "type": "message",
                    "role": "tool",
                    "call_id": call_id,
                    "content": [{"type": "input_text", "text": result}],
                }
            )
        if outputs:
            await self._send(
                {
                    "type": EV_ITEM_CREATE,
                    "event_id": self._next_event_id(),
                    "items": outputs,
                }
            )

    async def _memory_lookup(self, query: str) -> str:
        if not self.s.memory_enabled:
            return "（本次通话未启用长期记忆）"
        # 预取任务还在跑就等一小会儿，避免重复检索
        if self._prefetch_task and not self._prefetch_task.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(self._prefetch_task), timeout=0.6
                )
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        cached_query, cached_text = self._prefetch
        if cached_query and cached_text and (
            query in cached_query or cached_query in query
        ):
            return cached_text
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self.memory.search, query), timeout=2.0
            )
        except asyncio.TimeoutError:
            return "（记忆检索超时，先按当前对话自然回答，不要编造）"

    @staticmethod
    def _show_inline(prefix: str, text: str) -> None:
        sys.stdout.write("\r" + prefix + text)
        sys.stdout.flush()


class _SilentAudio:
    """测试用空音频设备：不碰声卡。"""

    def __init__(self):
        self.mic_queue = thread_queue.Queue()

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def play(self, data: bytes) -> None:
        pass

    def clear_playback(self) -> None:
        pass


def test_connection(api_key: str = "", model: str = "", voice: str = "",
                    endpoint: str = "", timeout: float = 15.0):
    """同步测试实时语音 API Key：建连 + session.create，不启动音频。

    返回 (是否成功, 给人看的说明)，可直接给设置页的“测试连接”按钮用。
    """
    from .config import load_settings

    if (api_key or "").strip():
        s = Settings()
        s.api_key = api_key.strip()
        if model:
            s.model = model
        if voice:
            s.voice = voice
        if endpoint:
            s.endpoint = endpoint
    else:
        s = load_settings()
    s.memory_enabled = False
    s.ring_seconds = 0
    s.ringback = False
    s.greeting = ""
    s.verbose = False

    async def _run():
        client = RealtimeVoiceClient(s, audio=_SilentAudio())
        try:
            await asyncio.wait_for(client._connect(), timeout=timeout)
            await asyncio.wait_for(client._create_session(), timeout=timeout)
            return True, f"连接成功（会话已建立，模型 {s.model}）"
        except asyncio.TimeoutError:
            return False, f"连接超时（{timeout:g} 秒）：请检查网络或服务状态"
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)
        finally:
            try:
                if client.ws is not None:
                    await client.ws.close()
            except Exception:
                pass

    try:
        return asyncio.run(_run())
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
