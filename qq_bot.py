"""
qq_bot.py
QQ 机器人 — OneBot 11（NapCat / LLOneBot）WebSocket 客户端

与飞书机器人同一套桥接思路：
    QQ 消息 → 归一化成 [图片:路径] / [文件:路径] + 文本
            → agent.process(..., override_uid=qq_<QQ号>)
            → 回复文本，并把 [image:]/[download:] 标记的产物发回 QQ

部署前提（非官方方案）：
    1. Windows 安装 QQ NT 客户端并登录
    2. 安装 NapCatQQ，开启「WebSocket 服务器」，默认 ws://127.0.0.1:3001
    3. 依赖：pip install websocket-client>=1.6.0（requirements.txt 已包含）
    4. 在设置页填写 WebSocket 地址、Token、QQ 号白名单、群号白名单

安全说明：
    白名单为空时不会响应任何人。agent 具备工具执行能力，务必只把
    可信的 QQ 号 / 群号加入白名单。
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

import requests

from engine import channel_bus

try:
    import websocket  # websocket-client
except ImportError:  # pragma: no cover
    websocket = None


# ── 配置读取 ────────────────────────────────────────────────
def _as_bool(v, default: bool = True) -> bool:
    """兼容布尔值和 "true"/"false" 字符串"""
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    if v is None:
        return default
    return bool(v)


def _as_float(v, default: float = 0.0) -> float:
    """兼容数字和字符串，解析失败回退默认值"""
    try:
        return float(str(v).strip())
    except Exception:
        return default


# 从 desktop / ha 配置里允许覆盖的键（新增 QQ 设置时记得加进来）
QQ_DISPLAY_KEYS = (
    "qq_show_thinking", "qq_reply_length", "qq_split_long",
    "qq_voice_enable", "qq_voice_emotion", "qq_voice_cooldown", "qq_voice_group",
)

QQ_CFG_KEYS = (
    "qq_enable", "qq_ws_url", "qq_access_token",
    "qq_allowed_uids", "qq_group_whitelist",
) + QQ_DISPLAY_KEYS


def _desktop_config() -> dict:
    """读取 desktop / ha 配置（与 lark_bot.py 优先级一致）"""
    # 1) 环境变量优先
    cfg = {
        "qq_enable": os.environ.get("QQ_ENABLE", "").lower() in ("1", "true", "yes"),
        "qq_ws_url": os.environ.get("QQ_WS_URL", ""),
        "qq_access_token": os.environ.get("QQ_ACCESS_TOKEN", ""),
        "qq_allowed_uids": os.environ.get("QQ_ALLOWED_UIDS", ""),
        "qq_group_whitelist": os.environ.get("QQ_GROUP_WHITELIST", ""),
    }
    if cfg["qq_ws_url"]:
        return cfg

    # 2) ha_config.json（服务器部署）
    used_ha = False
    try:
        cfg_path = Path(__file__).parent / "ha_config.json"
        if cfg_path.exists():
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if data.get("qq_ws_url"):
                for k in QQ_CFG_KEYS:
                    if k in data:
                        cfg[k] = data[k]
                used_ha = True
    except Exception:
        pass

    # 3) desktop config.json（GUI / 18765 后台）
    try:
        if os.name == "nt":
            root = Path(os.environ.get("APPDATA", str(Path.home()))) / "workingAgent"
        else:
            root = Path.home() / ".workingagent"
        f = root / "config.json"
        if f.exists():
            data = json.loads(f.read_text(encoding="utf-8-sig"))
            # ha_config 已确定连接参数时，只让桌面配置补显示类设置，避免连接被覆盖
            keys = QQ_DISPLAY_KEYS if used_ha else QQ_CFG_KEYS
            for k in keys:
                if k in data:
                    cfg[k] = data[k]
    except Exception:
        pass
    return cfg


def _parse_ids(raw) -> set:
    """'123,456，789 012' → {'123','456','789','012'}"""
    return {s for s in re.split(r"[,，;；\s]+", str(raw or "")) if s}


# ── QQ 表情映射 ────────────────────────────────────────────
# 常用 QQ 表情 id → 名称：收到的表情转成 [表情:名称] 供 AI 理解
FACE_NAMES = {
    "0": "惊讶", "1": "撇嘴", "2": "色", "3": "发呆", "4": "得意",
    "5": "流泪", "6": "害羞", "7": "闭嘴", "8": "睡", "9": "大哭",
    "10": "尴尬", "11": "发怒", "12": "调皮", "13": "呲牙", "14": "微笑",
    "15": "难过", "16": "酷", "17": "冷汗", "18": "抓狂", "19": "吐",
    "20": "偷笑", "21": "可爱", "22": "白眼", "23": "傲慢", "24": "饥饿",
    "25": "困", "26": "惊恐", "27": "流汗", "28": "憨笑", "29": "大兵",
    "30": "奋斗", "31": "咒骂", "32": "疑问", "33": "嘘", "34": "晕",
    "35": "折磨", "36": "衰", "37": "骷髅", "38": "敲打", "39": "再见",
    "40": "擦汗", "41": "抠鼻", "42": "鼓掌", "43": "糗大了", "44": "坏笑",
    "45": "左哼哼", "46": "右哼哼", "47": "哈欠", "48": "鄙视", "49": "委屈",
    "50": "快哭了", "51": "阴险", "52": "亲亲", "53": "吓", "54": "可怜",
    "55": "菜刀", "56": "西瓜", "57": "啤酒", "58": "篮球", "59": "乒乓",
    "60": "咖啡", "61": "饭", "62": "猪头", "63": "玫瑰", "64": "凋谢",
    "66": "爱心", "67": "心碎", "68": "蛋糕", "69": "闪电", "70": "炸弹",
    "71": "刀", "72": "足球", "74": "便便", "75": "月亮", "76": "太阳",
    "77": "礼物", "78": "拥抱", "79": "强", "80": "弱", "81": "握手",
    "82": "胜利", "83": "抱拳", "84": "勾引", "85": "拳头", "86": "差劲",
    "87": "爱你", "88": "NO", "89": "OK", "90": "爱情", "91": "飞吻",
    "92": "跳跳", "93": "发抖", "94": "怄火", "95": "转圈", "96": "磕头",
    "97": "回头", "98": "跳绳", "99": "挥手", "100": "激动",
}

# AI 回复里的 emoji → QQ 表情 id；未收录的 emoji 原样保留为文字
EMOJI_FACE = {
    "😊": "14", "🙂": "14", "😄": "14", "😁": "13", "😆": "13",
    "😂": "13", "🤣": "13", "😭": "5", "😢": "5", "🥲": "5",
    "😡": "11", "😠": "11", "😳": "6", "😴": "8", "😪": "8",
    "😏": "4", "😎": "16", "🤔": "32", "😅": "27", "😓": "27",
    "😱": "26", "😨": "26", "🤢": "19", "🤮": "19", "😍": "21",
    "😘": "52", "👍": "79", "👎": "80", "👏": "42", "🙏": "83",
    "🤝": "81", "✌": "82", "❤": "66", "💔": "67", "🌹": "63",
    "🍰": "68", "🍺": "57", "☕": "60", "⚽": "72", "🐷": "62",
}

# 回复里显式的表情标记：[face:14] 或 [表情:呲牙]（模型更容易用名字）
FACE_IDS = {v: k for k, v in FACE_NAMES.items()}
FACE_TOKEN_RE = re.compile(r"\[(?:face|表情):([^\[\]:]{1,10})\]")
FACE_MAX = 5          # 单条回复最多带 5 个表情，避免刷屏

# 本机单实例锁端口：桌面端和后台服务同时启动时，只允许一个 QQ 机器人运行
QQ_SINGLETON_PORT = 47931


# ── OneBot 11 客户端 ────────────────────────────────────────
class OneBotClient:
    """极简 OneBot 11 WS 客户端：收事件 + 调用 API（靠 echo 关联应答）"""

    def __init__(self, ws_url: str, token: str = ""):
        self.ws_url = (ws_url or "").strip()
        self.token = (token or "").strip()
        self.self_id = ""
        self._ws = None
        self._connected = threading.Event()
        self._pending = {}
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._on_event = None
        self._app = None
        self._fail_notified = False
        self._last_err = ""

    # ── 连接 ───────────────────────────────────────────
    def run(self, on_event):
        """阻塞运行；断线后由外层循环每 5 秒重连（失败不打印）"""
        if websocket is None:
            print("[QQBot] websocket-client 未安装，QQ 不可用")
            print("[QQBot] 安装: pip install websocket-client>=1.6.0")
            return
        if not self.ws_url:
            print("[QQBot] 未配置 QQ WebSocket 地址，跳过启动")
            return

        self._on_event = on_event
        header = [f"Authorization: Bearer {self.token}"] if self.token else []

        def on_open(ws):
            self._connected.set()
            self._fail_notified = False
            self._last_err = ""
            print(f"[QQBot] 已连接 OneBot: {self.ws_url}")

        def on_message(ws, raw):
            try:
                data = json.loads(raw)
            except Exception:
                return
            echo = data.get("echo")
            if echo:
                item = self._pending.get(echo)
                if item:
                    item[1] = data
                    item[0].set()
                return
            # 记录 bot 自身 QQ 号（事件里自带）
            sid = data.get("self_id")
            if sid:
                self.self_id = str(sid)
            if data.get("post_type") in ("message", "message_sent"):
                try:
                    self._on_event(data)
                except Exception as e:
                    print(f"[QQBot] 事件处理异常: {e}")

        def on_close(ws, code, msg):
            self._connected.clear()

        def on_error(ws, err):
            self._last_err = str(err)

        self._app = websocket.WebSocketApp(
            self.ws_url, header=header,
            on_open=on_open, on_message=on_message,
            on_close=on_close, on_error=on_error,
        )
        while not self._stop.is_set():
            try:
                # 不使用 reconnect 参数：首次连接被拒时它不会重试，
                # 由外层循环负责固定间隔重连（NapCat 后启动也能自动连上）
                self._app.run_forever(ping_interval=30, ping_timeout=10)
            except Exception as e:
                self._last_err = str(e)
            if self._stop.is_set():
                break
            # 每次断开/启动只提示一次，之后静默重试，连上后重置
            if not self._fail_notified:
                err = self._last_err or "连接断开"
                hint = ""
                if "10061" in err or "refused" in err.lower():
                    hint = "；请确认 NapCat 已启动、WS 地址和端口正确"
                print(f"[QQBot] 连接失败：{err}{hint}，5 秒后自动重试"
                      f"（后续不再重复提示）")
                self._fail_notified = True
            self._stop.wait(5)

    def stop(self):
        self._stop.set()
        self._connected.clear()
        try:
            if self._app:
                self._app.close()
        except Exception:
            pass

    # ── 调用 API ───────────────────────────────────────
    def call(self, action: str, params: dict = None, timeout: float = 20) -> dict:
        if not self._connected.is_set() or self._app is None:
            return {}
        echo = uuid.uuid4().hex
        ev = threading.Event()
        self._pending[echo] = [ev, None]
        payload = {"action": action, "params": params or {}, "echo": echo}
        try:
            with self._send_lock:
                self._app.send(json.dumps(payload, ensure_ascii=False))
            ev.wait(timeout)
        except Exception as e:
            print(f"[QQBot] 调用 {action} 失败: {e}")
        finally:
            item = self._pending.pop(echo, None)
        if not item or item[1] is None:
            return {}
        return item[1]

    # ── 发送 ───────────────────────────────────────────
    def send_private(self, user_id, message) -> dict:
        return self.call("send_private_msg", {"user_id": int(user_id), "message": message})

    def send_group(self, group_id, message) -> dict:
        return self.call("send_group_msg", {"group_id": int(group_id), "message": message})


# ── QQ 机器人 ───────────────────────────────────────────────
class QQBot:
    """把 QQ（OneBot 11）消息桥接到 agent.process()"""

    TEXT_LIMIT = 900          # 单条文本上限（QQ 长消息容易发送失败）
    SPLIT_CHARS = 300         # 分段模式下单段最大字数，超过再按句子切
    CONFIRM_TIMEOUT = 90      # 高风险操作确认等待上限（秒），超时自动拒绝
    ATTACHMENT_WAIT = 20.0    # 附件先到、指令未到时的等待窗口（秒）

    def __init__(self, agent, cfg: Optional[dict] = None):
        self._agent = agent
        self._cfg = cfg or _desktop_config()
        self._client = OneBotClient(self._cfg.get("qq_ws_url", ""),
                                    self._cfg.get("qq_access_token", ""))
        self._allowed = _parse_ids(self._cfg.get("qq_allowed_uids", ""))
        self._groups = _parse_ids(self._cfg.get("qq_group_whitelist", ""))
        self._user_locks = {}
        self._lock_guard = threading.Lock()
        self._thread = None
        from engine.attachment_buffer import PendingAttachments
        self._pending_attachments = PendingAttachments(self.ATTACHMENT_WAIT)
        self._pending_confirm = {}          # key -> {event, result}
        self._confirm_lock = threading.Lock()
        # 群聊旁听记录：{group_id: [{ts, name, text}]}，只作 @ 时的背景，不进记忆
        self._group_recent = {}
        self._group_lock = threading.Lock()
        # 仅 QQ 线路生效的显示设置
        self._show_thinking = _as_bool(self._cfg.get("qq_show_thinking"), True)
        self._split_long = _as_bool(self._cfg.get("qq_split_long"), True)
        # 语音相关
        self._voice_enable = _as_bool(self._cfg.get("qq_voice_enable"), False)
        self._voice_emotion = _as_float(self._cfg.get("qq_voice_emotion"), 0.7)
        self._voice_cooldown = _as_float(self._cfg.get("qq_voice_cooldown"), 600)
        self._voice_group = _as_bool(self._cfg.get("qq_voice_group"), False)
        self._last_voice = {}          # user_id -> 上次发语音的时间戳
        self._lock_sock = None

    def _acquire_singleton(self) -> bool:
        """占用本机固定端口，防止桌面端和后台服务各跑一个 QQ 机器人"""
        import socket
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", QQ_SINGLETON_PORT))
            s.listen(1)
            self._lock_sock = s
            return True
        except OSError:
            return False

    def set_agent(self, agent):
        """引擎重载时更新 agent 引用，无需重连 QQ"""
        self._agent = agent

    def start(self):
        if not self._cfg.get("qq_enable"):
            print("[QQBot] 未启用（设置里勾选「启用 QQ 机器人」后重启生效）")
            return False
        if not self._acquire_singleton():
            print("[QQBot] 本机已有另一个进程在运行 QQ 机器人，本进程跳过（避免重复回复）")
            return False
        if not self._allowed:
            print("[QQBot] 警告：QQ 号白名单为空，不会响应任何消息")
        self._thread = threading.Thread(target=self._client.run,
                                        args=(self._on_event,), daemon=True)
        self._thread.start()
        print("[QQBot] QQ 机器人已启动（OneBot 11 / NapCat）")
        channel_bus.register_sender("qq", self._send_proactive)
        channel_bus.register_media_sender("qq", self._send_media_proactive)
        return True

    def _send_proactive(self, user_id: str, text: str) -> bool:
        """供 ChannelBus 调用：桌面端不可见时把主动消息发到 QQ"""
        ret = self._client.send_private(user_id, text)
        return str(ret.get("status", "")) == "ok" or ret.get("retcode") == 0

    def _send_media_proactive(self, user_id: str, path: str,
                              kind: str = "image") -> bool:
        """供 ChannelBus 调用：主动发图片/文件到 QQ"""
        src = Path(path)
        if not src.is_file():
            return False
        try:
            if kind == "image":
                b64 = base64.b64encode(src.read_bytes()).decode()
                seg = {"type": "image", "data": {"file": f"base64://{b64}"}}
            else:
                b64 = base64.b64encode(src.read_bytes()).decode()
                seg = {"type": "file",
                       "data": {"file": f"base64://{b64}", "name": src.name}}
            ret = self._client.send_private(user_id, [seg])
            return str(ret.get("status", "")) == "ok" or ret.get("retcode") == 0
        except Exception as e:
            print(f"[QQBot] 主动发送{kind}失败: {e}")
            return False

    def stop(self):
        self._client.stop()
        try:
            if self._lock_sock:
                self._lock_sock.close()
        except Exception:
            pass
        self._lock_sock = None

    # ── 事件分发 ───────────────────────────────────────
    def _on_event(self, ev: dict):
        if ev.get("post_type") == "message_sent":
            return
        if str(ev.get("user_id")) == str(ev.get("self_id")):
            return
        threading.Thread(target=self._handle, args=(ev,), daemon=True).start()

    def _handle(self, ev: dict):
        try:
            self._handle_inner(ev)
        except Exception as e:
            print(f"[QQBot] 处理异常: {e}")

    def _handle_inner(self, ev: dict):
        kind = ev.get("message_type")            # private / group
        user_id = str(ev.get("user_id", ""))
        group_id = str(ev.get("group_id") or "")
        if not user_id:
            return

        # 白名单
        if user_id not in self._allowed:
            print(f"[QQBot] 忽略非白名单用户 {user_id}")
            return

        segs = self._segments(ev.get("message"))
        target = group_id if kind == "group" else user_id
        sender = ev.get("sender") or {}
        uname = (sender.get("card") or sender.get("nickname") or user_id).strip()

        group_ctx = ""
        if kind == "group":
            if group_id not in self._groups:
                print(f"[QQBot] 忽略非白名单群 {group_id}")
                return
            at_me = self._is_at_me(segs, ev.get("self_id"))
            # 群里所有消息都旁听记录（不 @ 也记），@ 时作为背景上下文注入
            entry = None
            text_preview = self._segs_text(segs)
            if text_preview:
                entry = self._remember_group(group_id, uname, text_preview)
            if not at_me:
                return    # 群里只在 @ 时响应
            group_ctx = self._group_context_text(group_id, exclude=entry)
        elif kind != "private":
            return

        uid = f"qq_group{group_id}_{user_id}" if kind == "group" else f"qq_{user_id}"
        channel_bus.remember_target(uid, target)
        self._handle_message(kind, target, user_id, uname, uid, segs, group_ctx)

    def _refresh_display_cfg(self):
        """每次处理消息前重读设置，改完保存即可生效，不用重启"""
        try:
            cfg = _desktop_config() or {}
            self._show_thinking = _as_bool(cfg.get("qq_show_thinking"), True)
            self._split_long = _as_bool(cfg.get("qq_split_long"), True)
            self._voice_enable = _as_bool(cfg.get("qq_voice_enable"), False)
            self._voice_emotion = _as_float(cfg.get("qq_voice_emotion"), 0.7)
            self._voice_cooldown = _as_float(cfg.get("qq_voice_cooldown"), 600)
            self._voice_group = _as_bool(cfg.get("qq_voice_group"), False)
        except Exception:
            pass

    def _handle_message(self, kind: str, target: str, user_id: str,
                        uname: str, uid: str, segs: list, group_ctx: str = ""):
        self._refresh_display_cfg()
        attachment, text, voice_in = self._collect(segs)

        # ① 高风险操作确认：y / n 优先消费，避免被当成新任务
        if self._resolve_pending_confirm(kind, target, user_id, text):
            return

        # ② 只有附件、没带文字：先暂存，等用户下一句指令再一起提交
        if (attachment and not text
                and ("[文件:" in attachment or "[图片:" in attachment)):
            self._pending_attachments.hold(
                uid,
                attachment,
                lambda att: self._run_and_reply(
                    kind, target, user_id, uname, att, group_ctx=group_ctx,
                    voice_in=voice_in),
            )
            self._reply(kind, target, "文件已收到，要我怎么处理？直接发指令即可。",
                        at_user=user_id if kind == "group" else "")
            return

        # ③ 文字到达：若刚发过附件，合并成一条任务
        held = self._pending_attachments.take(uid)
        user_input = " ".join(p for p in (held, attachment, text) if p).strip()
        if not user_input:
            user_input = "请分析以上内容"
        self._run_and_reply(kind, target, user_id, uname, user_input,
                            group_ctx=group_ctx, voice_in=voice_in)

    def _run_and_reply(self, kind: str, target: str, user_id: str,
                       uname: str, user_input: str, group_ctx: str = "",
                       voice_in: bool = False):
        at_user = user_id if kind == "group" else ""

        # 账号绑定 / 解绑指令：私聊里拦截，不进入对话
        if kind != "group":
            try:
                from engine.identity import handle_bind_command
                tip = handle_bind_command(
                    getattr(self._agent, "identity", None), user_input,
                    f"qq_{user_id}", "qq", f"QQ_{uname}"[:40])
                if tip:
                    self._reply(kind, target, tip)
                    return
            except Exception as e:
                print(f"[QQBot] 绑定指令处理失败: {e}")

        if self._show_thinking:
            self._reply(kind, target, "正在思考…", at_user=at_user)

        uid = (f"qq_group{target}_{user_id}" if kind == "group"
               else f"qq_{user_id}")
        result = {}
        try:
            from engine.executor import temp_confirm
            with temp_confirm(
                lambda name, params: self._channel_confirm(
                    kind, target, user_id, name, params)
            ):
                result = self._agent.process(
                    user_input,
                    override_uid=uid,
                    override_uname=f"QQ_{uname}"[:40],
                    channel="qq",
                    extra_context=group_ctx,
                )
            reply = (result.get("response") or result.get("reply")
                     or result.get("text") or "好的，我知道了。")
        except Exception as e:
            print(f"[QQBot] agent 处理失败: {e}")
            reply = f"抱歉，我遇到了一点问题：{e}"

        reply = self._deliver(kind, target, reply)
        if not reply.strip():
            reply = "（已完成）"

        # 满足条件时改发语音；合成/发送失败则回落到文字
        if self._should_voice(kind, user_id, user_input, result, voice_in):
            # 用户让唱歌时，MiMo 需要在文本开头加 (唱歌) 标签才会唱
            sing = any(k in (user_input or "") for k in ("唱歌", "唱首", "唱一个", "唱吧"))
            if self._send_voice(kind, target, user_id, reply,
                                at_user=at_user, sing=sing):
                return
        self._reply(kind, target, reply, at_user=at_user)

    # ── 高风险操作确认（QQ 里回复 y / n）──────────────
    def _resolve_pending_confirm(self, kind: str, target: str,
                                 user_id: str, text: str) -> bool:
        key = f"{kind}:{target}:{user_id}"
        with self._confirm_lock:
            entry = self._pending_confirm.get(key)
        if not entry or entry["event"].is_set():
            return False

        ans = (text or "").strip().lower()
        yes = {"y", "yes", "是", "允许", "同意", "可以", "好", "ok", "确认", "执行"}
        no = {"n", "no", "否", "拒绝", "不要", "不行", "取消", "停止"}
        if ans in yes:
            entry["result"] = True
        elif ans in no:
            entry["result"] = False
        else:
            self._reply(kind, target,
                        "请回复 y 允许 / n 拒绝（确认结束后再发其他指令）",
                        at_user=user_id if kind == "group" else "")
            return True
        entry["event"].set()
        return True

    def _channel_confirm(self, kind: str, target: str, user_id: str,
                         tool_name: str, params: dict) -> bool:
        key = f"{kind}:{target}:{user_id}"
        at_user = user_id if kind == "group" else ""
        entry = {"event": threading.Event(), "result": None}
        with self._confirm_lock:
            self._pending_confirm[key] = entry

        ok = False
        try:
            summary = json.dumps(params, ensure_ascii=False)
            if len(summary) > 600:
                summary = summary[:600] + "…"
            group_hint = "（群里请 @我 后回复）" if kind == "group" else ""
            self._reply(
                kind, target,
                f"⚠️ 需要你的许可\n"
                f"工具：{tool_name}\n参数：{summary}\n\n"
                f"回复 y 允许 / n 拒绝{group_hint}"
                f"（{self.CONFIRM_TIMEOUT} 秒未回复自动拒绝）",
                at_user=at_user,
            )
            entry["event"].wait(self.CONFIRM_TIMEOUT)
            ok = bool(entry["result"])
        finally:
            with self._confirm_lock:
                self._pending_confirm.pop(key, None)
            if entry["result"] is None:
                self._reply(kind, target,
                            f"⏱️ 确认超时，已自动拒绝：{tool_name}",
                            at_user=at_user)
            else:
                self._reply(kind, target,
                            "✅ 已允许执行" if entry["result"] else "🚫 已拒绝执行",
                            at_user=at_user)
        print(f"[QQBot] 高风险确认 {tool_name} → {ok}")
        return ok

    # ── 消息解析 ───────────────────────────────────────
    @staticmethod
    def _segments(message) -> list:
        if isinstance(message, list):
            return message
        if isinstance(message, str):
            return [{"type": "text", "data": {"text": message}}]
        return []

    @staticmethod
    def _is_at_me(segs: list, self_id) -> bool:
        if not self_id:
            return True     # 拿不到自己的 QQ 号时放行，避免完全不响应
        return any(s.get("type") == "at"
                   and str((s.get("data") or {}).get("qq")) == str(self_id)
                   for s in segs)

    @staticmethod
    def _segs_text(segs: list) -> str:
        """只取纯文本段（不含 @/图片/文件），用于群聊旁听记录"""
        return "".join(
            str((s.get("data") or {}).get("text", ""))
            for s in segs if s.get("type") == "text"
        ).strip()

    GROUP_CONTEXT_MAX = 20          # 群聊背景最多保留最近 20 条
    GROUP_CONTEXT_MAX_AGE = 1800    # 且只取最近 30 分钟内，更早的算冷场，不再加载

    def _remember_group(self, group_id: str, name: str, text: str) -> dict:
        """记录一条群消息（含未 @ 的），返回该条记录以便后续排除"""
        entry = {"ts": time.time(), "name": name, "text": text[:150]}
        with self._group_lock:
            lst = self._group_recent.setdefault(group_id, [])
            lst.append(entry)
            del lst[:-self.GROUP_CONTEXT_MAX]
        return entry

    def _group_context_text(self, group_id: str, exclude: dict = None) -> str:
        """把群聊旁听记录拼成背景文本，排除当前这条（它已作为输入传给 A 层）
        并跳过超过 GROUP_CONTEXT_MAX_AGE 的旧消息，隔久了就不再加载。"""
        cutoff = time.time() - self.GROUP_CONTEXT_MAX_AGE
        with self._group_lock:
            lst = [m for m in self._group_recent.get(group_id, [])
                   if m.get("ts", 0) >= cutoff]
        if exclude is not None:
            lst = [m for m in lst if m is not exclude]
        if not lst:
            return ""
        return "\n".join(
            f"[{time.strftime('%H:%M', time.localtime(m['ts']))}] "
            f"{m['name']}：{m['text']}"
            for m in lst
        )

    def _collect(self, segs: list):
        """返回 (附件标记, 纯文本, 是否含语音消息)"""
        texts, attachments = [], []
        has_voice = False
        for seg in segs:
            t = seg.get("type")
            data = seg.get("data") or {}
            if t == "text":
                texts.append(str(data.get("text", "")))
            elif t == "image":
                path = self._save_image(data)
                if path:
                    attachments.append(f"[图片:{path}]")
            elif t == "video":
                path = self._save_media(
                    str(data.get("url", "")),
                    str(data.get("file", "")),
                    "video", "mp4",
                    data.get("file_name") or data.get("name") or "")
                if path:
                    attachments.append(f"[视频:{path}]")
            elif t == "file":
                path = self._save_file(data)
                if path:
                    attachments.append(f"[文件:{path}]")
            elif t == "face":
                fid = str(data.get("id", ""))
                texts.append(f"[表情:{FACE_NAMES.get(fid, fid)}]")
            elif t == "mface":
                summary = data.get("summary") or data.get("name") or "动态表情"
                texts.append(f"[表情包:{summary}]")
            elif t in ("at", "reply", "json", "xml"):
                continue
            elif t == "record":
                has_voice = True
                heard = self._transcribe_record(data)
                if heard:
                    texts.append(f"[语音:{heard}]")
                else:
                    attachments.append("[语音]")
        return " ".join(attachments), "".join(texts).strip(), has_voice

    # ── QQ 语音：下载 → 转码 → 走配置的识别线路 ─────────
    def _transcribe_record(self, data: dict) -> str:
        """把 QQ 语音转成文字；失败返回空串，调用方保留 [语音] 占位"""
        src = self._fetch_record(data)
        if not src:
            return ""
        wav = self._record_to_wav(src)
        if not wav:
            return ""
        try:
            from engine.stt_engine import STTEngine
            from desktop.config import load_config
            cfg = load_config() or {}
            cfg.update(self._cfg or {})
            res = STTEngine(cfg).recognize_file(str(wav))
            if res.get("ok"):
                text = (res.get("text") or "").strip()
                if text:
                    print(f"[QQBot] 语音识别: {text[:60]}")
                    return text
            print(f"[QQBot] 语音识别失败: {res.get('error')}")
        except Exception as e:
            print(f"[QQBot] 语音识别异常: {e}")
        return ""

    def _fetch_record(self, data: dict) -> Optional[Path]:
        """拿到语音本地文件：先试 NapCat 给的路径，再查 get_record，最后下载 URL"""
        for raw in (data.get("file"), data.get("path")):
            if not raw:
                continue
            p = Path(str(raw).replace("file:///", "").replace("file://", ""))
            if p.is_file() and p.stat().st_size > 100:
                return p

        info = {}
        try:
            q = self._client.call("get_record", {
                "file": str(data.get("file") or data.get("file_id") or ""),
            })
            info = q.get("data") or {}
        except Exception as e:
            print(f"[QQBot] get_record 失败: {e}")

        for raw in (info.get("file"), info.get("path")):
            if not raw:
                continue
            p = Path(str(raw).replace("file:///", "").replace("file://", ""))
            if p.is_file() and p.stat().st_size > 100:
                return p

        url = str(data.get("url") or info.get("url") or "")
        if url.startswith("http"):
            try:
                r = requests.get(url, timeout=30)
                r.raise_for_status()
                from engine.inbox import save_bytes
                hint = f"{data.get('file') or ''}{info.get('file') or ''}".lower()
                ext = ".amr" if "amr" in hint else ".mp3"
                return save_bytes(r.content, f"voice_{int(time.time())}{ext}")
            except Exception as e:
                print(f"[QQBot] 语音下载失败: {e}")
        return None

    @staticmethod
    def _record_to_wav(src: Path) -> Optional[Path]:
        """amr/mp3 → 16k 单声道 wav，供识别引擎使用"""
        ff = shutil.which("ffmpeg")
        if not ff:
            try:
                import imageio_ffmpeg
                ff = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                ff = None
        if not ff:
            print("[QQBot] 未找到 ffmpeg，无法转码语音（请安装 ffmpeg 或 pip install imageio-ffmpeg）")
            return None
        out = Path(tempfile.gettempdir()) / f"qq_voice_{int(time.time())}.wav"
        try:
            subprocess.run(
                [ff, "-y", "-i", str(src), "-ar", "16000", "-ac", "1", str(out)],
                timeout=30, capture_output=True)
            if out.exists() and out.stat().st_size > 1000:
                return out
            print("[QQBot] ffmpeg 转码结果为空")
        except Exception as e:
            print(f"[QQBot] 语音转码失败: {e}")
        return None

    def _save_image(self, data: dict) -> Optional[Path]:
        url = data.get("url") or ""
        local = data.get("file") or ""
        b64 = data.get("base64") or ""
        if not url and not local and not b64:
            # 只有 file_id 的情况，向 OneBot 查询
            q = self._client.call("get_image", {"file": data.get("file_id") or local})
            info = (q.get("data") or {})
            url = info.get("url") or ""
            local = info.get("file") or info.get("path") or ""
            b64 = info.get("base64") or ""
        if b64 and not url and not local:
            return self._save_base64(b64, "img.png")
        return self._save_media(url, local, "img", "png")

    def _save_file(self, data: dict) -> Optional[Path]:
        url = data.get("url") or ""
        local = data.get("file") or ""
        b64 = data.get("base64") or ""
        name = data.get("file_name") or data.get("name") or data.get("file") or "file"
        if not url and not local and not b64 and (data.get("file_id") or local):
            q = self._client.call("get_file", {
                "file_id": data.get("file_id") or "",
                "file": data.get("file") or "",
            })
            info = (q.get("data") or {})
            url = info.get("url") or ""
            local = info.get("file") or info.get("path") or ""
            b64 = info.get("base64") or ""
            name = info.get("file_name") or info.get("name") or name
        if b64 and not url and not local:
            return self._save_base64(b64, name)
        return self._save_media(url, local, "file", "", name)

    @staticmethod
    def _save_base64(b64: str, name: str) -> Optional[Path]:
        try:
            from engine.inbox import save_bytes
            if "," in b64:
                b64 = b64.split(",", 1)[1]
            return save_bytes(base64.b64decode(b64), name)
        except Exception as e:
            print(f"[QQBot] base64 附件保存失败: {e}")
            return None

    def _save_media(self, url: str, local: str, prefix: str,
                    default_ext: str, name: str = "") -> Optional[Path]:
        try:
            from engine.inbox import save_bytes
            base = Path(local.replace("file:///", "").replace("file://", "")) if local else None
            if base and base.is_file():
                data = base.read_bytes()
                fname = name or base.name
            elif url.startswith("http"):
                r = requests.get(url, timeout=30)
                r.raise_for_status()
                data = r.content
                fname = name or Path(url.split("?")[0]).name or f"{prefix}.{default_ext}"
                if not Path(fname).suffix and default_ext:
                    fname = f"{fname}.{default_ext}"
            else:
                print(f"[QQBot] 附件保存失败：NapCat 未返回可下载地址 "
                      f"（file={local or '-'}）")
                return None
            return save_bytes(data, fname)
        except Exception as e:
            print(f"[QQBot] 媒体保存失败: {e}")
            return None

    # ── 回复与交付 ─────────────────────────────────────
    VOICE_TRIGGERS = ("发语音", "发个语音", "来段语音", "发段语音", "语音吧",
                      "听听你的声音", "换语音", "说给我听", "念给我听",
                      "用语音", "语音回复", "语音说", "唱歌", "唱首歌",
                      "唱一个", "唱吧", "语音读", "语音念", "念原文",
                      "读原文", "念给我", "读给我")
    VOICE_MAX_CHARS = 240        # 单条语音上限（约 60 秒）
    VOICE_MAX_SEGMENTS = 3       # 长文本最多拆 3 条语音，剩余转文字

    def _should_voice(self, kind: str, user_id: str,
                      user_text: str, result: dict,
                      voice_in: bool = False) -> bool:
        """语音触发：用户发来语音 / 明确要求 / 情绪强度达到阈值"""
        if not self._voice_enable:
            return False
        if kind == "group" and not self._voice_group:
            return False
        # 1) A 层在回复里主动选择了语音（输出状态，不是工具调用）
        if result.get("voice"):
            return time.time() - self._last_voice.get(user_id, 0) >= 60
        # 2) 用户发来语音，或明确要求（不受冷却限制，但 60 秒内仍限一次）
        if voice_in or any(t in (user_text or "") for t in self.VOICE_TRIGGERS):
            return time.time() - self._last_voice.get(user_id, 0) >= 60
        # 3) 情绪强度达到阈值，且过了冷却
        try:
            intensity = float((result.get("emotion") or {}).get("intensity", 0) or 0)
        except Exception:
            intensity = 0.0
        if intensity < self._voice_emotion:
            return False
        return time.time() - self._last_voice.get(user_id, 0) >= self._voice_cooldown

    @staticmethod
    def _voice_plain_text(text: str) -> str:
        """去掉产物标记、QQ 表情、emoji，只留可朗读的文字"""
        from engine.agent import strip_internal_markers
        plain = strip_internal_markers(text)
        plain = re.sub(r"\[(?:image|video|download|file):[^\]]*\]", "", plain)
        plain = FACE_TOKEN_RE.sub("", plain)
        # 括注是“打字/动作”描写，如（笑，打字很慢），念出来很怪
        plain = re.sub(r"（[^）]{0,30}）", "", plain)
        plain = re.sub(r"\[\[voice\]\]|【语音】|\[语音\]", "", plain)
        plain = re.sub(r"[\U0001F000-\U0001FAFF\u2190-\u2BFF]", "", plain)
        plain = re.sub(r"[*#`>|]", "", plain)
        plain = re.sub(r"\n+", "。", plain)
        return re.sub(r"。{2,}", "。", plain).strip()

    @staticmethod
    def _voice_chunks(text: str):
        """按句切成不超过 VOICE_MAX_CHARS 的段，最多 VOICE_MAX_SEGMENTS 段；返回 (段列表, 剩余文字)"""
        limit = QQBot.VOICE_MAX_CHARS
        max_seg = QQBot.VOICE_MAX_SEGMENTS
        if len(text) <= limit:
            return [text], ""

        parts, buf = [], ""
        for piece in re.split(r"(?<=[。！？!?；;…])", text):
            if not piece:
                continue
            if len(buf) + len(piece) <= limit:
                buf += piece
                continue
            if buf:
                parts.append(buf.strip())
                buf = ""
            while len(piece) > limit:
                parts.append(piece[:limit])
                piece = piece[limit:]
            buf = piece
        if buf.strip():
            parts.append(buf.strip())

        parts = [p for p in parts if p]
        return parts[:max_seg], "".join(parts[max_seg:])

    def _send_voice(self, kind: str, target: str, user_id: str,
                    text: str, at_user: str = "", sing: bool = False) -> bool:
        """合成语音并以 record 段发送；过长时拆成多条语音，失败降级为文件/文字"""
        plain = self._voice_plain_text(text)
        if sing:
            # 唱歌时去掉“来，唱给你听：”这类开场白，只唱后面的歌词
            for sep in ("：", ":"):
                if sep in plain:
                    tail = plain.split(sep, 1)[1].strip()
                    if len(tail) >= 8:
                        plain = tail
                    break
        if len(plain) < 2:
            print("[QQBot] 语音跳过：可朗读文本过短")
            return False

        chunks, leftover = self._voice_chunks(plain)
        if leftover:
            print(f"[QQBot] 文本较长：前 {len(chunks)} 段发语音，剩余 {len(leftover)} 字转文字")

        sent = 0
        for i, chunk in enumerate(chunks):
            ok = self._send_voice_once(
                kind, target, user_id, chunk,
                at_user if i == 0 else "", sing
            )
            if not ok:
                break
            sent += 1

        if not sent:
            print(f"[QQBot] 语音发送失败，回落文字（{len(plain)} 字）")
            return False
        if leftover:
            self._reply(kind, target, leftover, at_user=at_user)
        return True

    def _send_voice_once(self, kind: str, target: str, user_id: str,
                         plain: str, at_user: str = "", sing: bool = False) -> bool:
        """合成一段语音并发送；record 段失败时退回音频文件"""
        if len(plain) < 2 or len(plain) > self.VOICE_MAX_CHARS:
            return False
        try:
            from engine.tts_engine import get_tts
            path = get_tts().synthesize(plain, sing=sing)
        except Exception as e:
            print(f"[QQBot] 语音合成失败: {e}")
            return False
        if not path or not Path(path).exists():
            print(f"[QQBot] 语音合成无产物（{len(plain)} 字）")
            return False

        try:
            src = Path(path).resolve()
            # NapCat 在 Docker 里读不到宿主机绝对路径，统一用 base64 直传
            b64 = base64.b64encode(src.read_bytes()).decode()
            seg = {"type": "record", "data": {"file": f"base64://{b64}"}}
            segs = []
            if at_user:
                segs += [{"type": "at", "data": {"qq": str(at_user)}},
                         {"type": "text", "data": {"text": " "}}]
            segs.append(seg)
            r = self._send_group_or_private(kind, target, segs)
            if (r or {}).get("status") == "ok":
                self._last_voice[user_id] = time.time()
                print(f"[QQBot] 已发送语音（{len(plain)} 字）")
                return True

            # 语音段不被支持时退回文件发送
            print(f"[QQBot] 语音段发送失败，改发文件: {r}")
            seg = {"type": "file",
                   "data": {"file": f"base64://{b64}", "name": src.name}}
            r2 = self._send_group_or_private(kind, target, [seg])
            if (r2 or {}).get("status") == "ok":
                self._last_voice[user_id] = time.time()
                return True
            print(f"[QQBot] 语音文件也发送失败: {r2}")
        except Exception as e:
            print(f"[QQBot] 语音发送异常: {e}")
        return False

    def _reply(self, kind: str, target: str, text: str, at_user: str = ""):
        """发送文本：按自然段落分条发出（像人打完一段就发），并转 QQ 表情"""
        text = text or ""
        if not text.strip():
            return

        if self._split_long:
            # 按段落分条：每段一条消息，超长段落再按句子切
            chunks = self._split_paragraphs(text, self.SPLIT_CHARS)
        else:
            # 不分段：整段一次发出，仅在超过 QQ 单条上限时才硬切
            chunks = [text] if len(text) <= self.TEXT_LIMIT \
                else self._split_text(FACE_TOKEN_RE.sub("", text), self.TEXT_LIMIT)

        for i, chunk in enumerate(chunks):
            self._send_rich(kind, target, chunk,
                            at_user if i == 0 else "")   # 只在第一段 @，避免刷屏

    def _send_rich(self, kind: str, target: str, text: str, at_user: str = ""):
        """把一段文本连同其中的 [face:N]/emoji 一起发出"""
        tokens = self._tokenize(text)
        if not tokens:
            return
        segs = []
        if at_user:
            segs.append({"type": "at", "data": {"qq": str(at_user)}})
            segs.append({"type": "text", "data": {"text": " "}})
        faces = 0
        for k, v in tokens:
            if k == "face":
                if faces >= FACE_MAX:
                    continue
                faces += 1
                segs.append({"type": "face", "data": {"id": v}})
            else:
                segs.append({"type": "text", "data": {"text": v}})
        self._send_group_or_private(kind, target, segs)

    @staticmethod
    def _split_paragraphs(text: str, limit: int) -> list:
        """按自然段落切成多条消息；单段超过 limit 时再按句子切"""
        text = (text or "").strip()
        if not text:
            return []
        # 每个换行都算一次分条：写完一段就发出去
        blocks = [b.strip() for b in re.split(r"\n+", text) if b.strip()]
        if not blocks:
            return []

        chunks = []
        for block in blocks:
            if len(block) <= limit:
                chunks.append(block)
                continue
            buf = ""
            for part in re.split(r"(?<=[。！？!?；;])", block):
                if not part.strip():
                    continue
                if len(buf) + len(part) > limit and buf:
                    chunks.append(buf.strip())
                    buf = ""
                buf += part
            if buf.strip():
                # 整段没有句号又超长时，退化为按长度硬切
                if len(buf) > limit:
                    chunks.extend(QQBot._split_text(buf.strip(), limit))
                else:
                    chunks.append(buf.strip())
        return chunks

    @staticmethod
    def _tokenize(text: str) -> list:
        """切成 [('text', 文本) | ('face', 表情id)]，保持原始顺序"""
        toks, pos = [], 0
        for m in FACE_TOKEN_RE.finditer(text):
            if m.start() > pos:
                toks.extend(QQBot._emoji_tokens(text[pos:m.start()]))
            raw = m.group(1).strip()
            fid = raw if raw.isdigit() else FACE_IDS.get(raw, "")
            if fid:
                toks.append(("face", fid))
            pos = m.end()
        if pos < len(text):
            toks.extend(QQBot._emoji_tokens(text[pos:]))
        return toks

    @staticmethod
    def _emoji_tokens(s: str) -> list:
        """emoji → ('face', id)；不认识的字符归入文本"""
        toks, buf = [], ""
        for ch in s:
            if ch in ("\ufe0f", "\u200d"):   # 变体选择符 / 零宽连接符，丢弃
                continue
            fid = EMOJI_FACE.get(ch)
            if fid:
                if buf:
                    toks.append(("text", buf))
                    buf = ""
                toks.append(("face", fid))
            else:
                buf += ch
        if buf:
            toks.append(("text", buf))
        return toks

    @staticmethod
    def _split_text(text: str, limit: int = TEXT_LIMIT) -> list:
        text = text or ""
        if len(text) <= limit:
            return [text] if text.strip() else []
        chunks, buf = [], ""
        for line in text.splitlines(keepends=True):
            while len(line) > limit:
                if buf:
                    chunks.append(buf)
                    buf = ""
                chunks.append(line[:limit])
                line = line[limit:]
            if len(buf) + len(line) > limit:
                chunks.append(buf)
                buf = ""
            buf += line
        if buf:
            chunks.append(buf)
        return chunks

    def _deliver(self, kind: str, target: str, text: str) -> str:
        """把 [download:文件名:显示名] / [image:...] / [video:...] 发送为真实文件/图片/视频"""
        file_pat = re.compile(r"\[download:([^:\]]+):([^:\]]+)\]")
        image_pat = re.compile(r"\[image:([^:\]]+):([^:\]]+)\]")
        video_pat = re.compile(r"\[video:([^:\]]+):([^:\]]+)\]")
        from engine.agent import strip_internal_markers
        cleaned = file_pat.sub("", text)
        cleaned = image_pat.sub("", cleaned)
        cleaned = video_pat.sub("", cleaned).strip()
        cleaned = strip_internal_markers(cleaned)

        from engine import tool_scope
        for m in file_pat.finditer(text):
            try:
                src = tool_scope.resolve_delivery_path(m.group(1))
            except Exception:
                cleaned += f"\n（文件丢失：{m.group(1)}）"
                continue
            if not src.exists():
                cleaned += f"\n（文件丢失：{m.group(1)}）"
                continue
            try:
                b64 = base64.b64encode(src.read_bytes()).decode()
            except Exception as e:
                cleaned += f"\n（文件读取失败：{e}）"
                continue
            seg = {"type": "file",
                   "data": {"file": f"base64://{b64}", "name": m.group(2)}}
            r = self._send_group_or_private(kind, target, [seg])
            if (r or {}).get("status") != "ok":
                print(f"[QQBot] 文件发送失败: {r}")
                cleaned += f"\n（文件发送失败：{m.group(2)}）"
        for m in image_pat.finditer(text):
            try:
                src = tool_scope.resolve_delivery_path(m.group(1))
            except Exception:
                cleaned += f"\n（图片丢失：{m.group(1)}）"
                continue
            if not src.exists():
                cleaned += f"\n（图片丢失：{m.group(1)}）"
                continue
            try:
                b64 = base64.b64encode(src.read_bytes()).decode()
            except Exception as e:
                cleaned += f"\n（图片读取失败：{e}）"
                continue
            seg = {"type": "image", "data": {"file": f"base64://{b64}"}}
            r = self._send_group_or_private(kind, target, [seg])
            if (r or {}).get("status") != "ok":
                print(f"[QQBot] 图片发送失败: {r}")
                cleaned += f"\n（图片发送失败：{m.group(2)}）"
        for m in video_pat.finditer(text):
            try:
                src = tool_scope.resolve_delivery_path(m.group(1))
            except Exception:
                cleaned += f"\n（视频丢失：{m.group(1)}）"
                continue
            if not src.exists():
                cleaned += f"\n（视频丢失：{m.group(1)}）"
                continue
            try:
                b64 = base64.b64encode(src.read_bytes()).decode()
            except Exception as e:
                cleaned += f"\n（视频读取失败：{e}）"
                continue
            seg = {"type": "video",
                   "data": {"file": f"base64://{b64}", "name": m.group(2)}}
            r = self._send_group_or_private(kind, target, [seg])
            if (r or {}).get("status") != "ok":
                # 视频段不被支持时，退回普通文件发送
                print(f"[QQBot] 视频段发送失败，改发文件: {r}")
                seg = {"type": "file",
                       "data": {"file": f"base64://{b64}", "name": m.group(2)}}
                r2 = self._send_group_or_private(kind, target, [seg])
                if (r2 or {}).get("status") != "ok":
                    print(f"[QQBot] 视频文件也发送失败: {r2}")
                    cleaned += f"\n（视频发送失败：{m.group(2)}）"
        return cleaned

    def _send_group_or_private(self, kind: str, target: str, segs: list):
        if kind == "group":
            return self._client.send_group(target, segs)
        return self._client.send_private(target, segs)


# ── 便捷入口（main.py / server_start.py 共用）───────────────
def start_qq_bot(agent, cfg: Optional[dict] = None) -> Optional[QQBot]:
    """按配置启动 QQ 机器人；未启用返回 None"""
    try:
        merged = _desktop_config()
        if cfg:
            for k in QQ_CFG_KEYS:
                if k in cfg:
                    merged[k] = cfg[k]
        if not merged.get("qq_enable"):
            print("[QQBot] 未启用 QQ 机器人，跳过")
            return None
        bot = QQBot(agent, merged)
        if not bot.start():
            return None
        return bot
    except Exception as e:
        print(f"[QQBot] 启动失败: {e}")
        return None
