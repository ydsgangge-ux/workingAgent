"""
qq_official_bot.py
QQ 官方机器人（QQ 开放平台 v2 API）
- 鉴权：AppID + AppSecret → access_token
- 接收：WebSocket 长连接（无需公网 IP）
- 发送：群聊 / 单聊文本、图片、文件、语音（msg_type=7 富媒体）

与 NapCat 通道并存，配置 qq_official_enable=true 时启动。
"""
import asyncio
import base64
import json
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import requests

from engine import channel_bus

ROOT = Path(__file__).parent
DOWNLOADS = ROOT / "downloads"
DOWNLOADS.mkdir(parents=True, exist_ok=True)

TOKEN_URL   = "https://bots.qq.com/app/getAppAccessToken"
API_BASE    = "https://api.sgroup.qq.com"
SANDBOX_API = "https://sandbox.api.sgroup.qq.com"

# GROUP_AT_MESSAGE_CREATE + C2C_MESSAGE_CREATE
INTENTS = 1 << 25

TEXT_LIMIT   = 1200      # 单条文本上限（留出安全余量）
MAX_REPLIES  = 5         # 被动回复次数上限（msg_seq 1~5）
MEDIA_MAX    = 20 * 1024 * 1024

MENTION_RE = re.compile(r"<@!?[^>]+>")
# 官方 API 的内置表情：<faceType=1,faceId=14,...>
FACE_TAG_RE = re.compile(r"<faceType=\d+,\s*faceId=(\d+)[^>]*>", re.I)
ANY_TAG_RE = re.compile(r"<[^>]+>")
FILE_PAT   = re.compile(r"\[download:([^:\]]+):([^:\]]+)\]")
IMAGE_PAT  = re.compile(r"\[image:([^:\]]+):([^:\]]+)\]")
VIDEO_PAT  = re.compile(r"\[video:([^:\]]+):([^:\]]+)\]")
VOICE_TOKEN_PAT = re.compile(r"\[\[voice\]\]|【语音】|\[语音\]")

VOICE_TRIGGERS = ("用语音", "语音回复", "发语音", "说给我听", "读出来", "念给我听")

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
VIDEO_EXT = {".mp4"}
VOICE_EXT = {".mp3", ".wav", ".silk", ".flac", ".amr", ".ogg"}

# 官方通道只支持 Unicode emoji，不支持 QQ 小黄脸段；把 AI 可能写出的表情标记转成 emoji
FACE_OUT_RE = re.compile(r"\[(?:face|表情):([^\[\]:]{1,10})\]")
FACE_ID_EMOJI = {
    "14": "😊", "13": "😁", "12": "😜", "4": "😎", "5": "😭",
    "6": "😳", "16": "😎", "21": "😍", "20": "😏", "32": "🤔",
    "49": "🥺", "52": "😘", "66": "❤️", "79": "👍", "83": "🙏",
}
FACE_NAME_EMOJI = {
    "微笑": "😊", "呲牙": "😁", "调皮": "😜", "得意": "😎", "流泪": "😭",
    "害羞": "😳", "酷": "😎", "可爱": "😍", "偷笑": "😏", "疑问": "🤔",
    "委屈": "🥺", "亲亲": "😘", "爱心": "❤️", "强": "👍", "抱拳": "🙏",
}


def _as_bool(v, default=False) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on", "是", "开")


def _file_type(path: Path) -> int:
    """1 图片 / 2 视频 / 3 语音 / 4 文件"""
    ext = path.suffix.lower()
    if ext in IMAGE_EXT:
        return 1
    if ext in VIDEO_EXT:
        return 2
    if ext in VOICE_EXT:
        return 3
    return 4


class QQOfficialBot:
    """QQ 官方机器人通道"""

    LOCK_PORT = 18772
    CONFIRM_TIMEOUT = 90

    def __init__(self, agent, appid: str = "", secret: str = "",
                 sandbox: bool = False):
        self._agent = agent
        self._appid = (appid or "").strip()
        self._secret = (secret or "").strip()
        self._base = SANDBOX_API if sandbox else API_BASE
        self._token = ""
        self._token_exp = 0.0
        self._token_lock = threading.Lock()
        self._loop = None
        self._seq_map = {}
        self._instance_sock = None
        self._pending_confirm = {}
        self._task_confirm = {}
        self._last_voice = {}

    # ── 生命周期 ──────────────────────────────────────
    def start(self):
        if not self._appid or not self._secret:
            print("[QQOfficial] 未配置 AppID/AppSecret，跳过启动")
            return None
        if not self._hold_lock():
            return None
        channel_bus.register_sender("qqoff", self._send_proactive)
        channel_bus.register_media_sender("qqoff", self._send_media_proactive)
        threading.Thread(target=lambda: asyncio.run(self._main()),
                         daemon=True).start()
        return self

    def set_agent(self, agent):
        self._agent = agent

    def _hold_lock(self) -> bool:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", self.LOCK_PORT))
            s.listen(1)
            self._instance_sock = s
            return True
        except OSError:
            print(f"[QQOfficial] ⚠️ 本机已有实例占用官方 QQ 长连接（端口 {self.LOCK_PORT}），跳过启动")
            return False

    async def _main(self):
        self._loop = asyncio.get_running_loop()
        while True:
            try:
                await self._session()
            except Exception as e:
                print(f"[QQOfficial] 连接异常: {e}")
            await asyncio.sleep(5)

    async def _session(self):
        gateway = await self._api("GET", "/gateway")
        url = (gateway or {}).get("url")
        if not url:
            raise RuntimeError("获取 WebSocket 网关失败")

        import websockets
        async with websockets.connect(url, max_size=16 * 1024 * 1024,
                                      ping_interval=None) as ws:
            hello = json.loads(await ws.recv())
            interval = (hello.get("d") or {}).get("heartbeat_interval", 30000) / 1000
            hb = asyncio.create_task(self._heartbeat(ws, interval))
            await ws.send(json.dumps({
                "op": 2,
                "d": {
                    "token": f"QQBot {self._get_token()}",
                    "intents": INTENTS,
                    "shard": [0, 1],
                },
            }))
            print("[QQOfficial] 长连接已建立 ✅")
            try:
                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    op = msg.get("op")
                    if op == 0:
                        t = msg.get("t") or ""
                        d = msg.get("d") or {}
                        if t in ("GROUP_AT_MESSAGE_CREATE", "C2C_MESSAGE_CREATE"):
                            asyncio.create_task(self._on_message(t, d))
                    elif op in (7, 9):
                        print(f"[QQOfficial] 服务端要求重连（op={op}）")
                        break
            finally:
                hb.cancel()

    async def _heartbeat(self, ws, interval: float):
        while True:
            await asyncio.sleep(max(5.0, interval))
            try:
                await ws.send(json.dumps({"op": 1, "d": None}))
            except Exception:
                return

    # ── HTTP / Token ─────────────────────────────────
    def _get_token(self) -> str:
        with self._token_lock:
            if self._token and time.time() < self._token_exp - 60:
                return self._token
            r = requests.post(TOKEN_URL, json={
                "appId": self._appid,
                "clientSecret": self._secret,
            }, timeout=15)
            r.raise_for_status()
            data = r.json()
            self._token = data.get("access_token", "")
            self._token_exp = time.time() + int(data.get("expires_in", 7200))
            return self._token

    async def _api(self, method: str, path: str, payload: dict = None) -> dict:
        def _do():
            headers = {
                "Authorization": f"QQBot {self._get_token()}",
                "Content-Type": "application/json",
            }
            r = requests.request(method, self._base + path,
                                 headers=headers, json=payload, timeout=40)
            if r.status_code >= 400:
                print(f"[QQOfficial] API {method} {path} -> {r.status_code}: {r.text[:240]}")
                return {}
            try:
                return r.json()
            except Exception:
                return {}
        return await asyncio.to_thread(_do)

    # ── 消息处理 ─────────────────────────────────────
    async def _on_message(self, event: str, d: dict):
        try:
            await self._handle(event, d)
        except Exception as e:
            print(f"[QQOfficial] 处理消息异常: {e}")

    async def _handle(self, event: str, d: dict):
        group_id = d.get("group_openid", "")
        author = d.get("author") or {}
        user_openid = (author.get("member_openid")
                       or author.get("user_openid") or "")
        msg_id = d.get("id", "")
        raw_content = d.get("content", "") or ""
        content = self._normalize_content(raw_content)

        if not group_id and not user_openid:
            return
        route = "groups" if group_id else "users"
        target = group_id or user_openid
        if user_openid:
            channel_bus.remember_target(f"qqoff_{user_openid}", f"{route}|{target}")

        # 下载附件（图片 / 视频 / 语音 / 文件）
        attachments = d.get("attachments") or []
        markers, names = [], []
        for att in attachments[:3]:
            url = att.get("url") or ""
            name = att.get("filename") or "file"
            if not url:
                continue
            saved = await self._download(url, name)
            if not saved:
                continue
            ctype = (att.get("content_type") or "").lower()
            ext = Path(saved).suffix.lower()
            if ctype.startswith("image/") or ext in IMAGE_EXT:
                markers.append(f"[图片:{saved}]")
            elif ctype.startswith("video/") or ext in VIDEO_EXT:
                markers.append(f"[视频:{saved}]")
            elif ctype.startswith("voice") or ctype.startswith("audio") or ext in VOICE_EXT:
                heard = await self._transcribe_voice(saved)
                if heard:
                    markers.append(f"[语音:{heard}]")
                else:
                    markers.append("（对方发来一段语音，语音识别失败，没能听到内容）")
            else:
                markers.append(f"[文件:{saved}]")
            names.append(name)

        agent_text = (" ".join(markers + ([content] if content else []))).strip()
        if not agent_text:
            print(f"[QQOfficial] 收到无文本无附件的消息（可能是表情/系统消息）: "
                  f"{json.dumps(d, ensure_ascii=False)[:300]}")
            return
        print(f"[QQOfficial] 收到消息: {content[:60]}  附件={len(markers)}  {route}={target}")

        # 高风险操作确认优先
        if user_openid:
            handled, verdict = self._resolve_confirm(user_openid, content)
            if handled:
                # 不再额外回“已允许/已拒绝”：QQ 官方机器人每条消息最多 5 次回复，
                # 确认结果由后续工具执行和最终回复体现。
                if verdict is None:
                    await self._send_text(
                        route, target, msg_id,
                        "请回复 y 允许本任务全部执行 / n 拒绝")
                return

        # 账号绑定 / 解绑指令：拦截后直接回复
        if user_openid and content:
            try:
                from engine.identity import handle_bind_command
                tip = handle_bind_command(
                    getattr(self._agent, "identity", None), content,
                    f"qqoff_{user_openid}", "qqoff", f"QQ_{user_openid[:6]}")
                if tip:
                    await self._send_text(route, target, msg_id, tip)
                    return
            except Exception as e:
                print(f"[QQOfficial] 绑定指令处理失败: {e}")

        # 调 A 层
        try:
            def _work():
                from engine.executor import temp_confirm
                with temp_confirm(
                    lambda n, p: self._confirm(
                        route, target, msg_id, user_openid, n, p)
                ):
                    return self._agent.process(
                        agent_text,
                        override_uid=f"qqoff_{user_openid}",
                        override_uname=f"QQ_{user_openid[:6]}",
                        channel="qqoff",
                    )
            result = await asyncio.to_thread(_work)
            reply = (result.get("response") or result.get("reply")
                     or result.get("text") or "好的，我知道了。")
        except Exception as e:
            print(f"[QQOfficial] A层异常: {e}")
            reply = f"抱歉，我遇到了一点问题：{e}"
            result = {}
        finally:
            # 任务结束即失效，下一条用户消息重新确认
            self._task_confirm.pop((user_openid, msg_id or ""), None)

        # 文本回复（最多 2 段，给媒体留回复次数）
        text, artifacts = self._extract_artifacts(reply)
        if not text.strip():
            text = "（已完成）" if artifacts else "好的，我知道了。"

        # 先发富媒体（最多 2 个），再发文字，避免“说发了却没收到”
        for kind, name, display in artifacts[:2]:
            await self._send_artifact(route, target, msg_id, kind, name, display)

        for chunk in self._split_text(text)[:2]:
            await self._send_text(route, target, msg_id, chunk)

        # 语音回复（可选，走 qq_voice_* 配置）
        if self._should_voice(result, event, content, user_openid):
            await self._send_voice(route, target, msg_id, text, user_openid)

    @staticmethod
    def _normalize_content(raw: str) -> str:
        """去掉 @ 标记；官方内置表情转成 [表情:id]，其余标签丢弃"""
        text = MENTION_RE.sub("", raw or "")
        text = FACE_TAG_RE.sub(lambda m: f"[表情:{m.group(1)}]", text)
        text = ANY_TAG_RE.sub("", text)
        return text.strip()

    async def _transcribe_voice(self, path: str) -> str:
        """语音附件 → 文字；失败返回空串"""
        def _do():
            wav = self._to_wav(Path(path))
            if not wav:
                return ""
            from engine.stt_engine import STTEngine
            from desktop.config import load_config
            res = STTEngine(load_config() or {}).recognize_file(str(wav))
            if res.get("ok"):
                text = (res.get("text") or "").strip()
                if text:
                    print(f"[QQOfficial] 语音识别: {text[:60]}")
                return text
            print(f"[QQOfficial] 语音识别失败: {res.get('error')}")
            return ""
        try:
            return await asyncio.to_thread(_do)
        except Exception as e:
            print(f"[QQOfficial] 语音识别异常: {e}")
            return ""

    @staticmethod
    def _to_wav(src: Path):
        """任意音频 → 16k 单声道 wav"""
        ff = shutil.which("ffmpeg")
        if not ff:
            try:
                import imageio_ffmpeg
                ff = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                ff = None
        if not ff:
            print("[QQOfficial] 未找到 ffmpeg，无法转码语音")
            return None
        out = Path(tempfile.gettempdir()) / f"qqoff_voice_{int(time.time())}.wav"
        try:
            subprocess.run(
                [ff, "-y", "-i", str(src), "-ar", "16000", "-ac", "1", str(out)],
                timeout=30, capture_output=True)
            if out.exists() and out.stat().st_size > 1000:
                return out
        except Exception as e:
            print(f"[QQOfficial] 语音转码失败: {e}")
        return None

    async def _download(self, url: str, name: str) -> str:
        def _do():
            r = requests.get(url, timeout=30)
            r.raise_for_status()
            safe = Path(name).name or "file.bin"
            out = DOWNLOADS / f"{int(time.time() * 1000)}_{safe}"
            out.write_bytes(r.content)
            return str(out)
        try:
            return await asyncio.to_thread(_do)
        except Exception as e:
            print(f"[QQOfficial] 附件下载失败: {e}")
            return ""

    @staticmethod
    def _extract_artifacts(text: str):
        from engine.agent import strip_internal_markers
        artifacts = []
        for pat, kind in ((FILE_PAT, "file"), (IMAGE_PAT, "image"), (VIDEO_PAT, "video")):
            for m in pat.finditer(text or ""):
                artifacts.append((kind, m.group(1), m.group(2)))
            text = pat.sub("", text or "")
        text = VOICE_TOKEN_PAT.sub("", text)
        text = strip_internal_markers(text)
        return text.strip(), artifacts

    @staticmethod
    def _split_text(text: str, limit: int = TEXT_LIMIT) -> list:
        text = (text or "").strip()
        if not text:
            return []
        if len(text) <= limit:
            return [text]
        parts, buf = [], ""
        for piece in re.split(r"(?<=[。！？!?；;\n])", text):
            if len(buf) + len(piece) <= limit:
                buf += piece
                continue
            if buf:
                parts.append(buf.strip())
            while len(piece) > limit:
                parts.append(piece[:limit])
                piece = piece[limit:]
            buf = piece
        if buf.strip():
            parts.append(buf.strip())
        return [p for p in parts if p]

    def _next_seq(self, msg_id: str) -> int:
        n = self._seq_map.get(msg_id, 0) + 1
        self._seq_map[msg_id] = n
        if len(self._seq_map) > 300:
            for k in list(self._seq_map)[:100]:
                self._seq_map.pop(k, None)
        return min(n, MAX_REPLIES)

    async def _send_text(self, route: str, target: str, msg_id: str, content: str):
        content = self._face_to_emoji(content)
        if not content:
            return
        body = {
            "content": content,
            "msg_type": 0,
            "msg_id": msg_id,
            "msg_seq": self._next_seq(msg_id),
        }
        await self._api("POST", f"/v2/{route}/{target}/messages", body)

    @staticmethod
    def _face_to_emoji(text: str) -> str:
        def _rep(m):
            raw = m.group(1)
            if raw.isdigit():
                return FACE_ID_EMOJI.get(raw, "")
            return FACE_NAME_EMOJI.get(raw, "")
        return FACE_OUT_RE.sub(_rep, text or "").strip()

    async def _send_artifact(self, route, target, msg_id,
                             kind: str, name: str, display: str):
        src = self._resolve(name)
        if not src:
            print(f"[QQOfficial] 产物不存在: {name}")
            await self._send_text(route, target, msg_id,
                                  f"「{display or name}」生成失败或已丢失，本次没有实际发送。")
            return
        try:
            size = src.stat().st_size
        except Exception:
            size = 0
        if size > MEDIA_MAX:
            await self._send_text(route, target, msg_id,
                                  f"「{display or src.name}」超过 20MB，已跳过发送。"
                                  f"可改用网页端下载，或让我分卷打包后再发。")
            return
        file_info = await self._upload(route, target, src)
        if not file_info:
            await self._send_text(route, target, msg_id,
                                  f"「{display or src.name}」发送失败。")
            return
        await self._api("POST", f"/v2/{route}/{target}/messages", {
            "msg_type": 7,
            "media": {"file_info": file_info},
            "msg_id": msg_id,
            "msg_seq": self._next_seq(msg_id),
        })

    async def _upload(self, route: str, target: str, src: Path) -> str:
        try:
            raw = await asyncio.to_thread(src.read_bytes)
        except Exception as e:
            print(f"[QQOfficial] 读取产物失败: {e}")
            return ""
        payload = {
            "file_type": _file_type(src),
            "file_data": base64.b64encode(raw).decode(),
        }
        res = await self._api("POST", f"/v2/{route}/{target}/files", payload)
        return (res or {}).get("file_info", "")

    @staticmethod
    def _resolve(name: str):
        from engine import tool_scope
        try:
            c = tool_scope.resolve_delivery_path(name)
        except Exception:
            return None
        return c if c.exists() else None

    # ── 语音回复 ─────────────────────────────────────
    def _should_voice(self, result, event, user_text, uid) -> bool:
        try:
            from desktop.config import load_config
            cfg = load_config()
        except Exception:
            return False
        if not _as_bool(cfg.get("qq_voice_enable"), False):
            return False
        if event != "C2C_MESSAGE_CREATE" and not _as_bool(cfg.get("qq_voice_group"), False):
            return False
        cooldown = float(cfg.get("qq_voice_cooldown", 600) or 600)
        if time.time() - self._last_voice.get(uid, 0) < 60:
            return False
        if isinstance(result, dict) and result.get("voice"):
            return True
        if any(t in (user_text or "") for t in VOICE_TRIGGERS):
            return True
        try:
            intensity = float((result.get("emotion") or {}).get("intensity", 0) or 0)
        except Exception:
            intensity = 0.0
        if intensity < float(cfg.get("qq_voice_emotion", 0.7) or 0.7):
            return False
        return time.time() - self._last_voice.get(uid, 0) >= cooldown

    async def _send_voice(self, route, target, msg_id, text, uid):
        plain = self._voice_plain(text)
        if len(plain) < 2:
            return False
        if len(plain) > 300:
            plain = plain[:300]
        try:
            from engine.tts_engine import get_tts
            path = await asyncio.to_thread(get_tts().synthesize, plain)
        except Exception as e:
            print(f"[QQOfficial] 语音合成失败: {e}")
            return False
        if not path or not Path(path).exists():
            return False
        file_info = await self._upload(route, target, Path(path))
        if not file_info:
            return False
        await self._api("POST", f"/v2/{route}/{target}/messages", {
            "msg_type": 7,
            "media": {"file_info": file_info},
            "msg_id": msg_id,
            "msg_seq": self._next_seq(msg_id),
        })
        self._last_voice[uid] = time.time()
        print(f"[QQOfficial] 已发送语音（{len(plain)} 字）")
        return True

    @staticmethod
    def _voice_plain(text: str) -> str:
        from engine.agent import strip_internal_markers
        plain = strip_internal_markers(text)
        plain = re.sub(r"\[(?:image|video|download|file):[^\]]*\]", "", plain)
        plain = re.sub(r"（[^）]{0,30}）", "", plain)
        plain = VOICE_TOKEN_PAT.sub("", plain)
        plain = re.sub(r"[\U0001F000-\U0001FAFF\u2190-\u2BFF]", "", plain)
        plain = re.sub(r"[*#`>|]", "", plain)
        plain = re.sub(r"\n+", "。", plain)
        return re.sub(r"。{2,}", "。", plain).strip()

    # ── 高风险确认 ───────────────────────────────────
    def _resolve_confirm(self, uid: str, text: str):
        entry = self._pending_confirm.get(uid)
        if not entry or entry["event"].is_set():
            return False, None
        ans = (text or "").strip().lower()
        if ans in {"y", "yes", "是", "允许", "同意", "可以", "好", "ok", "确认", "执行"}:
            entry["result"] = True
            entry["event"].set()
            return True, True
        if ans in {"n", "no", "否", "拒绝", "不要", "不行", "取消", "停止"}:
            entry["result"] = False
            entry["event"].set()
            return True, False
        return True, None

    def _confirm(self, route, target, msg_id, uid, tool_name, params) -> bool:
        # 同一条用户消息（一个任务）只确认一次：
        # QQ 官方机器人每条消息最多 5 次回复，逐次确认会把额度耗尽。
        key = (uid, msg_id or "")
        cached = self._task_confirm.get(key)
        if cached is not None:
            return cached

        entry = {"event": threading.Event(), "result": None}
        self._pending_confirm[uid] = entry
        summary = json.dumps(params, ensure_ascii=False)
        if len(summary) > 600:
            summary = summary[:600] + "…"
        self._send_sync(route, target, msg_id,
                        f"⚠️ 需要你的许可（本任务只需确认一次）\n"
                        f"工具：{tool_name}\n参数：{summary}\n\n"
                        f"回复 y 允许本任务内全部高风险操作 / n 拒绝"
                        f"（{self.CONFIRM_TIMEOUT} 秒未回复自动拒绝）")
        entry["event"].wait(self.CONFIRM_TIMEOUT)
        ok = bool(entry["result"])
        self._pending_confirm.pop(uid, None)
        # 本次任务内后续高风险工具直接沿用这个结果，不再发确认消息
        self._task_confirm[key] = ok
        return ok

    def _send_sync(self, route, target, msg_id, text):
        """worker 线程 → 主事件循环"""
        if not self._loop:
            return
        try:
            asyncio.run_coroutine_threadsafe(
                self._send_text(route, target, msg_id, text), self._loop)
        except Exception as e:
            print(f"[QQOfficial] 确认消息发送失败: {e}")

    def _send_proactive(self, packed: str, text: str) -> bool:
        """供 ChannelBus 调用：packed = "route|target" """
        route, _, target = (packed or "").partition("|")
        if not route or not target or not self._loop:
            return False
        self._send_sync(route, target, "", text)
        return True

    def _send_media_proactive(self, packed: str, path: str,
                              kind: str = "image") -> bool:
        """供 ChannelBus 调用：主动发图片/文件到 QQ官方"""
        route, _, target = (packed or "").partition("|")
        src = Path(path)
        if not route or not target or not self._loop or not src.is_file():
            return False
        try:
            asyncio.run_coroutine_threadsafe(
                self._send_media_path(route, target, src), self._loop)
            return True
        except Exception as e:
            print(f"[QQOfficial] 主动发送{kind}失败: {e}")
            return False

    async def _send_media_path(self, route: str, target: str, src: Path) -> bool:
        file_info = await self._upload(route, target, src)
        if not file_info:
            return False
        res = await self._api("POST", f"/v2/{route}/{target}/messages", {
            "msg_type": 7,
            "media": {"file_info": file_info},
            "msg_id": "",
            "msg_seq": 1,
        })
        return bool(res)


# ── 便捷入口（main.py 调用）──────────────────────────────
def start_qq_official_bot(agent, cfg: dict = None):
    """按配置启动官方 QQ 机器人；未启用返回 None"""
    try:
        from desktop.config import load_config
        merged = load_config()
        if cfg:
            merged.update(cfg)
    except Exception:
        merged = cfg or {}

    if not _as_bool(merged.get("qq_official_enable"), False):
        return None

    appid = str(merged.get("qq_official_appid", "") or "").strip()
    secret = str(merged.get("qq_official_secret", "") or "").strip()
    if not appid or not secret:
        print("[QQOfficial] 未配置 AppID/AppSecret，跳过启动")
        return None

    bot = QQOfficialBot(agent, appid, secret,
                        sandbox=_as_bool(merged.get("qq_official_sandbox"), False))
    return bot.start()
