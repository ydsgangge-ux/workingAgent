"""本地 sherpa-onnx 流式语音识别。

麦克风 16k PCM 直接边收边喂，VAD 判停时几乎立刻能拿到终稿，
不再走 MiMo 的“整段上传 → 服务端识别”流程。
"""

from __future__ import annotations

import queue
import threading
from pathlib import Path
from typing import Optional

import numpy as np

from fast_voice.config import FastSettings

MODEL_NAME = "sherpa-onnx-streaming-zipformer-zh-14M-2023-02-23"
_SENTINEL = object()
_STOP = object()


def default_model_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "models" / MODEL_NAME


def _pick(model_dir: Path, prefix: str) -> str:
    int8 = sorted(model_dir.glob(f"{prefix}*.int8.onnx"))
    if int8:
        return str(int8[0])
    plain = sorted(model_dir.glob(f"{prefix}*.onnx"))
    return str(plain[0]) if plain else ""


class SherpaStreamingASR:
    def __init__(self, model_dir: Optional[str] = None, num_threads: int = 2):
        self.available = False
        self.text = ""
        self._sample_rate = 16000
        self._lock = threading.Lock()
        self._queue: "queue.Queue" = queue.Queue(maxsize=200)
        self._stream = None
        self._active = False
        self._final_event = threading.Event()
        self._recognizer = None
        self._worker: Optional[threading.Thread] = None

        try:
            import sherpa_onnx

            folder = Path(model_dir) if model_dir else default_model_dir()
            tokens = str(folder / "tokens.txt")
            encoder = _pick(folder, "encoder")
            decoder = _pick(folder, "decoder")
            joiner = _pick(folder, "joiner")
            if not (Path(tokens).exists() and encoder and decoder and joiner):
                raise RuntimeError(f"sherpa 模型文件不完整：{folder}")
            self._recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
                tokens=tokens,
                encoder=encoder,
                decoder=decoder,
                joiner=joiner,
                num_threads=max(1, int(num_threads)),
                sample_rate=16000,
                feature_dim=80,
                enable_endpoint_detection=False,
                decoding_method="greedy_search",
            )
            self.available = True
            self._worker = threading.Thread(
                target=self._loop, daemon=True, name="fv-asr"
            )
            self._worker.start()
            print(f"[快速语音/ASR] 本地流式识别已就绪：{folder.name}")
        except Exception as exc:  # noqa: BLE001
            print(f"[快速语音/ASR] 本地流式识别不可用，回退 MiMo：{exc}")
            self._recognizer = None

    def start(self) -> bool:
        if not self.available or self._recognizer is None:
            return False
        with self._lock:
            self._stream = self._recognizer.create_stream()
            self.text = ""
            self._active = True
            self._final_event.clear()
        self._drain()
        return True

    def push(self, pcm: bytes) -> None:
        if not self.available or not self._active or not pcm:
            return
        try:
            self._queue.put_nowait(pcm)
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(pcm)
            except queue.Full:
                pass

    def finalize(self, timeout: float = 1.5) -> str:
        if not self.available:
            return ""
        with self._lock:
            if not self._active:
                return self.text.strip()
        self._final_event.clear()
        try:
            self._queue.put(_SENTINEL, timeout=0.2)
        except queue.Full:
            pass
        self._final_event.wait(timeout)
        with self._lock:
            text = self.text.strip()
            self._active = False
            self._stream = None
        return text

    def cancel(self) -> None:
        if not self.available:
            return
        with self._lock:
            self._active = False
            self._stream = None
            self.text = ""
        self._drain()

    def close(self) -> None:
        self.cancel()
        try:
            self._queue.put_nowait(_STOP)
        except Exception:
            pass

    # ── 内部 ─────────────────────────────────────────
    def _drain(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is _STOP:
                return
            if item is _SENTINEL:
                with self._lock:
                    stream = self._stream
                if stream is not None and self._recognizer is not None:
                    while self._recognizer.is_ready(stream):
                        self._recognizer.decode_stream(stream)
                    self.text = (self._recognizer.get_result(stream) or "").strip()
                self._final_event.set()
                continue
            if not self._active:
                continue
            with self._lock:
                stream = self._stream
            if stream is None or self._recognizer is None:
                continue
            try:
                samples = np.frombuffer(item, dtype=np.int16).astype(np.float32) / 32768.0
                stream.accept_waveform(self._sample_rate, samples)
                while self._recognizer.is_ready(stream):
                    self._recognizer.decode_stream(stream)
                self.text = (self._recognizer.get_result(stream) or "").strip()
            except Exception as exc:  # noqa: BLE001
                print(f"[快速语音/ASR] 解码失败：{exc}")


def _make_volc(settings: FastSettings):
    try:
        from fast_voice.volc_asr import from_settings

        return from_settings(settings)
    except Exception as exc:  # noqa: BLE001
        print(f"[快速语音/ASR] 豆包实时识别初始化失败：{exc}")
        return None


def create_streaming_asr(settings: FastSettings):
    main = settings.main or {}
    backend = str(
        main.get("asr_backend") or getattr(settings, "asr_backend", "auto") or "auto"
    ).lower()
    if backend in ("mimo", "off", "none", "false"):
        return None

    if backend in ("volc", "volcengine", "doubao", "premium", "cloud", "auto", ""):
        volc = _make_volc(settings)
        if volc is not None and volc.available:
            if backend in ("auto", ""):
                print("[快速语音/ASR] 复用实时语音 Key，已启用豆包云端实时识别")
            else:
                print("[快速语音/ASR] 豆包云端实时识别已启用（seed-asr-realtime-2.0）")
            return volc
        if backend in ("auto", ""):
            print("[快速语音/ASR] 未找到实时语音 Key，使用本地 sherpa")
        else:
            print("[快速语音/ASR] 豆包实时识别缺少 Key，先尝试本地 sherpa")
            backend = "sherpa"

    if backend in ("auto", "sherpa", "local", ""):
        model_dir = str(
            main.get("asr_model_dir")
            or getattr(settings, "asr_model_dir", "")
            or ""
        ).strip()
        sherpa = SherpaStreamingASR(
            model_dir or None,
            int(getattr(settings, "asr_num_threads", 2) or 2),
        )
        if sherpa.available:
            return sherpa
    return None
