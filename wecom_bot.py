"""
wecom_bot.py
企业微信智能机器人 — 长连接客户端
基于 wecom-aibot-sdk-python，自动处理认证、心跳、断线重连

消息能力：
    收：文本 / 图片 / 文件 / 语音（企微已转文字）/ 图文混排
    发：文本 + [image:] / [download:] / [video:] 产物 + 可选语音（TTS → AMR）

使用方式：
    1. pip install wecom-aibot-sdk-python
    2. 配置 bot_id/secret（环境变量 / ha_config.json / desktop config.json）
    3. server_start.py / main.py 中启动
"""
import asyncio
import inspect
import json
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from wecom_aibot_sdk import WSClient, generate_req_id

from engine import channel_bus

ROOT = Path(__file__).parent
DOWNLOADS = ROOT / "downloads"
DOWNLOADS.mkdir(parents=True, exist_ok=True)

# 智能体产物标记（与 QQ 通道保持一致）
FILE_PAT  = re.compile(r"\[download:([^:\]]+):([^:\]]+)\]")
IMAGE_PAT = re.compile(r"\[image:([^:\]]+):([^:\]]+)\]")
VIDEO_PAT = re.compile(r"\[video:([^:\]]+):([^:\]]+)\]")
VOICE_TOKEN_PAT = re.compile(r"\[\[voice\]\]|【语音】|\[语音\]")

# 语音触发词
VOICE_TRIGGERS = ("用语音", "语音回复", "发语音", "说给我听", "读出来", "念给我听")
# 企微语音限制：≤60 秒 / ≤2MB，控制单段长度
VOICE_MAX_CHARS = 150
# 文件 / 图片上传上限（超过则只回文字提示）
MEDIA_MAX_BYTES = 20 * 1024 * 1024


def _as_bool(v, default=False) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on", "是", "开")


def _as_float(v, default=0.0) -> float:
    try:
        return float(v)
    except Exception:
        return default


def _desktop_cfg() -> dict:
    """读取桌面端 config.json（服务器部署时同样可用），并叠加 ha_config.json 的语音项"""
    cfg = {}
    try:
        from desktop.config import load_config
        cfg = load_config()
    except Exception:
        pass
    try:
        p = ROOT / "ha_config.json"
        if p.exists():
            ha = json.loads(p.read_text(encoding="utf-8"))
            for k in ("wecom_voice_enable", "wecom_voice_emotion"):
                if k in ha and ha[k] not in (None, ""):
                    cfg[k] = ha[k]
    except Exception:
        pass
    return cfg


def _load_wecom_config() -> dict:
    """读取企业微信配置

    优先级：环境变量 > ha_config.json（服务器部署） > desktop config.json（GUI设置）
    """
    # 环境变量优先
    bot_id = os.environ.get("WECOM_BOT_ID", "")
    secret = os.environ.get("WECOM_BOT_SECRET", "")
    if bot_id and secret:
        return {"bot_id": bot_id, "secret": secret}

    # ha_config.json 兜底（服务器部署方式）
    try:
        cfg_path = Path(__file__).parent / "ha_config.json"
        if cfg_path.exists():
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            bot_id = cfg.get("wecom_bot_id", "") or cfg.get("bot_id", "")
            secret = cfg.get("wecom_bot_secret", "") or cfg.get("bot_secret", "")
            if bot_id and secret:
                return {"bot_id": bot_id, "secret": secret}
    except Exception:
        pass

    # desktop config.json 兜底（GUI 桌面端设置方式）
    try:
        if sys.platform == "win32":
            data_root = Path(os.environ.get("APPDATA", str(Path.home()))) / "workingAgent"
        else:
            data_root = Path.home() / ".workingagent"
        cfg_file = data_root / "config.json"
        if cfg_file.exists():
            cfg = json.loads(cfg_file.read_text(encoding="utf-8-sig"))
            bot_id = cfg.get("wecom_bot_id", "")
            secret = cfg.get("wecom_bot_secret", "")
            if bot_id and secret:
                return {"bot_id": bot_id, "secret": secret}
    except Exception:
        pass

    return {}


class WecomBot:
    """
    企业微信智能机器人
    将企业微信消息桥接到 agent.process()
    """

    CONFIRM_TIMEOUT = 90      # 高风险操作确认等待上限（秒），超时自动拒绝
    LOCK_PORT = 18771         # 本机单实例锁端口

    def __init__(self, agent, bot_id: str = "", secret: str = ""):
        self._agent = agent
        config = _load_wecom_config()
        self._bot_id = bot_id or config.get("bot_id", "")
        self._secret = secret or config.get("secret", "")
        self._client = None
        self._loop = None
        self._pending_confirm = {}      # uid -> {event, result}
        self._confirm_lock = threading.Lock()
        self._last_voice = {}           # uid -> 上次发语音时间戳
        self._instance_sock = None
        self._kicked = False

    # ── 启动 ──────────────────────────────────────────
    async def start(self):
        """启动企业微信长连接"""
        if not self._bot_id or not self._secret:
            print("[WecomBot] 未配置 bot_id/secret，跳过启动")
            print("[WecomBot] 可以在 ha_config.json 或 GUI 设置中添加: wecom_bot_id / wecom_bot_secret")
            return

        # 本机只允许一个实例持有长连接（两台机器仍由企微平台互斥）
        if not self._hold_instance_lock():
            return

        self._loop = asyncio.get_running_loop()

        # 日志配置
        logger = logging.getLogger("wecom_aibot")
        logger.setLevel(logging.WARNING)

        self._client = WSClient(
            {
                "bot_id": self._bot_id,
                "secret": self._secret,
                "logger": logger,
            }
        )
        # SDK 新旧版本媒体接口不同：0.1.x 传文件路径，1.x 传 bytes + media_id
        self._media_api = self._detect_media_api()

        # 供 ChannelBus 主动发消息（桌面端不在时转发到企微）
        channel_bus.register_sender("wecom", self._send_proactive)
        channel_bus.register_media_sender("wecom", self._send_media_proactive)

        # ── 注册事件回调 ──
        async def on_text(frame):
            content = (frame.body.get("text") or {}).get("content", "")
            if not (content or "").strip():
                return
            await self._run_agent(frame, content, display_text=content)

        async def on_voice(frame):
            """企微语音消息已带转写文本，直接当文本处理"""
            voice = frame.body.get("voice") or {}
            text = ""
            if isinstance(voice, str):
                text = voice
            elif isinstance(voice, dict):
                text = voice.get("content") or voice.get("text") or ""
            if not (text or "").strip():
                text = (frame.body.get("text") or {}).get("content", "")
            if not (text or "").strip():
                await self._quick_reply(frame, "没听清，麻烦再说一遍或打字告诉我～")
                return
            print(f"[WecomBot] 语音转文字: {text[:60]}")
            await self._run_agent(frame, f"[语音:{text}]", display_text=text, voice_in=True)

        async def on_image(frame):
            image = frame.body.get("image") or {}
            url = image.get("url") or ""
            aes_key = image.get("aeskey") or image.get("aes_key") or ""
            if not url:
                await self._quick_reply(frame, "图片没拿到，麻烦重发一次～")
                return
            path = await self._download(url, aes_key, "image.jpg")
            if not path:
                await self._quick_reply(frame, "图片下载失败，请稍后再试～")
                return
            await self._run_agent(frame, f"[图片:{path}]", display_text="[图片]")

        async def on_file(frame):
            file_info = frame.body.get("file") or {}
            url = file_info.get("url") or ""
            aes_key = file_info.get("aeskey") or file_info.get("aes_key") or ""
            name = file_info.get("filename") or "file.bin"
            if not url:
                await self._quick_reply(frame, "文件没拿到，麻烦重发一次～")
                return
            path = await self._download(url, aes_key, name)
            if not path:
                await self._quick_reply(frame, "文件下载失败，请稍后再试～")
                return
            print(f"[WecomBot] 收到文件: {name}")
            await self._run_agent(frame, f"[文件:{path}]", display_text=f"（文件：{name}）")

        async def on_video(frame):
            video = frame.body.get("video") or {}
            url = video.get("url") or ""
            aes_key = video.get("aeskey") or video.get("aes_key") or ""
            if not url:
                await self._quick_reply(frame, "视频没拿到，麻烦重发一次～")
                return
            path = await self._download(url, aes_key, "video.mp4")
            if not path:
                await self._quick_reply(frame, "视频下载失败，请稍后再试～")
                return
            print("[WecomBot] 收到视频")
            await self._run_agent(frame, f"[视频:{path}]", display_text="[视频]")

        async def on_mixed(frame):
            """图文混排：尽量拆成文本 + 图片附件"""
            mixed = frame.body.get("mixed") or {}
            items = mixed.get("items") or mixed.get("msg_items") or []
            texts, atts = [], []
            for item in items:
                if not isinstance(item, dict):
                    continue
                t = item.get("text") or {}
                if isinstance(t, dict):
                    c = (t.get("content") or "").strip()
                    if c:
                        texts.append(c)
                img = item.get("image") or {}
                if isinstance(img, dict) and img.get("url"):
                    saved = await self._download(
                        img.get("url") or "",
                        img.get("aeskey") or img.get("aes_key") or "",
                        "image.jpg",
                    )
                    if saved:
                        atts.append(f"[图片:{saved}]")
            content = (" ".join(atts + ["".join(texts)])).strip()
            if content:
                await self._run_agent(frame, content,
                                      display_text="".join(texts) or "[图文]")

        async def on_enter(frame):
            print("[WecomBot] 用户进入会话")
            try:
                await self._client.reply_welcome(frame, {
                    "msgtype": "text",
                    "text": {"content": "你好！我是焕灵，有什么可以帮你的？"},
                })
            except Exception as e:
                print(f"[WecomBot] 欢迎消息发送失败: {e}")

        async def on_connected(*args):
            print("[WecomBot] 长连接已建立 ✅")

        async def on_auth(*args):
            print("[WecomBot] 认证成功 ✅")

        async def on_disconnected(reason):
            print(f"[WecomBot] 连接断开: {reason}")

        async def on_kicked(*args):
            """同一机器人被其他实例接管：停止重连，避免两边互踢"""
            self._kicked = True
            print("[WecomBot] ⚠️ 长连接被其他实例接管，本实例停止工作。")
            print("[WecomBot]    同一机器人只允许一个有效长连接；请关闭多余实例后重启。")

        async def on_reconnecting(attempt, *args):
            print(f"[WecomBot] 正在重连（第{attempt}次）...")

        # 用回调方式注册（每个 handler 都包一层，异常不拖垮连接）
        self._client.on("message.text",  self._safe(on_text))
        self._client.on("message.voice", self._safe(on_voice))
        self._client.on("message.image", self._safe(on_image))
        self._client.on("message.file",  self._safe(on_file))
        self._client.on("message.video", self._safe(on_video))
        self._client.on("message.mixed", self._safe(on_mixed))
        self._client.on("event.enter_chat", self._safe(on_enter))
        self._client.on("connected", on_connected)
        self._client.on("authenticated", on_auth)
        self._client.on("disconnected", on_disconnected)
        self._client.on("event.disconnected_event", on_kicked)
        self._client.on("reconnecting", on_reconnecting)

        # ── 建立连接（带自动重连）──
        while not self._kicked:
            try:
                await self._client.connect_async()
                while self._client.is_connected and not self._kicked:
                    await asyncio.sleep(1)
            except Exception as e:
                print(f"[WecomBot] 连接异常: {e}")
            if self._kicked:
                break
            print("[WecomBot] 连接断开，5秒后重连...")
            await asyncio.sleep(5)
        print("[WecomBot] 已停止（连接被接管，需人工重启恢复）")

    @staticmethod
    def _safe(handler):
        """包装事件回调，异常只记录不抛出"""
        async def _wrapped(frame, *args, **kwargs):
            try:
                return await handler(frame, *args, **kwargs)
            except Exception as e:
                print(f"[WecomBot] 处理消息异常: {e}")
        return _wrapped

    def _detect_media_api(self) -> str:
        """识别 SDK 媒体接口版本：0.1.x 传文件路径，1.x 传 bytes + media_id"""
        try:
            params = list(inspect.signature(self._client.upload_media).parameters)
            return "path" if len(params) <= 1 else "id"
        except Exception:
            return "path"

    def _hold_instance_lock(self) -> bool:
        """本机单实例锁：避免同一台机器启动多个进程互踢"""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", self.LOCK_PORT))
            s.listen(1)
            self._instance_sock = s
            return True
        except OSError:
            print(f"[WecomBot] ⚠️ 本机已有另一个实例占用企微长连接（端口 {self.LOCK_PORT}），本次跳过启动")
            return False

    # ── 核心处理 ──────────────────────────────────────
    async def _run_agent(self, frame, content: str,
                         display_text: str = "", voice_in: bool = False):
        """占位 → 调 A 层 → 文本 + 产物 + 可选语音"""
        body = frame.body
        chatid = body.get("chatid", "")
        msgid = body.get("msgid", "")
        from_user = body.get("from", {})
        wecom_uid = from_user.get("userid", "") if isinstance(from_user, dict) else ""
        print(f"[WecomBot] 收到消息: {(display_text or content)[:80]}")
        print(f"[WecomBot]  来自={wecom_uid}  chatid={chatid}  msgid={msgid}")
        if wecom_uid and chatid:
            channel_bus.remember_target(f"wecom_{wecom_uid}", chatid)

        # 高风险操作确认优先：y / n 直接回复，不再进入 agent
        if wecom_uid:
            handled, verdict = self._resolve_pending_confirm(wecom_uid, display_text or content)
            if handled:
                tip = ("请回复 y 允许 / n 拒绝（确认结束后再发其他指令）"
                       if verdict is None else
                       ("✅ 已允许执行" if verdict else "🚫 已拒绝执行"))
                await self._quick_reply(frame, tip)
                return

        # 账号绑定 / 解绑指令：拦截后直接回复
        if wecom_uid:
            try:
                from engine.identity import handle_bind_command
                tip = handle_bind_command(
                    getattr(self._agent, "identity", None),
                    display_text or content,
                    f"wecom_{wecom_uid}", "wecom", f"企微_{wecom_uid}")
                if tip:
                    await self._quick_reply(frame, tip)
                    return
            except Exception as e:
                print(f"[WecomBot] 绑定指令处理失败: {e}")

        # 第一步：立刻发占位消息（企业微信要求5秒内必须回复）
        stream_id = generate_req_id("stream")
        try:
            await self._client.reply_stream(
                frame, stream_id, "焕灵正在思考…", finish=False
            )
        except Exception:
            pass  # 占位消息失败不阻塞主流程

        # 第二步：调用 A 层
        try:
            wecom_uname = f"企微_{wecom_uid}" if wecom_uid else ""

            def _work():
                from engine.executor import temp_confirm
                with temp_confirm(
                    lambda name, params: self._channel_confirm(
                        chatid, wecom_uid, name, params)
                ):
                    return self._agent.process(
                        content,
                        override_uid=f"wecom_{wecom_uid}" if wecom_uid else "",
                        override_uname=wecom_uname,
                        channel="wecom",
                    )

            result = await asyncio.to_thread(_work)
            reply = (
                result.get("response")
                or result.get("reply")
                or result.get("text")
                or "好的，我知道了。"
            )
        except Exception as e:
            print(f"[WecomBot] A层处理异常: {e}")
            reply = f"抱歉，我遇到了一点问题：{e}"
            result = {}

        # 拆出附件标记
        reply_text, artifacts = self._extract_artifacts(reply)
        if not reply_text.strip():
            reply_text = "（已完成）" if artifacts else "好的，我知道了。"

        # 第三步：先发产物（图片 / 文件 / 视频），再发文字，避免“说发了却没收到”
        for kind, name, display in artifacts:
            await self._reply_media(frame, kind, name, display)

        # 第四步：发最终文本（同一 stream_id，finish=True）
        try:
            await self._client.reply_stream(frame, stream_id, reply_text, finish=True)
            print(f"[WecomBot] 已回复: {reply_text[:80]}")
        except Exception as e:
            print(f"[WecomBot] reply_stream 失败: {e}")
            try:
                await self._client.send_message(chatid, {
                    "msgtype": "text",
                    "text": {"content": reply_text},
                })
                print("[WecomBot] 已通过主动推送回复")
            except Exception:
                pass

        # 第五步：可选语音回复
        if self._should_voice(result, voice_in, display_text or content, wecom_uid):
            ok = await self._reply_voice(frame, reply_text, wecom_uid)
            if not ok:
                print("[WecomBot] 语音回复失败，已保留文字回复")

    # ── 媒体：下载 / 上传 / 回复 ──────────────────────
    async def _download(self, url: str, aes_key: str, fallback_name: str) -> str:
        """下载并解密企微媒体，返回本地路径；失败返回空串"""
        try:
            res = await self._client.download_file(url, aes_key or None)
            if isinstance(res, tuple):
                data = res[0] if len(res) > 0 else None
                name = (res[1] if len(res) > 1 else None) or fallback_name
            elif isinstance(res, dict):
                data = res.get("buffer")
                name = res.get("filename") or fallback_name
            else:
                data = getattr(res, "buffer", None)
                name = getattr(res, "filename", None) or fallback_name
            if not data:
                return ""
            safe = Path(str(name)).name or Path(fallback_name).name or "media.bin"
            out = DOWNLOADS / f"{int(time.time() * 1000)}_{safe}"
            out.write_bytes(data)
            print(f"[WecomBot] 媒体已保存: {out.name} ({len(data)} bytes)")
            return str(out)
        except Exception as e:
            print(f"[WecomBot] 媒体下载失败: {e}")
            return ""

    @staticmethod
    def _extract_artifacts(text: str):
        """剥离 [image:]/[download:]/[video:] 标记，返回 (纯文本, [(类型, 文件名, 显示名)])"""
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
    def _resolve_artifact(name: str):
        from engine import tool_scope
        try:
            c = tool_scope.resolve_delivery_path(name)
        except Exception:
            return None
        return c if c.exists() else None

    async def _reply_media(self, frame, kind: str, name: str, display: str):
        """把智能体产物作为真实图片/文件/视频回复"""
        src = self._resolve_artifact(name)
        if not src:
            print(f"[WecomBot] 产物不存在，跳过: {name}")
            await self._quick_reply(
                frame, f"「{display or name}」生成失败或已丢失，本次没有实际发送。")
            return
        try:
            data = await asyncio.to_thread(src.read_bytes)
        except Exception as e:
            print(f"[WecomBot] 产物读取失败: {e}")
            return
        if len(data) > MEDIA_MAX_BYTES:
            await self._quick_reply(
                frame, f"产物「{display or src.name}」超过 20MB，已跳过发送。"
                       f"可改用网页端下载，或让我分卷打包后再发。")
            return

        try:
            await self._send_media(frame, src, kind)
            print(f"[WecomBot] 已发送{kind}: {src.name}")
        except Exception as e:
            print(f"[WecomBot] {kind} 发送失败: {e}")
            await self._quick_reply(frame, f"「{display or src.name}」发送失败：{e}")

    async def _send_media(self, frame, src: Path, kind: str):
        """按 SDK 版本发送媒体：0.1.x 直接传路径，1.x 先上传拿 media_id"""
        if getattr(self, "_media_api", "path") == "path":
            await self._client.reply_media(frame, str(src))
            return
        data = await asyncio.to_thread(src.read_bytes)
        up = await self._client.upload_media(data, type=kind, filename=src.name)
        media_id = (up.get("media_id") if isinstance(up, dict)
                    else getattr(up, "media_id", None))
        if not media_id:
            raise RuntimeError("未返回 media_id")
        if kind == "video":
            try:
                await self._client.reply_media(
                    frame, "video", media_id,
                    video_title=(src.stem or "视频")[:30],
                    video_description="",
                )
            except TypeError:
                await self._client.reply_media(frame, "video", media_id)
        else:
            await self._client.reply_media(frame, kind, media_id)

    # ── 语音回复 ──────────────────────────────────────
    def _should_voice(self, result: dict, voice_in: bool,
                      user_text: str, uid: str) -> bool:
        cfg = _desktop_cfg()
        if not _as_bool(cfg.get("wecom_voice_enable"), False):
            return False
        if time.time() - self._last_voice.get(uid, 0) < 60:
            return False
        if isinstance(result, dict) and result.get("voice"):
            return True
        if voice_in:
            return True
        if any(t in (user_text or "") for t in VOICE_TRIGGERS):
            return True
        try:
            intensity = float((result.get("emotion") or {}).get("intensity", 0) or 0)
        except Exception:
            intensity = 0.0
        return intensity >= _as_float(cfg.get("wecom_voice_emotion"), 0.8)

    async def _reply_voice(self, frame, text: str, uid: str) -> bool:
        plain = self._voice_plain_text(text)
        if len(plain) < 2:
            return False
        if len(plain) > VOICE_MAX_CHARS:
            # 超长只念前半段，避免超过企微 60 秒限制
            plain = plain[:VOICE_MAX_CHARS]

        try:
            from engine.tts_engine import get_tts
            path = await asyncio.to_thread(get_tts().synthesize, plain)
        except Exception as e:
            print(f"[WecomBot] 语音合成失败: {e}")
            return False
        if not path or not Path(path).exists():
            print("[WecomBot] 语音合成无产物（检查 TTS 配置）")
            return False

        amr = await asyncio.to_thread(self._to_amr, path)
        src = Path(amr) if amr else Path(path)
        try:
            size = src.stat().st_size
        except Exception:
            size = 0
        if size > 2 * 1024 * 1024:
            print("[WecomBot] 语音超过 2MB，改按文件发送")
            try:
                await self._send_media(frame, src, "file")
                self._last_voice[uid] = time.time()
                return True
            except Exception as e:
                print(f"[WecomBot] 语音文件兜底失败: {e}")
                return False

        try:
            await self._send_media(frame, src, "voice")
        except Exception as e:
            print(f"[WecomBot] 语音发送失败: {e}")
            if amr is None:
                # MP3 当语音被拒时，退回按文件发送
                try:
                    await self._send_media(frame, Path(path), "file")
                except Exception as e2:
                    print(f"[WecomBot] 语音文件兜底也失败: {e2}")
                    return False
            else:
                return False
        self._last_voice[uid] = time.time()
        print(f"[WecomBot] 已发送语音（{len(plain)} 字，{'amr' if amr else 'mp3'}）")
        return True

    @staticmethod
    def _to_amr(src: str):
        """mp3/wav → AMR（企微语音格式）；失败返回 None"""
        try:
            import imageio_ffmpeg
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ffmpeg = "ffmpeg"
        out = tempfile.mktemp(prefix="wecom_voice_", suffix=".amr")
        cmd = [ffmpeg, "-y", "-i", src, "-ar", "8000", "-ac", "1",
               "-c:a", "libopencore_amrnb", "-b:a", "12.2k", out]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=90)
            if proc.returncode == 0 and Path(out).exists() and Path(out).stat().st_size > 0:
                return out
            print(f"[WecomBot] AMR 转码失败: {proc.stderr[-200:] if proc.stderr else ''}")
        except Exception as e:
            print(f"[WecomBot] AMR 转码异常: {e}")
        return None

    @staticmethod
    def _voice_plain_text(text: str) -> str:
        """去掉产物标记 / 表情 / 括注，只留可朗读文本"""
        from engine.agent import strip_internal_markers
        plain = strip_internal_markers(text)
        plain = re.sub(r"\[(?:image|video|download|file):[^\]]*\]", "", plain)
        plain = re.sub(r"\[(?:face|表情):[^\[\]:]{1,10}\]", "", plain)
        plain = re.sub(r"（[^）]{0,30}）", "", plain)
        plain = VOICE_TOKEN_PAT.sub("", plain)
        plain = re.sub(r"[\U0001F000-\U0001FAFF\u2190-\u2BFF]", "", plain)
        plain = re.sub(r"[*#`>|]", "", plain)
        plain = re.sub(r"\n+", "。", plain)
        return re.sub(r"。{2,}", "。", plain).strip()

    # ── 快捷回复 ──────────────────────────────────────
    async def _quick_reply(self, frame, text: str):
        try:
            await self._client.reply_stream(
                frame, generate_req_id("stream"), text, finish=True)
        except Exception as e:
            print(f"[WecomBot] 快捷回复失败: {e}")

    # ── 高风险操作确认（企微里回复 y / n）──────────────
    def _resolve_pending_confirm(self, uid: str, text: str):
        """返回 (是否已消费该消息, 判定结果 True/False/None)"""
        with self._confirm_lock:
            entry = self._pending_confirm.get(uid)
        if not entry or entry["event"].is_set():
            return False, None

        ans = (text or "").strip().lower()
        yes = {"y", "yes", "是", "允许", "同意", "可以", "好", "ok", "确认", "执行"}
        no = {"n", "no", "否", "拒绝", "不要", "不行", "取消", "停止"}
        if ans in yes:
            entry["result"] = True
            entry["event"].set()
            return True, True
        if ans in no:
            entry["result"] = False
            entry["event"].set()
            return True, False
        return True, None

    def _channel_confirm(self, chatid: str, uid: str,
                         tool_name: str, params: dict) -> bool:
        # 没有会话上下文就无法把确认发出去，直接拒绝，避免空等
        if not chatid:
            print(f"[WecomBot] 缺少 chatid，自动拒绝高风险操作：{tool_name}")
            return False

        entry = {"event": threading.Event(), "result": None}
        with self._confirm_lock:
            self._pending_confirm[uid or chatid] = entry

        ok = False
        try:
            summary = json.dumps(params, ensure_ascii=False)
            if len(summary) > 600:
                summary = summary[:600] + "…"
            self._send_text(
                chatid,
                f"⚠️ 需要你的许可\n"
                f"工具：{tool_name}\n参数：{summary}\n\n"
                f"回复 y 允许 / n 拒绝（{self.CONFIRM_TIMEOUT} 秒未回复自动拒绝）",
            )
            entry["event"].wait(self.CONFIRM_TIMEOUT)
            ok = bool(entry["result"])
        finally:
            with self._confirm_lock:
                self._pending_confirm.pop(uid or chatid, None)
            if entry["result"] is None:
                self._send_text(chatid, f"⏱️ 确认超时，已自动拒绝：{tool_name}")
            else:
                self._send_text(
                    chatid, "✅ 已允许执行" if entry["result"] else "🚫 已拒绝执行")
        print(f"[WecomBot] 高风险确认 {tool_name} → {ok}")
        return ok

    def _send_text(self, chatid: str, text: str):
        """从 worker 线程向企微主事件循环投递一条主动消息"""
        if not self._loop or not self._client:
            return
        try:
            asyncio.run_coroutine_threadsafe(
                self._client.send_message(chatid, {
                    "msgtype": "text",
                    "text": {"content": text},
                }),
                self._loop,
            )
        except Exception as e:
            print(f"[WecomBot] 确认消息发送失败: {e}")

    def _send_proactive(self, chatid: str, text: str) -> bool:
        """供 ChannelBus 调用：主动消息（非回复）投递到企微"""
        if not self._loop or not self._client:
            return False
        try:
            asyncio.run_coroutine_threadsafe(
                self._client.send_message(chatid, {
                    "msgtype": "text",
                    "text": {"content": text},
                }),
                self._loop,
            )
            return True
        except Exception as e:
            print(f"[WecomBot] 主动发送失败: {e}")
            return False

    def _send_media_proactive(self, chatid: str, path: str,
                              kind: str = "image") -> bool:
        """供 ChannelBus 调用：主动发图片/文件到企微"""
        if not self._loop or not self._client:
            return False
        src = Path(path)
        if not src.is_file():
            return False

        async def _do():
            if getattr(self, "_media_api", "path") == "path":
                await self._client.send_message(
                    chatid, {"msgtype": kind, kind: {"path": str(src)}})
                return
            data = await asyncio.to_thread(src.read_bytes)
            up = await self._client.upload_media(
                data, type=kind, filename=src.name)
            media_id = (up.get("media_id") if isinstance(up, dict)
                        else getattr(up, "media_id", None))
            if not media_id:
                raise RuntimeError("未返回 media_id")
            await self._client.send_message(
                chatid, {"msgtype": kind, kind: {"media_id": media_id}})

        try:
            asyncio.run_coroutine_threadsafe(_do(), self._loop)
            return True
        except Exception as e:
            print(f"[WecomBot] 主动发送{kind}失败: {e}")
            return False
