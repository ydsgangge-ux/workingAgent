"""AI Passport 实时语音服务（TCP 二进制分帧）。

协议：[1 字节类型][4 字节大端长度][payload]
  0x01 JSON（UTF-8），0x02 上行 16k 单声道 s16le，0x03 下行 16k 单声道 s16le。

设备通过 Wi-Fi 连到本机。服务端复用 fast_voice 的 VAD / ASR / LLM / TTS / 记忆 / HA，
把 24k TTS 降采样成 16k 后回传给设备播放。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import queue as thread_queue
import struct
import threading
from dataclasses import replace
from typing import Any, Optional

import numpy as np

from fast_voice.config import load_settings
from fast_voice.pipeline import FastVoiceSession

FRAME_JSON = 0x01
FRAME_PCM_UP = 0x02
FRAME_PCM_DOWN = 0x03
MAX_PAYLOAD = 256 * 1024
DOWN_CHUNK = 640  # 20ms @ 16k mono s16le
DISCOVERY_PORT = 18769
DISCOVERY_PROBE = b"PASSPORT/1"


def encode_frame(frame_type: int, payload: bytes) -> bytes:
    return struct.pack(">BI", frame_type, len(payload)) + payload


def _resample_24k_to_16k(data: bytes) -> bytes:
    if not data:
        return b""
    samples = np.frombuffer(data, dtype=np.int16)
    if samples.size < 3:
        return b""
    target_len = int(samples.size * 2 / 3)
    if target_len <= 0:
        return b""
    positions = np.linspace(0, samples.size - 1, target_len)
    out = np.interp(positions, np.arange(samples.size), samples).astype(np.int16)
    return out.tobytes()


class PassportAudio:
    """把 FastVoiceSession 的声卡接口换成 TCP 连接。"""

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        self.mic_queue: "thread_queue.Queue[bytes]" = thread_queue.Queue(maxsize=64)
        self._out: "asyncio.Queue[tuple[str, Any]]" = asyncio.Queue(maxsize=256)
        self._closed = False

    # 声卡接口
    def start(self) -> None:
        pass

    def stop(self) -> None:
        self._closed = True

    def push_mic(self, data: bytes) -> None:
        for offset in range(0, len(data), 640):
            chunk = data[offset:offset + 640]
            if not chunk:
                continue
            try:
                self.mic_queue.put_nowait(chunk)
            except thread_queue.Full:
                try:
                    self.mic_queue.get_nowait()
                except thread_queue.Empty:
                    pass
                try:
                    self.mic_queue.put_nowait(chunk)
                except thread_queue.Full:
                    pass

    def play(self, data: bytes) -> None:
        if self._closed or not data:
            return
        pcm = _resample_24k_to_16k(data)
        if pcm:
            self._put(("audio", pcm))

    def clear_playback(self) -> None:
        def clear() -> None:
            while not self._out.empty():
                try:
                    self._out.get_nowait()
                except asyncio.QueueEmpty:
                    break
            try:
                self._out.put_nowait(("text", {"type": "clear"}))
            except asyncio.QueueFull:
                pass

        self._loop.call_soon_threadsafe(clear)

    def push_silence(self, seconds: float) -> None:
        """手动对讲时补一段静音，让服务端的 VAD 能正常收尾。"""
        chunk = b"\x00" * 640
        for _ in range(max(1, int(seconds / 0.02))):
            try:
                self.mic_queue.put_nowait(chunk)
            except thread_queue.Full:
                break

    def send_event(self, kind: str, value: Any) -> None:
        self._put(("text", {"type": kind, "text": str(value)}))
        if kind == "status":
            text = str(value)
            if "在听" in text:
                self._put(("text", {"type": "state", "value": "listen"}))
            elif "接通" in text or "新通话" in text or "已载入" in text:
                self._put(("text", {"type": "state", "value": "idle"}))
            else:
                self._put(("text", {"type": "state", "value": "think"}))

    def send_json(self, payload: dict) -> None:
        self._put(("text", payload))

    def _put(self, item) -> None:
        def put() -> None:
            try:
                self._out.put_nowait(item)
            except asyncio.QueueFull:
                pass

        self._loop.call_soon_threadsafe(put)

    async def sender(self, writer: asyncio.StreamWriter) -> None:
        while True:
            kind, payload = await self._out.get()
            if kind == "audio":
                for offset in range(0, len(payload), DOWN_CHUNK):
                    chunk = payload[offset:offset + DOWN_CHUNK]
                    if chunk:
                        writer.write(encode_frame(FRAME_PCM_DOWN, chunk))
            else:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                writer.write(encode_frame(FRAME_JSON, body))
            await writer.drain()


class PassportConnection:
    def __init__(self, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter, agent=None):
        self.reader = reader
        self.writer = writer
        self.agent = agent
        self.session: Optional[FastVoiceSession] = None
        self.task: Optional[asyncio.Task] = None

    async def _read_frame(self):
        head = await self.reader.readexactly(5)
        frame_type, length = struct.unpack(">BI", head)
        if length > MAX_PAYLOAD:
            raise ValueError(f"frame too large: {length}")
        payload = await self.reader.readexactly(length) if length else b""
        return frame_type, payload

    async def run(self) -> None:
        settings = load_settings()
        audio = PassportAudio(asyncio.get_running_loop())

        try:
            frame_type, payload = await asyncio.wait_for(self._read_frame(), timeout=10)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError):
            self.writer.close()
            return

        hello: dict = {}
        if frame_type == FRAME_JSON:
            try:
                hello = json.loads(payload.decode("utf-8"))
            except Exception:
                hello = {}

        mode = str(hello.get("mode") or settings.mode or "fast")
        if mode not in ("fast", "agent"):
            mode = "fast"
        user = str(hello.get("user") or settings.user_id or "")
        name = str(hello.get("name") or settings.user_name or "")
        settings = replace(settings, mode=mode, user_id=user, user_name=name)

        peer = self.writer.get_extra_info("peername")
        peer_text = f"{peer[0]}:{peer[1]}" if peer else "-"
        print(f"[Passport] 设备已连接 {peer_text} mode={settings.mode} "
              f"user={settings.user_id or '-'} name={settings.user_name or '-'}")
        audio.send_json({"type": "ready", "mode": settings.mode})
        audio.send_json({"type": "state", "value": "idle"})

        self.session = FastVoiceSession(
            settings, audio=audio, on_event=audio.send_event, agent=self.agent
        )
        sender = asyncio.create_task(audio.sender(self.writer))
        self.task = asyncio.create_task(self.session.run())

        try:
            while True:
                frame_type, payload = await self._read_frame()
                if frame_type == FRAME_PCM_UP:
                    audio.push_mic(payload)
                elif frame_type == FRAME_JSON:
                    try:
                        message = json.loads(payload.decode("utf-8"))
                    except Exception:
                        continue
                    if message.get("type") == "interrupt":
                        print("[Passport] 设备请求打断播放")
                        audio.clear_playback()
                    elif message.get("type") == "talk_start":
                        # 先把上一次残留的尾音收掉，再开始新的一轮。
                        audio.push_silence(0.25)
                    elif message.get("type") == "talk_end":
                        audio.push_silence(0.8)
                    elif message.get("type") == "mode":
                        value = str(message.get("value") or "")
                        if value in ("fast", "agent") and self.session is not None:
                            print(f"[Passport] 设备切换模式：{value}")
                            self.session.s.mode = value
                            audio.send_json({"type": "ready", "mode": value})
        except (asyncio.IncompleteReadError, ConnectionResetError, ValueError):
            pass
        finally:
            print(f"[Passport] 设备断开 {peer_text}")
            if self.session is not None:
                self.session.request_stop()
            if self.task is not None:
                try:
                    await asyncio.wait_for(self.task, timeout=10)
                except Exception:
                    self.task.cancel()
            sender.cancel()
            try:
                await sender
            except Exception:
                pass
            try:
                self.writer.close()
            except Exception:
                pass


async def handler(reader, writer, agent=None):
    sock = writer.get_extra_info("socket")
    if sock is not None:
        try:
            sock.setsockopt(6, 1, 1)  # IPPROTO_TCP / TCP_NODELAY
        except Exception:
            pass
    await PassportConnection(reader, writer, agent=agent).run()


class DiscoveryProtocol(asyncio.DatagramProtocol):
    """局域网发现：收到 PASSPORT/1 广播就原样回一包，设备用源地址连 18768。"""

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        if data.strip() == DISCOVERY_PROBE:
            self.transport.sendto(DISCOVERY_PROBE, addr)
            print(f"[Passport] 发现请求来自 {addr[0]}")


async def serve(host: str = "0.0.0.0", port: int = 18768, agent=None) -> None:
    server = await asyncio.start_server(
        lambda r, w: handler(r, w, agent=agent), host, port
    )
    discovery = None
    try:
        loop = asyncio.get_running_loop()
        discovery, _ = await loop.create_datagram_endpoint(
            DiscoveryProtocol, local_addr=(host, DISCOVERY_PORT)
        )
        print(f"[Passport] 局域网发现已开启：udp://{host}:{DISCOVERY_PORT}")
    except Exception as exc:  # noqa: BLE001
        print(f"[Passport] 发现端口 {DISCOVERY_PORT} 不可用（{exc}），设备需用固定 IP")
    print(f"[Passport] 实时语音服务已启动：tcp://{host}:{port}")
    async with server:
        await server.serve_forever()
        if discovery is not None:
            discovery.close()


def start_passport_server(agent=None, host: str = "0.0.0.0",
                          port: int = 18768) -> threading.Thread:
    """在后台线程启动 Passport 服务，供 server_start.py / main.py 调用。"""

    def runner() -> None:
        try:
            asyncio.run(serve(host, port, agent))
        except Exception as exc:  # noqa: BLE001
            print(f"[Passport] 服务异常退出：{exc}")

    thread = threading.Thread(target=runner, name="passport-voice", daemon=True)
    thread.start()
    return thread


def main() -> None:
    parser = argparse.ArgumentParser(description="AI Passport 实时语音 TCP 服务")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=18768)
    args = parser.parse_args()
    try:
        asyncio.run(serve(args.host, args.port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
