"""
workingAgent Web Chat — Claude 风格网页版
Flask + Flask-SocketIO 实现，共享同一个 ConsciousnessAgent 实例
由 main.py 调用 start_web_chat(agent, auth_manager) 启动
"""

import os
import json
import base64
import queue as _queue
import uuid
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from flask import Flask, request, session, jsonify, send_from_directory
from flask_socketio import SocketIO, emit

from engine.multiseg import multiseg

_multiseg = multiseg   # 共享单例（桌面/飞书等入口同队列）


# ── 全局共享实例（由 start_web_chat 注入）─────────────────
_agent = None
_auth_manager = None
_scheduler = None

# ── Flask App ───────────────────────────────────────────
app = Flask(
    __name__,
    static_folder=os.path.join(os.path.dirname(__file__), "web", "static"),
    template_folder=os.path.join(os.path.dirname(__file__), "web", "templates"),
)
def _load_secret_key() -> str:
    """优先环境变量；否则落盘到 data/.web_secret，保证重启后登录态不失效。"""
    env_key = os.environ.get("AGI_WEB_SECRET", "").strip()
    if env_key:
        return env_key
    secret_file = Path(__file__).parent / "data" / ".web_secret"
    try:
        if secret_file.exists():
            saved = secret_file.read_text(encoding="utf-8").strip()
            if saved:
                return saved
        secret_file.parent.mkdir(parents=True, exist_ok=True)
        saved = uuid.uuid4().hex
        secret_file.write_text(saved, encoding="utf-8")
        return saved
    except Exception as exc:  # noqa: BLE001
        print(f"[WebServer] secret_key 落盘失败，本次使用临时密钥：{exc}")
        return uuid.uuid4().hex


app.secret_key = _load_secret_key()
app.config.update(
    PERMANENT_SESSION_LIFETIME=timedelta(days=1),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)
socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    async_mode="threading",
    max_http_buffer_size=50 * 1024 * 1024,  # 50MB，支持大图片 base64 传输
)

# ── 聊天记录存储 ────────────────────────────────────────
CHAT_DIR = Path(__file__).parent / "web_chats"
CHAT_DIR.mkdir(parents=True, exist_ok=True)


def _get_chat_file(user_id: str) -> Path:
    safe_uid = user_id.replace("/", "_").replace("\\", "_")
    return CHAT_DIR / f"{safe_uid}.json"


def _load_chats(user_id: str) -> list:
    fp = _get_chat_file(user_id)
    if fp.exists():
        try:
            return json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []


def _save_chats(user_id: str, chats: list):
    fp = _get_chat_file(user_id)
    fp.write_text(json.dumps(chats, ensure_ascii=False, indent=2), encoding="utf-8")


def _check_auth() -> Optional[dict]:
    uid = session.get("user_id")
    if not uid:
        return None
    return {"user_id": uid, "name": session.get("name", "")}


# ── HTTP 路由 ───────────────────────────────────────────
@app.route("/")
def index():
    return send_from_directory(app.template_folder, "index.html")


@app.route("/api/login", methods=["POST"])
def login():
    global _auth_manager
    if not _auth_manager:
        return jsonify({"ok": False, "error": "认证服务未就绪"}), 503
    data = request.get_json(silent=True) or {}
    passphrase = data.get("passphrase", "").strip()
    if not passphrase:
        return jsonify({"ok": False, "error": "请输入密码短语"}), 400
    user = _auth_manager.verify_passphrase(passphrase)
    if not user:
        return jsonify({"ok": False, "error": "密码短语错误"}), 401
    session.permanent = True
    session["user_id"] = user.user_id
    session["name"] = user.name
    return jsonify({"ok": True, "name": user.name, "user_id": user.user_id})


@app.route("/api/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/me")
def me():
    info = _check_auth()
    if not info:
        return jsonify({"ok": False, "error": "未登录"}), 401
    return jsonify({"ok": True, "name": info["name"], "user_id": info["user_id"]})


# ── 跨渠道账号绑定 ───────────────────────────────
@app.route("/api/identity/code", methods=["POST"])
def identity_code():
    info = _check_auth()
    if not info:
        return jsonify({"ok": False, "error": "未登录"}), 401
    resolver = getattr(_agent, "identity", None) if _agent else None
    if not resolver:
        return jsonify({"ok": False, "error": "身份服务未就绪"}), 503
    code, err = resolver.make_code(info["user_id"])
    if err:
        return jsonify({"ok": False, "error": err}), 500
    return jsonify({"ok": True, "code": code, "expires_in": 300})


@app.route("/api/identity/links")
def identity_links():
    info = _check_auth()
    if not info:
        return jsonify({"ok": False, "error": "未登录"}), 401
    resolver = getattr(_agent, "identity", None) if _agent else None
    if not resolver:
        return jsonify({"ok": False, "error": "身份服务未就绪"}), 503
    return jsonify({"ok": True, "links": resolver.links(info["user_id"])})


@app.route("/api/identity/unlink", methods=["POST"])
def identity_unlink():
    info = _check_auth()
    if not info:
        return jsonify({"ok": False, "error": "未登录"}), 401
    resolver = getattr(_agent, "identity", None) if _agent else None
    if not resolver:
        return jsonify({"ok": False, "error": "身份服务未就绪"}), 503
    data = request.get_json(silent=True) or {}
    external_id = (data.get("external_id") or "").strip()
    if not external_id:
        return jsonify({"ok": False, "error": "缺少账号标识"}), 400
    ok, msg = resolver.unlink(external_id, person_id=info["user_id"])
    return jsonify({"ok": ok, "message": msg})


@app.route("/api/personality")
def get_personality():
    info = _check_auth()
    if not info:
        return jsonify({"ok": False, "error": "未登录"}), 401
    if not _agent:
        return jsonify({"ok": False, "error": "引擎未就绪"}), 503
    p = _agent.personality
    return jsonify({"ok": True, "personality": p.to_dict()})


@app.route("/api/personality", methods=["POST"])
def update_personality():
    info = _check_auth()
    if not info:
        return jsonify({"ok": False, "error": "未登录"}), 401
    if not _auth_manager or not _auth_manager.is_verified():
        return jsonify({"ok": False, "error": "需要身份验证"}), 403
    data = request.get_json(silent=True) or {}
    from desktop.config import PERSONALITY_FILE
    try:
        existing = {}
        if PERSONALITY_FILE.exists():
            existing = json.loads(PERSONALITY_FILE.read_text(encoding="utf-8"))
        existing.update(data)
        PERSONALITY_FILE.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if _agent:
            from engine.models import PersonalityCore
            _agent.personality = PersonalityCore.from_dict(existing)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/chats")
def list_chats():
    info = _check_auth()
    if not info:
        return jsonify({"ok": False, "error": "未登录"}), 401
    chats = _load_chats(info["user_id"])
    summaries = []
    for c in chats:
        msgs = c.get("messages", [])
        first_user = ""
        for m in msgs:
            if m.get("role") == "user":
                first_user = m.get("content", "")[:60]
                break
        summaries.append({
            "id": c.get("id", ""),
            "title": c.get("title", first_user or "新对话"),
            "created_at": c.get("created_at", ""),
            "updated_at": c.get("updated_at", ""),
            "message_count": len(msgs),
        })
    return jsonify({"ok": True, "chats": summaries})


@app.route("/api/chats/<chat_id>")
def get_chat(chat_id):
    info = _check_auth()
    if not info:
        return jsonify({"ok": False, "error": "未登录"}), 401
    chats = _load_chats(info["user_id"])
    for c in chats:
        if c.get("id") == chat_id:
            return jsonify({"ok": True, "chat": c})
    return jsonify({"ok": False, "error": "对话不存在"}), 404


@app.route("/api/chats/<chat_id>", methods=["DELETE"])
def delete_chat(chat_id):
    info = _check_auth()
    if not info:
        return jsonify({"ok": False, "error": "未登录"}), 401
    chats = _load_chats(info["user_id"])
    chats = [c for c in chats if c.get("id") != chat_id]
    _save_chats(info["user_id"], chats)
    return jsonify({"ok": True})


@app.route("/api/uploads/<path:filename>")
def serve_upload(filename):
    """聊天附件预览（只允许本人沙箱 uploads/）"""
    info = _check_auth()
    if not info:
        return jsonify({"error": "未登录"}), 401
    from engine import tool_scope
    d = tool_scope.sandbox_root(info["user_id"]) / "uploads"
    base = d.resolve()
    safe = (d / filename).resolve()
    if not str(safe).startswith(str(base)):
        return jsonify({"error": "禁止访问"}), 403
    if not safe.is_file():
        return jsonify({"error": "文件不存在"}), 404
    return send_from_directory(str(base), filename)


@app.route("/api/images/<path:filename>")
def serve_image(filename):
    from engine.image_gen import get_image_dir
    return send_from_directory(str(get_image_dir()), filename)


@app.route("/api/download/<path:filename>")
def download_file(filename):
    """下载生成的文件（Word/PPT/Excel/PDF 等）"""
    from pathlib import Path
    from engine import tool_scope
    # 访客文件在 downloads/users/<hash>/，只允许本人下载
    rel = filename.replace("\\", "/")
    if rel.startswith("users/"):
        uid = session.get("user_id") or ""
        if not rel.startswith(f"users/{tool_scope.person_hash(uid)}/"):
            return jsonify({"error": "禁止访问"}), 403
    base = Path(__file__).parent / "downloads"
    safe = (base / filename).resolve()
    if not str(safe).startswith(str(base.resolve())):
        return jsonify({"error": "禁止访问"}), 403
    if safe.exists() and safe.is_file():
        return send_from_directory(str(base), filename, as_attachment=True)
    return jsonify({"error": "文件不存在"}), 404


@app.route("/api/timed-tasks")
def list_timed_tasks():
    info = _check_auth()
    if not info:
        return jsonify({"ok": False, "error": "未登录"}), 401
    if not _scheduler:
        return jsonify({"ok": False, "error": "调度器未就绪"}), 503
    tasks = _scheduler.list_tasks(status="pending")
    return jsonify({"ok": True, "tasks": tasks})


@app.route("/api/upload_image", methods=["POST"])
def upload_image():
    """上传图片（base64 格式），返回保存路径供聊天使用"""
    info = _check_auth()
    if not info:
        return jsonify({"ok": False, "error": "未登录"}), 401

    import base64
    data = request.get_json(silent=True) or {}
    b64_data = data.get("data", "")
    filename = data.get("filename", "image.jpg")
    if not b64_data:
        return jsonify({"ok": False, "error": "未选择文件"}), 400

    try:
        from engine.image_gen import get_image_dir
        from datetime import datetime
        img_dir = get_image_dir() / "uploads"
        img_dir.mkdir(parents=True, exist_ok=True)
        safe_name = f"upload_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{filename}"
        save_path = img_dir / safe_name

        if "," in b64_data:
            b64_data = b64_data.split(",", 1)[1]
        content = base64.b64decode(b64_data)

        with open(save_path, "wb") as f:
            f.write(content)

        print(f"[WebChat] 图片已保存: {save_path} ({len(content)} bytes)")
        return jsonify({
            "ok": True,
            "image_url": f"/api/images/uploads/{safe_name}",
            "image_path": str(save_path),
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/update_location", methods=["POST"])
def update_location():
    """接收浏览器上报的 GPS 坐标"""
    try:
        from hardware.location_resolver import update_browser_gps
        data = request.get_json(force=True)
        update_browser_gps(
            float(data.get("lat", 0)),
            float(data.get("lng", 0)),
            float(data.get("accuracy", 0)),
        )
        return jsonify({"ok": True})
    except Exception as e:
        print(f"[WebServer] 更新位置失败: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


# ── WebSocket 事件 ──────────────────────────────────────
@socketio.on("connect")
def on_connect():
    # cookie 还有效时自动恢复登录，刷新/重连/切后台回来都不用再输密码
    uid = session.get("user_id")
    if uid:
        emit("auth_result", {
            "ok": True,
            "name": session.get("name", ""),
            "user_id": uid,
        })
    else:
        emit("auth_result", {"ok": False, "error": ""})

@socketio.on("login")
def on_login(data):
    global _auth_manager
    if not _auth_manager:
        emit("auth_result", {"ok": False, "error": "认证服务未就绪"})
        return
    passphrase = (data.get("passphrase") or "").strip()
    if not passphrase:
        emit("auth_result", {"ok": False, "error": "请输入密码短语"})
        return
    user = _auth_manager.verify_passphrase(passphrase)
    if not user:
        emit("auth_result", {"ok": False, "error": "密码短语错误"})
        return
    session.permanent = True
    session["user_id"] = user.user_id
    session["name"] = user.name
    emit("auth_result", {"ok": True, "name": user.name, "user_id": user.user_id})

@socketio.on("logout")
def on_logout():
    session.clear()
    emit("auth_result", {"ok": False, "error": "已退出"})


# ── 实时语音（豆包 Seeduplex，浏览器直接通话）──────────
_rv_sessions: dict = {}
_rv_lock = threading.Lock()


class _BrowserAudio:
    """把 RealtimeVoiceClient 的音频读写接到浏览器。

    浏览器通过 Socket.IO 发 16k PCM 上行，服务器把 24k PCM 回传，
    由浏览器 Web Audio 播放；服务端不需要声卡。
    """

    def __init__(self, sid: str):
        self.sid = sid
        self.mic_queue: "_queue.Queue[bytes]" = _queue.Queue(maxsize=64)

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def play(self, data: bytes) -> None:
        if not data:
            return
        try:
            socketio.emit(
                "rv:audio",
                {"data": base64.b64encode(data).decode("ascii")},
                to=self.sid,
            )
        except Exception:
            pass

    def clear_playback(self) -> None:
        try:
            socketio.emit("rv:clear", {}, to=self.sid)
        except Exception:
            pass


@socketio.on("rv:start")
def on_rv_start(data=None):
    info = _check_auth()
    if not info:
        emit("rv:event", {"kind": "error", "text": "未登录"})
        return
    sid = request.sid
    mode = str((data or {}).get("mode") or "realtime").lower()
    with _rv_lock:
        if sid in _rv_sessions:
            emit("rv:event", {"kind": "error", "text": "当前已有通话在进行"})
            return
        _rv_sessions[sid] = None  # 占位，避免重复启动

    audio = _BrowserAudio(sid)

    def _on_event(kind: str, text: str):
        socketio.emit("rv:event", {"kind": kind, "text": text}, to=sid)

    try:
        if mode == "fast":
            from fast_voice.config import load_settings as load_fast_settings
            from fast_voice.pipeline import FastVoiceSession

            fast = load_fast_settings()
            main = fast.main or {}
            has_key = bool(main.get("api_key")) or any(
                bool(v) for v in (main.get("api_keys") or {}).values()
            )
            if not has_key:
                with _rv_lock:
                    _rv_sessions.pop(sid, None)
                emit("rv:event", {
                    "kind": "error",
                    "text": "未配置主 LLM API Key，请先在 18765 设置页填写",
                })
                return
            fast.user_id = info.get("user_id") or fast.user_id
            fast.user_name = info.get("name") or fast.user_name
            session = FastVoiceSession(
                fast, audio=audio, on_event=_on_event, agent=_agent
            )
        else:
            from realtime_voice.client import RealtimeVoiceClient
            from realtime_voice.config import load_settings

            settings = load_settings()
            if not settings.api_key:
                with _rv_lock:
                    _rv_sessions.pop(sid, None)
                emit("rv:event", {
                    "kind": "error",
                    "text": "未填写实时语音 API Key，请在 18765 设置页或桌面端设置里填写",
                })
                return
            # 浏览器端通话：服务端不碰声卡，回铃音与采集都在浏览器完成
            settings.input_device = None
            settings.output_device = None
            settings.ringback = False
            settings.verbose = False
            settings.user_id = info.get("user_id") or settings.user_id
            settings.user_name = info.get("name") or settings.user_name
            session = RealtimeVoiceClient(settings, audio=audio, on_event=_on_event)
    except Exception as exc:  # noqa: BLE001
        with _rv_lock:
            _rv_sessions.pop(sid, None)
        emit("rv:event", {"kind": "error", "text": f"语音模块不可用：{exc}"})
        return

    with _rv_lock:
        _rv_sessions[sid] = session

    emit("rv:event", {
        "kind": "status",
        "text": "正在建立快速语音…" if mode == "fast" else "正在建立通话…",
    })

    def _runner():
        import asyncio as _asyncio

        try:
            _asyncio.run(session.run())
        except Exception as exc:  # noqa: BLE001
            socketio.emit("rv:event", {"kind": "error", "text": str(exc)}, to=sid)
        finally:
            with _rv_lock:
                _rv_sessions.pop(sid, None)
            socketio.emit("rv:ended", {}, to=sid)

    threading.Thread(target=_runner, daemon=True).start()


@socketio.on("rv:audio")
def on_rv_audio(data):
    client = _rv_sessions.get(request.sid)
    if client is None:
        return
    b64 = (data or {}).get("data") or ""
    if not b64:
        return
    try:
        pcm = base64.b64decode(b64)
    except Exception:
        return
    q = client.audio.mic_queue
    try:
        q.put_nowait(pcm)
    except _queue.Full:
        try:
            q.get_nowait()
        except _queue.Empty:
            pass
        try:
            q.put_nowait(pcm)
        except _queue.Full:
            pass


@socketio.on("rv:stop")
def on_rv_stop(_data=None):
    client = _rv_sessions.get(request.sid)
    if client is not None:
        client.request_stop()


@socketio.on("disconnect")
def on_disconnect(*_args):
    sid = request.sid
    with _rv_lock:
        client = _rv_sessions.pop(sid, None)
    if client is not None:
        client.request_stop()


# ── 附件上传（WebSocket，绕过 HTTP cookie 认证问题）────
_UPLOAD_KINDS = {
    **{e: "image" for e in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")},
    **{e: "video" for e in (".mp4", ".mov", ".webm", ".avi", ".mkv")},
}


def _save_web_upload(data: dict) -> dict:
    """保存聊天附件到当前用户沙箱 uploads/，返回本地路径与类型"""
    info = _check_auth()
    if not info:
        return {"ok": False, "error": "未登录"}

    import base64
    import re as _re
    from pathlib import Path as _Path
    from engine import tool_scope

    b64_data = data.get("data", "") or ""
    filename = data.get("filename") or "file"
    if not b64_data:
        return {"ok": False, "error": "未选择文件"}

    ext = _Path(filename).suffix.lower()
    kind = _UPLOAD_KINDS.get(ext)
    if not kind:
        return {"ok": False,
                "error": f"目前只支持图片和视频（收到 {ext or filename}）"}

    try:
        if "," in b64_data:
            b64_data = b64_data.split(",", 1)[1]
        content = base64.b64decode(b64_data)
    except Exception as e:
        return {"ok": False, "error": f"文件解码失败: {e}"}
    if len(content) > 40 * 1024 * 1024:
        return {"ok": False, "error": "文件不能超过 40MB"}

    upload_dir = tool_scope.sandbox_root(info["user_id"]) / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    safe = _re.sub(r"[^A-Za-z0-9_.-]", "_", filename)[-80:] or f"upload{ext}"
    name = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{safe}"
    save_path = upload_dir / name
    save_path.write_bytes(content)

    url = f"/api/uploads/{name}"
    print(f"[WebChat] 附件已保存: {save_path} ({len(content)} bytes, {kind})")
    result = {"ok": True, "file_path": str(save_path), "file_kind": kind,
              "file_url": url, "filename": filename}
    if kind == "image":
        result["image_path"] = str(save_path)
        result["image_url"] = url
    return result


@socketio.on("upload_file")
def on_upload_file(data):
    return _save_web_upload(data)


@socketio.on("upload_image")
def on_upload_image(data):
    """旧接口保留，内部同样落到用户沙箱"""
    return _save_web_upload(data)


# ── 高风险操作确认（网页端）──────────────────────────
_pending_confirms: dict = {}
_pending_confirms_lock = threading.Lock()


@socketio.on("confirm:reply")
def on_confirm_reply(data):
    """前端确认框回传：允许/拒绝，以及是否本任务都允许"""
    info = _check_auth()
    if not info:
        return
    data = data or {}
    cid = str(data.get("id") or "")
    with _pending_confirms_lock:
        entry = _pending_confirms.get(cid)
    if not entry or entry.get("user_id") != info["user_id"]:
        return
    entry["approved"] = bool(data.get("approved"))
    entry["remember"] = bool(data.get("remember"))
    entry["event"].set()


@socketio.on("chat:message")
def on_chat_message(data):
    info = _check_auth()
    if not info:
        emit("auth_result", {"ok": False,
                             "error": "登录已过期，请重新登录"})
        emit("error", {"message": "未登录"})
        return
    if not _agent:
        emit("error", {"message": "引擎未就绪"})
        return

    message = data.get("message", "").strip()
    chat_id = data.get("chat_id", "")
    image_path = data.get("image_path", "").strip()
    image_url = data.get("image_url", "").strip()
    file_path = data.get("file_path", "").strip()
    file_kind = (data.get("file_kind", "") or "").strip().lower()

    # 如果有附件，拼接到消息文本中（图片/视频/文件）
    marker_path = file_path or image_path
    if marker_path:
        kind = file_kind or ("image" if image_path else "file")
        tag = {"image": "图片", "video": "视频"}.get(kind, "文件")
        message = (f"{message} [{tag}:{marker_path}]" if message
                   else f"[{tag}:{marker_path}]")

    if not message:
        return

    user_id = info["user_id"]
    user = _auth_manager.get_user(user_id) if _auth_manager else None
    if _auth_manager and user:
        _auth_manager.login(user)

    chats = _load_chats(user_id)
    chat = None
    if chat_id:
        for c in chats:
            if c.get("id") == chat_id:
                chat = c
                break
    if not chat:
        chat_id = uuid.uuid4().hex[:12]
        chat = {
            "id": chat_id,
            "title": message[:40],
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
            "messages": [],
        }
        chats.insert(0, chat)

    user_msg = {
        "role": "user",
        "content": message,
        "timestamp": datetime.now().isoformat(),
    }
    if image_url:
        user_msg["image_url"] = image_url
    if data.get("file_kind") == "video":
        user_msg["file_url"] = data.get("file_url", "")
        user_msg["file_name"] = data.get("file_name", "")
    chat["messages"].append(user_msg)

    emit("chat:typing", {"chat_id": chat_id})

    from pathlib import Path as _Path

    def _with_img_markers(result):
        """把工具生成的图片链接拼进 response，保留 [img:...] 标记（合并不切坏）"""
        r = result if isinstance(result, dict) else {}
        text = r.get("response", "") or str(result)
        for step in (r.get("tool_steps", []) or []):
            sr = step.get("result", {})
            if isinstance(sr, dict) and sr.get("image_path"):
                marker = f"[img:/api/images/{_Path(sr['image_path']).name}]"
                if marker not in text:   # 幂等：route 会多次回调，避免重复追加
                    text += f"\n{marker}"
        r["response"] = text
        return r

    def _persist_turn(result):
        """持久化一轮助手回复到 chat（历史保持各轮自然）"""
        r = _with_img_markers(result)
        ai_msg = {
            "role": "assistant",
            "content": r.get("response", ""),
            "timestamp": datetime.now().isoformat(),
            "tool_steps": r.get("tool_steps", []),
            "tools_used": r.get("tools_used", []),
            "emotion": r.get("emotion", {}),
        }
        chat["messages"].append(ai_msg)
        return ai_msg

    def _emit_final(result):
        """合并结果只发一次；覆盖最后一条为合并文本，避免重复气泡"""
        r = _with_img_markers(result)
        if chat["messages"] and chat["messages"][-1].get("role") == "assistant":
            chat["messages"][-1]["content"] = r.get("response", "")
            chat["messages"][-1]["tool_steps"] = r.get("tool_steps", [])
            chat["messages"][-1]["emotion"] = r.get("emotion", {})
            ai_msg = chat["messages"][-1]
        else:
            ai_msg = _persist_turn(result)
        chat["updated_at"] = datetime.now().isoformat()
        _save_chats(user_id, chats)
        emit("chat:reply", {"chat_id": chat_id, "message": ai_msg})
        if not data.get("chat_id"):
            emit("chat:created", {"chat_id": chat_id, "title": chat["title"]})

    # ── 本任务内的高风险操作确认 ──
    task_allowed = set()

    def _confirm_tool(tool_name, params):
        """网页端确认：授权等级放行 → 弹窗询问 → 90 秒超时拒绝"""
        from engine import confirm_policy
        if tool_name in task_allowed or confirm_policy.should_auto_allow(tool_name, params):
            return True
        d = confirm_policy.describe(tool_name, params)
        cid = uuid.uuid4().hex[:8]
        entry = {"user_id": user_id, "event": threading.Event(),
                 "approved": False, "remember": False}
        with _pending_confirms_lock:
            _pending_confirms[cid] = entry
        try:
            emit("confirm:request", {
                "id": cid, "tool": tool_name,
                "title": d["title"], "summary": d["summary"],
                "impact": d["impact"], "raw_label": d["raw_label"],
                "raw": d["raw"], "language": d["language"], "timeout": 90,
            })
            entry["event"].wait(timeout=90)
        finally:
            with _pending_confirms_lock:
                _pending_confirms.pop(cid, None)
        if not entry["approved"]:
            return False
        if entry["remember"]:
            task_allowed.add(tool_name)
        return True

    from engine.executor import temp_confirm
    try:
        with temp_confirm(_confirm_tool):
            _multiseg.route(
                _agent,
                user_id,
                message,
                process_fn=lambda m: _agent.process(m, role="owner"),
                emit_fn=_emit_final,
                on_each=_persist_turn,
            )
    except Exception as e:
        # 整段失败（连一问都没算出）→ 兜底交付错误提示
        ai_msg = {
            "role": "assistant",
            "content": f"引擎错误：{e}",
            "timestamp": datetime.now().isoformat(),
            "tool_steps": [],
            "tools_used": [],
            "emotion": {},
        }
        chat["messages"].append(ai_msg)
        chat["updated_at"] = datetime.now().isoformat()
        _save_chats(user_id, chats)
        emit("chat:reply", {"chat_id": chat_id, "message": ai_msg})
        if not data.get("chat_id"):
            emit("chat:created", {"chat_id": chat_id, "title": chat["title"]})


@socketio.on("chat:stop")
def on_chat_stop(data):
    emit("chat:stopped", {"chat_id": data.get("chat_id", "")})


@socketio.on("get_chat_list")
def on_get_chat_list():
    info = _check_auth()
    if not info:
        emit("chat:list", [])
        return
    chats = _load_chats(info["user_id"])
    result = []
    for c in chats:
        result.append({
            "id": c.get("id", ""),
            "title": c.get("title", "新对话"),
            "created_at": c.get("created_at", ""),
            "updated_at": c.get("updated_at", ""),
            "message_count": len(c.get("messages", [])),
            "starred": c.get("starred", False),
        })
    emit("chat:list", result)


@socketio.on("load_chat")
def on_load_chat(data):
    info = _check_auth()
    if not info:
        emit("error", {"message": "未登录"})
        return
    chat_id = data.get("chat_id", "")
    chats = _load_chats(info["user_id"])
    for c in chats:
        if c.get("id") == chat_id:
            emit("chat:loaded", {
                "chat_id": c["id"],
                "title": c.get("title", "新对话"),
                "messages": c.get("messages", []),
            })
            return
    emit("error", {"message": "对话不存在"})


@socketio.on("delete_chat")
def on_delete_chat(data):
    info = _check_auth()
    if not info:
        emit("error", {"message": "未登录"})
        return
    chat_id = data.get("chat_id", "")
    chats = _load_chats(info["user_id"])
    chats = [c for c in chats if c.get("id") != chat_id]
    _save_chats(info["user_id"], chats)
    emit("chat:list", [])


@socketio.on("rename_chat")
def on_rename_chat(data):
    info = _check_auth()
    if not info:
        return
    chat_id = data.get("chat_id", "")
    title = (data.get("title") or "").strip()
    if not chat_id or not title:
        return
    chats = _load_chats(info["user_id"])
    for c in chats:
        if c.get("id") == chat_id:
            c["title"] = title
            break
    _save_chats(info["user_id"], chats)


@socketio.on("list_timed_tasks")
def on_list_timed_tasks():
    tasks = []
    if _scheduler:
        for status in ["pending", "done", "cancelled", "expired"]:
            tasks.extend(_scheduler.list_tasks(status=status))
    emit("timed_task_list", tasks)


@socketio.on("get_tool_list")
def on_get_tool_list():
    tools = []
    try:
        from engine.tools import TOOL_REGISTRY
        for name, info in TOOL_REGISTRY.items():
            schema = info.get("schema", {})
            desc = schema.get("description", "")
            risk = info.get("risk", "low")
            params = schema.get("input_schema", {}).get("properties", {})
            param_names = list(params.keys())
            tools.append({
                "name": name,
                "description": desc,
                "risk": risk,
                "params": param_names,
            })
    except Exception:
        pass
    emit("tool_list", tools)


# ── 定时任务推送 ────────────────────────────────────────
def push_to_web(event: str, data: dict) -> None:
    """通用主动推送：把事件广播给所有已连接的 Web 客户端。

    供后台任务 / agent 主动推消息（子任务完成、结果送达等），
    无需用户先发消息。前端监听对应 event 即可。线程安全（socketio 内部处理）。
    """
    try:
        payload = dict(data or {})
        payload.setdefault("timestamp", datetime.now().isoformat())
        socketio.emit(event, payload)
    except Exception:
        pass


def _on_timed_task_for_web(task: dict):
    """定时任务触发时，通过 SocketIO 推送到所有已连接的 Web 客户端"""
    action = task.get("action", "speak")
    content = task.get("content", "")
    params = task.get("action_params", {})
    if action == "speak":
        message = params.get("message", content)
    elif action == "tool":
        message = f"（定时任务）执行了 {params.get('tool_name', '工具')}"
    else:
        message = content
    socketio.emit("timed:reminder", {
        "message": message,
        "task_content": content,
        "timestamp": datetime.now().isoformat(),
    })


# ── 对外启动接口 ────────────────────────────────────────
def _port_occupied(host: str, port: int) -> bool:
    """探测端口是否真的被监听。

    不能只用 bind 判断：旧连接 TIME_WAIT 时普通 bind 会失败，
    但 Werkzeug 启动时带 SO_REUSEADDR，本来可以正常绑定。
    所以先用 connect 判断有没有真正的监听者，再用带 SO_REUSEADDR 的 bind 复核。
    """
    import socket
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "", "::") else host
    try:
        with socket.create_connection((probe_host, port), timeout=0.5):
            return True
    except OSError:
        pass
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind((host, port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def start_web_chat(agent, auth_manager, scheduler=None, host="0.0.0.0", port=18767):
    """在 daemon 线程里启动 Flask-SocketIO 服务，不阻塞 Qt 主线程"""
    global _agent, _auth_manager, _scheduler
    _agent = agent
    _auth_manager = auth_manager
    _scheduler = scheduler

    def _run():
        import socket
        # 启动前探测端口，避免上一个实例未退出时静默失败
        if _port_occupied(host, port):
            print(f"[WebChat] ⚠️ 端口 {port} 已被占用，网页聊天未启动")
            print("[WebChat] 请关闭残留的旧进程后重启应用")
            return

        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = "本机IP"
        print(f"\n🌐 网页版访问 → http://{ip}:{port}")
        print(f"💻 本机访问 → http://localhost:{port}")
        print(f"🔑 登录方式：桌面端密码短语\n")
        try:
            socketio.run(app, host=host, port=port,
                         allow_unsafe_werkzeug=True, log_output=False)
        except Exception as e:
            print(f"[WebChat] ⚠️ 网页聊天启动失败：{e}")

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t
