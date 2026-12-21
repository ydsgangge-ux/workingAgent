"""把一句话合成成 24kHz 单声道 PCM，供快速语音播放。

默认走 edge-tts（免费）；主配置用 MiMo 时退回现有 TTSEngine。
MP3/WAV 解码用 PyAV，不依赖系统 ffmpeg。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import tempfile
import urllib.error
import urllib.request
from typing import Iterator, Optional

from fast_voice.config import FastSettings

OUT_RATE = 24000
_tts_engine = None

_STAGE_RE = re.compile(r"[（(【\[][^）)】\]\n]{0,30}[）)】\]]|\*[^*\n]{0,30}\*")
_VISIBLE_RE = re.compile(r"[0-9A-Za-z\u4e00-\u9fff]")


def clean_for_speech(text: str) -> str:
    """去掉（笑）、（叹气）、*微笑* 这类动作/表情描述，只留要说的话。"""
    try:
        from engine.agent import strip_internal_markers
        text = strip_internal_markers(text or "")
    except Exception:
        text = text or ""
    text = _STAGE_RE.sub("", text)
    text = text.replace("（", "").replace("）", "")
    text = re.sub(r"[ \t]+", " ", text).strip()
    return text if _VISIBLE_RE.search(text) else ""

MIMO_BASE = "https://api.xiaomimimo.com/v1"
MIMO_STREAM_MODEL = "mimo-v2.5-tts"
MIMO_VOICES = {
    "冰糖", "茉莉", "苏打", "白桦",
    "Mia", "Chloe", "Milo", "Dean",
}


def _edge_synthesize(text: str, voice: str, rate: int) -> Optional[str]:
    import edge_tts

    path = tempfile.mktemp(prefix="fv_tts_", suffix=".mp3")
    rate_str = f"{int(rate):+d}%"

    async def _go():
        await edge_tts.Communicate(text, voice, rate=rate_str).save(path)

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_go())
    finally:
        loop.close()
    return path if os.path.exists(path) and os.path.getsize(path) > 100 else None


def _fallback_tts(text: str) -> Optional[str]:
    global _tts_engine
    if _tts_engine is None:
        from engine.tts_engine import get_tts

        _tts_engine = get_tts()
    return _tts_engine.synthesize(text)


def decode_to_pcm(path: str, rate: int = OUT_RATE) -> bytes:
    import av

    container = av.open(path)
    try:
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="s16", layout="mono", rate=rate)
        chunks = bytearray()
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks += out.to_ndarray().tobytes()
        for out in resampler.resample(None):
            chunks += out.to_ndarray().tobytes()
        return bytes(chunks)
    finally:
        container.close()


def synthesize_pcm(text: str, settings: FastSettings) -> bytes:
    """同步实现；调用方应放进线程。失败返回空字节。"""
    text = clean_for_speech(text)
    if not text:
        return b""

    main = settings.main or {}
    provider = str(main.get("tts_provider") or "edge").lower()
    voice = settings.tts_voice or str(main.get("tts_voice") or "zh-CN-XiaoxiaoNeural")
    rate = int(settings.tts_rate or main.get("tts_rate") or 0)

    path = None
    try:
        if provider == "edge":
            path = _edge_synthesize(text, voice, rate)
        if not path:
            path = _fallback_tts(text)
        if not path:
            return b""
        return decode_to_pcm(path)
    except Exception as exc:
        print(f"[快速语音/TTS] 合成失败：{exc}")
        return b""
    finally:
        if path:
            try:
                os.unlink(path)
            except Exception:
                pass


def _mimo_params(settings: FastSettings):
    main = settings.main or {}
    model = str(main.get("tts_mimo_model") or MIMO_STREAM_MODEL)
    base = str(main.get("tts_mimo_base_url") or "").strip() or MIMO_BASE
    key = str(main.get("tts_mimo_api_key") or "").strip()
    if not key:
        for name in ("vision_api_key", "api_key", "image_api_key"):
            key = str(main.get(name) or "").strip()
            if key:
                break
    if not key:
        key = os.environ.get("MIMO_API_KEY", "")
    voice = settings.tts_voice if settings.tts_voice in MIMO_VOICES else str(
        main.get("tts_mimo_voice") or "冰糖"
    )
    style = str(main.get("tts_mimo_style") or "")
    return base, key, model, voice, style


def mimo_stream_pcm(text: str, settings: FastSettings) -> Iterator[bytes]:
    """MiMo 低延迟流式合成，直接产出 24kHz PCM16LE 字节块。"""
    base, key, model, voice, style = _mimo_params(settings)
    if not key:
        raise RuntimeError("MiMo TTS 缺少 API Key")
    if bool((settings.main or {}).get("tts_mimo_sing")) and not text.lstrip().startswith(
        ("(唱歌)", "（唱歌）", "[唱歌]")
    ):
        text = "(唱歌)" + text

    payload = {
        "model": model,
        "messages": [
            {"role": "user", "content": style},
            {"role": "assistant", "content": text},
        ],
        "audio": {"format": "pcm16", "voice": voice},
        "stream": True,
    }
    req = urllib.request.Request(
        f"{base.rstrip('/')}/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            for raw in resp:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                if not data_str:
                    continue
                try:
                    data = json.loads(data_str)
                except Exception:
                    continue
                for choice in data.get("choices") or []:
                    for node in (choice.get("delta"), choice.get("message")):
                        if not isinstance(node, dict):
                            continue
                        audio = node.get("audio")
                        if not isinstance(audio, dict):
                            continue
                        chunk = audio.get("data") or ""
                        if chunk:
                            pcm = base64.b64decode(chunk)
                            if pcm:
                                yield pcm
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "ignore")[:200]
        except Exception:
            pass
        raise RuntimeError(f"MiMo TTS HTTP {exc.code}: {body}")
    except urllib.error.URLError as exc:
        raise RuntimeError(f"MiMo TTS 网络错误：{exc.reason}")


def iter_pcm(text: str, settings: FastSettings) -> Iterator[bytes]:
    """按配置选择 MiMo 流式或整句合成，统一产出 PCM 字节块。"""
    text = clean_for_speech(text)
    if not text:
        return
    main = settings.main or {}
    provider = str(main.get("tts_provider") or "edge").lower()
    model = str(main.get("tts_mimo_model") or MIMO_STREAM_MODEL)

    if provider == "mimo" and model == MIMO_STREAM_MODEL:
        yielded = False
        try:
            for chunk in mimo_stream_pcm(text, settings):
                yielded = True
                yield chunk
            return
        except Exception as exc:
            print(f"[快速语音/TTS] MiMo 流式失败：{exc}")
            if yielded:
                return

    pcm = synthesize_pcm(text, settings)
    if pcm:
        yield pcm
