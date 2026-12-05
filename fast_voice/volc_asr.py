"""豆包（火山引擎）实时语音识别接入。

留给愿意为更好识别效果付费的用户：填 Key、把 asr_backend 设为 volc 即可。
协议：wss://openspeech.bytedance.com/api/v3/speech-to-text/realtime
模型：seed-asr-realtime-2.0，支持 Server VAD、临时字幕与定稿。
"""

from __future__ import annotations

import base64
import json
import os
import queue
import threading
import uuid
from typing import List, Optional

from fast_voice.config import FastSettings

DEFAULT_ENDPOINT = "wss://openspeech.bytedance.com/api/v3/speech-to-text/realtime"
DEFAULT_MODEL = "seed-asr-realtime-2.0"
_STOP = object()


def _first_text(*values) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _realtime_voice_key() -> str:
    """直接复用实时语音已经填好的 Key，不再要求单独配置。"""
    try:
        from realtime_voice.store import read_section

        key = str((read_section("realtime_voice") or {}).get("api_key") or "").strip()
        if key:
            return key
    except Exception:
        pass
    try:
        from realtime_voice.config import load_settings

        return str(load_settings().api_key or "").strip()
    except Exception:
        return ""


class VolcStreamingASR:
    def __init__(
        self,
        api_key: str,
        endpoint: str = DEFAULT_ENDPOINT,
        model: str = DEFAULT_MODEL,
        delay: str = "low",
        silence_ms: int = 500,
        keywords: Optional[List[str]] = None,
    ):
        self.available = bool(api_key)
        self.text = ""
        self._api_key = api_key
        self._endpoint = endpoint or DEFAULT_ENDPOINT
        self._model = model or DEFAULT_MODEL
        self._delay = delay if delay in ("low", "medium", "high") else "low"
        self._silence_ms = max(100, min(int(silence_ms or 500), 5000))
        self._keywords = [k for k in (keywords or []) if k]
        self._lock = threading.Lock()
        self._ws = None
        self._send_queue: Optional["queue.Queue"] = None
        self._created = threading.Event()
        self._final_event = threading.Event()
        self._closed = threading.Event()
        self._stop = threading.Event()
        self._active = False
        self._conn_id = 0
        self._finals: List[str] = []
        self._partial = ""

    def start(self) -> bool:
        if not self.available:
            return False
        with self._lock:
            self._active = True
            self._finals = []
            self._partial = ""
            self.text = ""
            self._final_event.clear()
            need_connect = self._ws is None or self._closed.is_set()
            if need_connect:
                self._conn_id += 1
                conn_id = self._conn_id
                self._stop.clear()
                self._closed.clear()
                self._created.clear()
                self._send_queue = queue.Queue()
        if need_connect:
            threading.Thread(
                target=self._connect_loop,
                args=(conn_id,),
                daemon=True,
                name="fv-volc-asr",
            ).start()
            threading.Thread(
                target=self._send_loop,
                args=(conn_id,),
                daemon=True,
                name="fv-volc-send",
            ).start()
        return True

    def push(self, pcm: bytes) -> None:
        if not self.available or not self._active or not pcm:
            return
        with self._lock:
            send_queue = self._send_queue
        if send_queue is None:
            return
        payload = base64.b64encode(pcm).decode("ascii")
        try:
            send_queue.put_nowait(("audio", payload))
        except queue.Full:
            try:
                send_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                send_queue.put_nowait(("audio", payload))
            except queue.Full:
                pass

    def finalize(self, timeout: float = 3.0) -> str:
        if not self.available:
            return ""
        with self._lock:
            if not self._active:
                return self.text.strip()
        self._created.wait(min(5.0, max(0.5, timeout)))
        self._final_event.wait(timeout)
        with self._lock:
            text = ("".join(self._finals) or self._partial).strip()
            self._finals = []
            self._partial = ""
            self._active = False
            self.text = text
            self._final_event.clear()
        return text

    def cancel(self) -> None:
        if not self.available:
            return
        with self._lock:
            self._conn_id += 1
            self._active = False
            self._finals = []
            self._partial = ""
            ws = self._ws
            send_queue = self._send_queue
            self._ws = None
            self._send_queue = None
        if send_queue is not None:
            try:
                send_queue.put_nowait(_STOP)
            except Exception:
                pass
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        self._closed.set()

    def close(self) -> None:
        with self._lock:
            self._conn_id += 1
            ws = self._ws
            send_queue = self._send_queue
        if send_queue is not None:
            try:
                send_queue.put_nowait(("close", None))
                send_queue.put_nowait(_STOP)
            except Exception:
                pass
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        self._stop.set()

    # ── 内部 ─────────────────────────────────────────
    def _session_payload(self) -> dict:
        session = {
            "type": "transcription",
            "audio": {
                "input": {"format": {"type": "pcm", "rate": 16000}}
            },
            "transcription": {
                "model": self._model,
                "delay": self._delay,
                "turn_detection": {
                    "type": "server_vad",
                    "silence_duration_ms": self._silence_ms,
                },
            },
            "extension": {
                "request": {
                    "enable_itn": True,
                    "enable_punc": True,
                    "enable_ddc": True,
                }
            },
        }
        if self._keywords:
            session["transcription"]["keywords"] = self._keywords
        return {
            "type": "session.create",
            "event_id": str(uuid.uuid4()),
            "session": session,
        }

    def _connect_loop(self, conn_id: int) -> None:
        try:
            import websocket

            ws = websocket.create_connection(
                self._endpoint,
                header=[f"X-Api-Key: {self._api_key}"],
                timeout=10,
            )
            with self._lock:
                if conn_id != self._conn_id:
                    ws.close()
                    return
                self._ws = ws
            ws.send(json.dumps(self._session_payload(), ensure_ascii=False))
            while not self._stop.is_set():
                raw = ws.recv()
                if not raw:
                    break
                self._handle(raw)
        except Exception as exc:  # noqa: BLE001
            print(f"[快速语音/ASR] 豆包实时识别连接失败：{exc}")
        finally:
            self._created.set()
            self._final_event.set()
            self._closed.set()

    def _send_loop(self, conn_id: int) -> None:
        while not self._stop.is_set():
            with self._lock:
                send_queue = self._send_queue
                ws = self._ws
            if send_queue is None:
                return
            item = send_queue.get()
            if item is _STOP:
                return
            if conn_id != self._conn_id:
                return
            if not self._created.wait(5.0):
                continue
            with self._lock:
                ws = self._ws
            if ws is None:
                return
            try:
                kind, payload = item
                if kind == "audio":
                    ws.send(
                        json.dumps(
                            {
                                "type": "input_audio_buffer.append",
                                "event_id": str(uuid.uuid4()),
                                "audio": payload,
                            },
                            ensure_ascii=False,
                        )
                    )
                elif kind == "close":
                    ws.send(
                        json.dumps(
                            {
                                "type": "session.close",
                                "event_id": str(uuid.uuid4()),
                            },
                            ensure_ascii=False,
                        )
                    )
            except Exception as exc:  # noqa: BLE001
                print(f"[快速语音/ASR] 豆包实时识别发送失败：{exc}")
                return

    def _handle(self, raw) -> None:
        try:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", "ignore")
            event = json.loads(raw)
        except Exception:
            return
        event_type = event.get("type") or ""
        if event_type == "session.created":
            self._created.set()
            return
        if event_type == "conversation.item.input_audio_transcription.partial":
            text = str(event.get("partial_transcript") or "").strip()
            if text:
                with self._lock:
                    self._partial = text
                    self.text = text
            return
        if event_type == "conversation.item.input_audio_transcription.completed":
            text = str(event.get("transcript") or "").strip()
            if text:
                with self._lock:
                    self._finals.append(text)
                    self.text = "".join(self._finals)
                    self._partial = ""
                self._final_event.set()
            return
        if event_type == "session.closed":
            self._closed.set()
            self._final_event.set()
            return
        if event_type in ("error", "session.failed"):
            error = event.get("error") or {}
            print(
                "[快速语音/ASR] 豆包实时识别错误："
                f"{error.get('code') or ''} {error.get('message') or error}"
            )
            if event_type == "session.failed":
                self._final_event.set()


def from_settings(settings: FastSettings) -> VolcStreamingASR:
    main = settings.main or {}
    key = _first_text(
        getattr(settings, "asr_volc_api_key", ""),
        main.get("asr_volc_api_key"),
        main.get("volc_speech_api_key"),
        main.get("volc_api_key"),
        _realtime_voice_key(),
        os.getenv("VOLC_SPEECH_API_KEY"),
        os.getenv("VOLC_API_KEY"),
    )
    endpoint = _first_text(
        getattr(settings, "asr_volc_endpoint", ""),
        main.get("asr_volc_endpoint"),
        DEFAULT_ENDPOINT,
    )
    model = _first_text(
        getattr(settings, "asr_volc_model", ""),
        main.get("asr_volc_model"),
        DEFAULT_MODEL,
    )
    delay = _first_text(
        getattr(settings, "asr_volc_delay", ""),
        main.get("asr_volc_delay"),
        "low",
    )
    silence = getattr(settings, "asr_volc_silence_ms", 0) or main.get(
        "asr_volc_silence_ms", 500
    )

    keywords = getattr(settings, "asr_volc_keywords", None) or main.get(
        "asr_volc_keywords"
    )
    if isinstance(keywords, str):
        keywords = [item.strip() for item in keywords.split(",") if item.strip()]
    elif not isinstance(keywords, list):
        keywords = []

    return VolcStreamingASR(
        api_key=key,
        endpoint=endpoint,
        model=model,
        delay=delay,
        silence_ms=int(silence or 500),
        keywords=keywords,
    )
