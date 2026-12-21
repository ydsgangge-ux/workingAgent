"""
workingAgent Console Server v2
- 由 main.py 调用 start_server(agent, auth_manager) 启动
- 完全共享同一个 ConsciousnessAgent 实例和 memory.db
- 手机用桌面端密码短语登录，记忆/人格完全互通
"""

import os
import json
import secrets
import threading
from pathlib import Path
from datetime import datetime, timedelta
from typing import Optional

try:
    from fastapi import FastAPI, HTTPException, Depends, Request, Response
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import HTMLResponse, FileResponse, PlainTextResponse
    from pydantic import BaseModel
    import uvicorn
except ImportError:
    raise ImportError("请先安装依赖：pip install fastapi uvicorn")

try:
    import jwt as pyjwt
except ImportError:
    raise ImportError("请先安装：pip install PyJWT")

# ── 全局共享实例（由 start_server 注入）─────────────────────
_agent        = None
_auth_manager = None
_SECRET_KEY   = os.environ.get("AGI_SECRET_KEY", secrets.token_hex(32))
ALGORITHM     = "HS256"
TOKEN_EXPIRE_DAYS = 30

# ── JWT ──────────────────────────────────────────────────────
def _create_token(user_id: str, name: str) -> str:
    payload = {
        "sub":  user_id,
        "name": name,
        "exp":  datetime.utcnow() + timedelta(days=TOKEN_EXPIRE_DAYS),
    }
    return pyjwt.encode(payload, _SECRET_KEY, algorithm=ALGORITHM)

def _decode_token(token: str) -> Optional[dict]:
    try:
        return pyjwt.decode(token, _SECRET_KEY, algorithms=[ALGORITHM])
    except Exception:
        return None

def _get_current_user(request: Request) -> dict:
    token = request.cookies.get("agi_token")
    if not token:
        ah = request.headers.get("Authorization", "")
        if ah.startswith("Bearer "):
            token = ah[7:]
    if not token:
        raise HTTPException(status_code=401, detail="未登录")
    payload = _decode_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="登录已过期")
    if _auth_manager:
        user = _auth_manager.get_user(payload["sub"])
        if not user:
            raise HTTPException(status_code=401, detail="账户不存在")
    return {"user_id": payload["sub"], "name": payload.get("name", "")}

# ── FastAPI ──────────────────────────────────────────────────
app = FastAPI(title="workingAgent Console", docs_url=None, redoc_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── 简易登录速率限制 ──────────────────────────────────────
_login_attempts: dict[str, list[float]] = {}
_LOGIN_MAX = 5          # 最大尝试次数
_LOGIN_WINDOW = 300     # 时间窗口（秒）
_LOGIN_LOCKOUT = 60     # 锁定时长（秒）

class LoginRequest(BaseModel):
    passphrase: str

class ChatRequest(BaseModel):
    message: str = ""
    image: Optional[str] = None
    file_path: str = ""
    file_kind: str = ""

class SimLifeModeRequest(BaseModel):
    enabled: bool

# ── 路由 ─────────────────────────────────────────────────────
@app.post("/api/login")
async def login(req: LoginRequest, response: Response):
    if not _auth_manager:
        raise HTTPException(status_code=503, detail="认证服务未就绪")

    # 速率限制
    import time as _time
    now = _time.time()
    ip = "unknown"
    attempts = _login_attempts.get(ip, [])
    # 清除过期记录
    attempts = [t for t in attempts if now - t < _LOGIN_WINDOW]
    # 检查是否锁定
    if len(attempts) >= _LOGIN_MAX:
        last = attempts[-_LOGIN_MAX]
        if now - last < _LOGIN_LOCKOUT:
            raise HTTPException(status_code=429, detail="登录尝试过多，请稍后再试")
        attempts = attempts[-(_LOGIN_MAX - 1):]  # 允许再试
    attempts.append(now)
    _login_attempts[ip] = attempts

    user = _auth_manager.verify_passphrase(req.passphrase)
    if not user:
        raise HTTPException(status_code=401, detail="密码短语错误")

    # 18765 端口仅允许管理员访问（第一个注册用户 + 名称匹配 ADMIN_NAME）
    admin_ids = _get_admin_user_ids()
    if admin_ids and user.user_id not in admin_ids:
        raise HTTPException(status_code=403, detail="仅管理员可访问管理页面")

    # 登录成功，清除记录
    _login_attempts.pop(ip, None)
    token = _create_token(user.user_id, user.name)
    response.set_cookie(
        key="agi_token", value=token,
        max_age=TOKEN_EXPIRE_DAYS * 86400,
        httponly=True, samesite="lax"
    )
    return {"ok": True, "name": user.name}

@app.post("/api/logout")
async def logout(response: Response, current: dict = Depends(_get_current_user)):
    response.delete_cookie("agi_token")
    return {"ok": True}

@app.get("/api/me")
async def me(current: dict = Depends(_get_current_user)):
    return {"user_id": current["user_id"], "name": current["name"]}

@app.post("/api/chat")
async def chat(req: ChatRequest, current: dict = Depends(_get_current_user)):
    if not req.message.strip() and not getattr(req, 'image', None) \
            and not (getattr(req, 'file_path', '') or '').strip():
        raise HTTPException(status_code=400, detail="消息不能为空")
    if _agent is None:
        raise HTTPException(status_code=503, detail="AGI引擎未就绪")

    user_id = current["user_id"]
    user    = _auth_manager.get_user(user_id) if _auth_manager else None

    # 临时切换 auth 为该用户，让 agent.process() 读到正确的 user_id
    if _auth_manager and user:
        _auth_manager.login(user)

    # 构造消息（含图片 / 视频 / 文件信息）
    msg = req.message.strip()
    image_url = getattr(req, 'image', None)
    file_path = (getattr(req, 'file_path', '') or '').strip()
    file_kind = (getattr(req, 'file_kind', '') or '').strip().lower()
    if file_path:
        tag = {"image": "图片", "video": "视频"}.get(file_kind, "文件")
        msg = f"[{tag}:{file_path}]\n{msg}" if msg else f"[{tag}:{file_path}]"
    elif image_url:
        # 将 web URL 转为本地路径，让 agent 能访问到文件
        local_path = None
        if image_url.startswith("/images/"):
            from engine.image_gen import get_image_dir
            rel = image_url[len("/images/"):]
            candidate = get_image_dir() / rel
            if candidate.exists():
                local_path = str(candidate)
        if local_path:
            msg = f"[图片:{local_path}]\n{msg}" if msg else f"[图片:{local_path}]"
        else:
            msg = f"[用户发送了一张图片: {image_url}]\n{msg}" if msg else f"[用户发送了一张图片: {image_url}]"

    try:
        import asyncio
        from concurrent.futures import ThreadPoolExecutor
        # 使用专用线程池，避免阻塞默认线程池导致其他 API 无响应
        if not hasattr(chat, '_pool'):
            chat._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='agi-chat')
        loop   = asyncio.get_event_loop()
        print(f"[chat] 开始处理: {msg[:50]}", flush=True)
        # 管理员不受限；普通网页账号按访客处理（独立沙箱 + 工具白名单）
        _chat_role = "owner" if user_id in _get_admin_user_ids() else "guest"
        result = await asyncio.wait_for(
            loop.run_in_executor(chat._pool,
                                 lambda: _agent.process(msg, role=_chat_role)),
            timeout=120
        )
        print(f"[chat] 处理完成", flush=True)
        from engine.agent import strip_internal_markers
        reply  = strip_internal_markers(result.get("response", str(result)))

        # 检查工具调用结果中是否有图片
        for step in result.get("tool_steps", []):
            step_result = step.get("result", {})
            if isinstance(step_result, dict) and step_result.get("image_path"):
                img_path = step_result["image_path"]
                filename = Path(img_path).name
                reply += f"\n[img:/images/{filename}]"
    except Exception as e:
        reply = f"引擎错误：{e}"

    return {"reply": reply, "timestamp": datetime.now().isoformat()}

@app.get("/")
async def index():
    return HTMLResponse(_HTML)

@app.get("/api/simlife")
async def simlife_status(current: dict = Depends(_get_current_user)):
    """获取 SimLife 状态和场景模式"""
    if not _agent or not _agent.simlife:
        return {"available": False}
    mode = getattr(_agent, 'simlife_mode', False)
    summary = None
    try:
        summary = _agent.simlife.get_life_summary()
    except Exception:
        pass
    return {
        "available": True,
        "scene_mode": mode,
        "summary": summary,
    }

@app.post("/api/simlife/mode")
async def simlife_set_mode(req: SimLifeModeRequest, current: dict = Depends(_get_current_user)):
    """切换 SimLife 场景模式（面对面）"""
    if not _agent or not _agent.simlife:
        raise HTTPException(status_code=503, detail="SimLife 未启用")
    _agent.simlife_mode = req.enabled
    # 同步到 user_profile.json（让 SimLife web 面板也能感知）
    try:
        from pathlib import Path
        profile_path = Path(__file__).parent / "simlife" / "data" / "user_profile.json"
        if profile_path.exists():
            import json
            with open(profile_path, "r", encoding="utf-8") as f:
                profile = json.load(f)
            profile["entered"] = req.enabled
            with open(profile_path, "w", encoding="utf-8") as f:
                json.dump(profile, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    return {"ok": True, "scene_mode": req.enabled}

# ── 邀请码（环境变量可覆盖）──────────────────────────────
INVITE_CODE = os.environ.get("AGI_INVITE_CODE", "agi2025202620272028")
ADMIN_NAME  = os.environ.get("AGI_ADMIN_NAME", "YOUNT")

# ── 管理员检查 ──────────────────────────────────────────────
def _get_admin_user_ids() -> list:
    """返回管理员 user_id 列表（第一个注册用户 + 名称匹配的用户）"""
    if not _auth_manager:
        return []
    users = _auth_manager.list_users()
    if not users:
        return []
    ids = [users[0].user_id]  # 第一个注册用户
    for u in users:
        if u.name == ADMIN_NAME and u.user_id not in ids:
            ids.append(u.user_id)
    return ids

def _require_admin(request: Request) -> dict:
    """要求当前登录用户是管理员"""
    user = _get_current_user(request)
    admin_ids = _get_admin_user_ids()
    if admin_ids and user["user_id"] not in admin_ids:
        raise HTTPException(status_code=403, detail="仅管理员可修改此设置")
    return user

# ── 路由：注册 / 配置 / 人格 / 硬件 ─────────────────────────

class RegisterRequest(BaseModel):
    name: str
    passphrase: str
    invite_code: str = ""

@app.post("/api/register")
async def register(req: RegisterRequest, response: Response):
    """注册新用户（需要邀请码）"""
    if not _auth_manager:
        raise HTTPException(status_code=503, detail="认证服务未就绪")
    name = req.name.strip()
    pp   = req.passphrase.strip()
    code = req.invite_code.strip()
    if not name:
        raise HTTPException(status_code=400, detail="请填写用户名")
    if len(pp) < 4:
        raise HTTPException(status_code=400, detail="密码短语至少4个字符")
    if code != INVITE_CODE:
        raise HTTPException(status_code=403, detail="邀请码错误")
    user = _auth_manager.create_user(name, pp)
    # 非管理员注册后不自动登录（18765只允许管理员操作）
    admin_ids = _get_admin_user_ids()
    is_admin_user = user.user_id in admin_ids
    if is_admin_user:
        token = _create_token(user.user_id, user.name)
        response.set_cookie(
            key="agi_token", value=token,
            max_age=TOKEN_EXPIRE_DAYS * 86400,
            httponly=True, samesite="lax"
        )
    return {"ok": True, "name": user.name, "is_admin": is_admin_user}

@app.get("/api/has_user")
async def has_user():
    """检查是否已有注册用户（前端用来决定显示登录还是注册）"""
    if not _auth_manager:
        return {"has_user": False}
    return {"has_user": _auth_manager.has_any_user()}

@app.get("/api/is_admin")
async def is_admin(current: dict = Depends(_get_current_user)):
    """检查当前用户是否是管理员"""
    admin_ids = _get_admin_user_ids()
    return {"is_admin": bool(current["user_id"] in admin_ids)}


@app.get("/api/logs")
async def view_logs(lines: int = 200, keyword: str = "",
                    current: dict = Depends(_require_admin)):
    """管理员查看运行日志：浏览器打开 /api/logs?lines=500 即可"""
    from engine import applog
    return PlainTextResponse(applog.tail(lines, keyword))

# ── 配置文件路径 ─────────────────────────────────────────────
def _get_data_root() -> Path:
    """获取数据目录（与 desktop/config.py 一致）"""
    import sys
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", str(Path.home()))) / "workingAgent"
    return Path.home() / ".workingagent"

def _get_project_root() -> Path:
    return Path(__file__).parent

@app.get("/api/config")
async def get_config(current: dict = Depends(_get_current_user)):
    """读取 config.json"""
    data_root = _get_data_root()
    cfg_path = data_root / "config.json"
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    else:
        cfg = {}
    return cfg

class ConfigUpdate(BaseModel):
    config: dict

@app.post("/api/config")
async def save_config(req: ConfigUpdate, current: dict = Depends(_require_admin)):
    """保存 config.json"""
    data_root = _get_data_root()
    cfg_path = data_root / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        old_cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
    except Exception:
        old_cfg = {}
    cfg_path.write_text(
        json.dumps(req.config, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

    # QQ 连接参数变化时热重启机器人，不必重启整个服务
    _qq_keys = ("qq_enable", "qq_ws_url", "qq_access_token",
                "qq_allowed_uids", "qq_group_whitelist")
    _new = req.config or {}
    if any(old_cfg.get(k) != _new.get(k) for k in _qq_keys):
        try:
            from engine import runtime_hooks
            if runtime_hooks.reload_qq:
                runtime_hooks.reload_qq()
        except Exception as e:
            print(f"[Config] QQ 机器人热重启失败: {e}")

    return {"ok": True}

class RealtimeTestRequest(BaseModel):
    api_key: str = ""
    model: str = ""
    voice: str = ""

@app.post("/api/realtime/test")
async def test_realtime(req: RealtimeTestRequest, current: dict = Depends(_require_admin)):
    """测试实时语音 API Key：建连 + 建会话，不发起通话"""
    import asyncio
    from realtime_voice.client import test_connection
    ok, message = await asyncio.to_thread(
        test_connection, req.api_key.strip(), req.model.strip(), req.voice.strip()
    )
    return {"ok": ok, "message": message}

# ── 主动学习（网页端）──────────────────────────────────────
class LearnRunRequest(BaseModel):
    topics: list[str] = []

_learn_lock  = threading.Lock()
_learn_state = {"running": False, "logs": [], "started_at": None}

@app.post("/api/learn/run")
async def learn_run(req: LearnRunRequest, current: dict = Depends(_require_admin)):
    """手动触发一次主动学习（后台线程执行）"""
    if _agent is None or not getattr(_agent, "growth", None):
        raise HTTPException(status_code=503, detail="AGI 尚未就绪")
    with _learn_lock:
        if _learn_state["running"]:
            raise HTTPException(status_code=409, detail="正在学习中，请稍候")
        _learn_state["running"] = True
        _learn_state["started_at"] = datetime.now().strftime("%H:%M:%S")
        _learn_state["logs"] = [f"[{_learn_state['started_at']}] 🚀 开始学习…"]

    topics = [t.strip() for t in (req.topics or []) if t and t.strip()] or None

    def _log(msg: str):
        with _learn_lock:
            logs = _learn_state["logs"]
            logs.append(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")
            if len(logs) > 300:
                del logs[:100]

    def _run():
        try:
            _agent.growth.learn_from_web(topics=topics, log_callback=_log)
        except Exception as e:
            _log(f"❌ 学习失败：{e}")
        finally:
            _log("✅ 学习结束")
            with _learn_lock:
                _learn_state["running"] = False

    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True}

@app.get("/api/learn/status")
async def learn_status(current: dict = Depends(_require_admin)):
    """学习状态 + 日志 + 经历认知"""
    with _learn_lock:
        running = bool(_learn_state["running"])
        logs = list(_learn_state["logs"])
    cogs = []
    try:
        store = getattr(getattr(_agent, "growth", None), "cognition", None)
        if store is not None:
            for c in (store.get_all() or [])[:100]:
                cogs.append({
                    "content": c.get("content", ""),
                    "source":  c.get("source", ""),
                    "strength": c.get("strength"),
                })
    except Exception:
        pass
    return {"ok": True, "running": running, "logs": logs, "cognitions": cogs}

@app.get("/api/personality")
async def get_personality(current: dict = Depends(_get_current_user)):
    """读取 personality.json"""
    data_root = _get_data_root()
    p_path = data_root / "personality.json"
    if p_path.exists():
        try:
            p = json.loads(p_path.read_text(encoding="utf-8"))
        except Exception:
            p = {}
    else:
        p = {}
    return p

class PersonalityUpdate(BaseModel):
    personality: dict


def _ensure_english_avatar(text: str) -> str:
    """中文提示词对画图不友好：检测到中文就强制翻译成英文"""
    if not text or not any("\u4e00" <= ch <= "\u9fff" for ch in text):
        return text
    try:
        llm = getattr(getattr(_agent, "b", None), "llm", None) if _agent else None
        if llm is None:
            return text
        out = llm.generate(
            prompt=("Rewrite this character appearance description in concise English "
                    "for AI image generation, under 40 words, no explanation:\n" + text),
            temperature=0.3, max_tokens=200,
        )
        out = (out or "").strip().strip('"').strip("'")
        return out or text
    except Exception:
        return text


@app.post("/api/personality")
def save_personality(req: PersonalityUpdate, current: dict = Depends(_require_admin)):
    """保存 personality.json（形象提示词统一存英文）"""
    data_root = _get_data_root()
    p_path = data_root / "personality.json"
    p_path.parent.mkdir(parents=True, exist_ok=True)
    personality = req.personality or {}
    if personality.get("avatar_prompt"):
        personality["avatar_prompt"] = _ensure_english_avatar(personality["avatar_prompt"])
    p_path.write_text(
        json.dumps(personality, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )
    return {"ok": True, "avatar_prompt": personality.get("avatar_prompt", "")}

class AvatarRequest(BaseModel):
    personality: dict

@app.post("/api/personality/avatar")
def generate_avatar(req: AvatarRequest, current: dict = Depends(_require_admin)):
    """根据人格设定，用当前 LLM 生成英文外貌描述（用于图片生成）"""
    llm = getattr(getattr(_agent, "b", None), "llm", None) if _agent else None
    if llm is None:
        raise HTTPException(status_code=503, detail="AI 引擎未就绪")

    p = req.personality or {}
    traits = p.get("traits") or {}
    trait_map = {
        "openness": "开放性", "conscientiousness": "尽责性",
        "extraversion": "外向性", "agreeableness": "亲和性",
        "neuroticism": "情绪稳定性", "rationality": "理性",
        "empathy": "同理心", "curiosity": "好奇心",
    }
    trait_parts = []
    for k, label in trait_map.items():
        try:
            v = int(traits.get(k, 5))
        except (TypeError, ValueError):
            v = 5
        if v >= 7:
            trait_parts.append(f"{label}很强({v})")
        elif v <= 4:
            trait_parts.append(f"{label}偏低({v})")
    traits_desc = ("性格特征: " + ", ".join(trait_parts[:5])) if trait_parts else ""

    interests = "、".join(p.get("interests") or [])
    values = "、".join(p.get("values") or [])
    sys_prompt = (
        "You are a character designer. Based on the character info below, "
        "generate a concise English description of the character's visual appearance "
        "for AI image generation (anime art style). "
        "Focus ONLY on visual appearance: hair, eyes, face, outfit, build, expression, aura. "
        "Keep it under 40 words. No explanations, just the description.\n\n"
        f"Name: {p.get('name', '')}\n"
        f"Age: {p.get('age', '')}\n"
        f"Gender: {p.get('gender', '')}\n"
        f"Speech style: {p.get('speech_style', '')}\n"
        f"Worldview: {p.get('worldview', '')}\n"
        f"Interests: {interests}\n"
        f"Values: {values}\n"
        f"Core belief: {p.get('core_belief', '')}\n"
        f"{traits_desc}"
    )
    try:
        resp = llm.generate(
            prompt="Generate the visual appearance description now.",
            system=sys_prompt, temperature=0.8, max_tokens=200,
        )
        text = (resp or "").strip().strip('"').strip("'")
        if not text:
            raise RuntimeError("模型返回为空")
        # 有些模型会无视“English”指令返回中文，中文提示词对画图不友好，强制转英文
        text = _ensure_english_avatar(text)
        return {"avatar_prompt": text}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"生成失败: {e}")

@app.get("/api/hardware")
async def get_hardware(current: dict = Depends(_get_current_user)):
    """读取 ha_config.json"""
    ha_path = _get_project_root() / "ha_config.json"
    if ha_path.exists():
        try:
            ha = json.loads(ha_path.read_text(encoding="utf-8"))
        except Exception:
            ha = {}
    else:
        ha = {}
    return ha

class HardwareUpdate(BaseModel):
    hardware: dict

@app.post("/api/hardware")
async def save_hardware(req: HardwareUpdate, current: dict = Depends(_require_admin)):
    """保存 ha_config.json"""
    ha_path = _get_project_root() / "ha_config.json"
    try:
        ha_path.parent.mkdir(parents=True, exist_ok=True)
        ha_path.write_text(
            json.dumps(req.hardware, ensure_ascii=False, indent=2),
            encoding="utf-8"
        )
        print(f"[Config] ha_config.json 已保存 ({len(req.hardware)} 个字段)")
        return {"ok": True}
    except PermissionError:
        print(f"[Config] 写入权限不足: {ha_path}")
        raise HTTPException(status_code=500, detail=f"配置文件 {ha_path} 无写入权限")
    except Exception as e:
        print(f"[Config] 保存 ha_config.json 失败: {e}")
        raise HTTPException(status_code=500, detail=f"保存失败: {e}")

@app.get("/api/ha/scan")
async def scan_ha_devices(current: dict = Depends(_require_admin)):
    """扫描 HomeAssistant 已接入的可控实体，供设备映射一键添加（不返回 token）"""
    ha_path = _get_project_root() / "ha_config.json"
    cfg = {}
    if ha_path.exists():
        try:
            cfg = json.loads(ha_path.read_text(encoding="utf-8"))
        except Exception:
            raise HTTPException(status_code=400, detail="ha_config.json 格式错误，请检查")
    base_url = str(cfg.get("base_url") or "").strip()
    token = str(cfg.get("token") or "").strip()
    if not base_url or not token:
        raise HTTPException(status_code=400, detail="请先填写 HA 地址和长期访问令牌")

    try:
        import asyncio
        from engine.device_scanner import scan_homeassistant
        loop = asyncio.get_event_loop()
        # 网络请求放到线程池，避免阻塞事件循环
        devices = await loop.run_in_executor(None, scan_homeassistant)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"扫描失败: {e}")

    # 只返回 HA 工具真正能控制的域，避免把传感器/摄像头塞进设备映射
    controllable = {"light", "switch", "cover", "climate"}
    devices = [d for d in devices if d.get("kind") in controllable]
    devices.sort(key=lambda d: (d.get("kind") or "", d.get("name") or ""))

    known = cfg.get("devices", {}) or {}
    mapped = {str(v) for v in known.values()}
    return {
        "ok": True,
        "count": len(devices),
        "devices": devices,
        "known": known,
        "mapped": sorted(mapped),
    }

@app.get("/api/providers")
async def get_providers():
    """返回所有可选的 LLM / Vision / TTS 提供商信息（无需登录）"""
    result = {"llm": {}, "vision": {}, "tts_voices": []}
    try:
        from engine.llm_client import PROVIDER_INFO
        result["llm"] = PROVIDER_INFO
    except Exception:
        pass
    try:
        from engine.vision_client import VISION_PROVIDER_INFO
        result["vision"] = VISION_PROVIDER_INFO
    except Exception:
        pass
    try:
        from engine.tts_engine import VOICE_OPTIONS, MIMO_VOICES, MIMO_MODELS
        result["tts"] = [{"id": v[0], "name": v[1]} for v in VOICE_OPTIONS]
        result["tts_mimo_voices"] = [{"id": v[0], "name": v[1]} for v in MIMO_VOICES]
        result["tts_mimo_models"] = [{"id": v[0], "name": v[1]} for v in MIMO_MODELS]
    except Exception:
        pass
    return result


# ── 对外启动接口（由 main.py 的 _on_engine_ready 调用）───────
def _port_in_use(host: str, port: int) -> bool:
    """启动前检测端口，避免 uvicorn 在子线程里 sys.exit 打出整段 traceback

    先用 connect 判断是否真有监听者；TIME_WAIT 不会阻止带 SO_REUSEADDR 的绑定，
    所以 bind 复核必须和 uvicorn/werkzeug 一样设置 SO_REUSEADDR。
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


def start_server(agent, auth_manager, host="0.0.0.0", port=18765):
    """在 daemon 线程里启动 uvicorn，不阻塞 Qt 主线程"""
    global _agent, _auth_manager
    _agent        = agent
    _auth_manager = auth_manager

    def _run():
        if _port_in_use(host, port):
            print(f"⚠️ 管理后台未启动：端口 {port} 已被占用")
            print("   通常是有另一个 workingAgent 实例还在运行，关闭旧实例后再重启即可。\n")
            return
        try:
            import socket
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = "本机IP"
        print(f"\n📱 手机访问 → http://{ip}:{port}")
        print(f"💻 本机访问 → http://localhost:{port}")
        print(f"🔑 登录方式：桌面端密码短语\n")
        try:
            uvicorn.run(app, host=host, port=port, log_level="warning")
        except SystemExit:
            print(f"⚠️ 管理后台启动失败：端口 {port} 不可用\n")
        except OSError as e:
            print(f"⚠️ 管理后台启动失败：{e}\n")

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t


# ── FastAPI startup：启动 PhoneWS 服务 ─────────────────────
_phone_ws_task = None  # 保持强引用，防止 task 被 GC 回收

@app.on_event("startup")
async def _on_startup():
    """uvicorn 事件循环启动后，启动 PhoneWS WebSocket 服务"""
    global _phone_ws_task
    try:
        from hardware.phone_ws_server import get_phone_server
        ws = get_phone_server()
        if ws:
            import asyncio
            _phone_ws_task = asyncio.create_task(ws.start())
            print("[PhoneWS] WebSocket 服务已在后台启动")
    except Exception as e:
        print(f"[PhoneWS] 启动失败: {e}")


class ClearMemoryRequest(BaseModel):
    scope: str = "all"


@app.post("/api/clear_memory")
async def clear_memory(req: ClearMemoryRequest, current: dict = Depends(_require_admin)):
    """清除记忆（多步确认后调用）"""
    from engine.db_guard import guarded_connect
    db_path = _get_data_root() / "memory.db"
    scope = req.scope

    try:
        with guarded_connect(str(db_path)) as conn:
            deleted_msg = ""
            if scope == "all":
                conn.execute("DELETE FROM memories")
                for tbl in ("memory_edges", "memory_entities", "formed_cognition"):
                    try:
                        conn.execute(f"DELETE FROM {tbl}")
                    except Exception:
                        pass
                try:
                    conn.execute("DELETE FROM sqlite_sequence WHERE name='memories'")
                except Exception:
                    pass
                deleted_msg = "全部记忆及关联网络"
            elif scope in ("detail", "outline", "summary"):
                count = conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE level=?", (scope,)
                ).fetchone()[0]
                conn.execute("DELETE FROM memories WHERE level=?", (scope,))
                deleted_msg = f"{count} 条 {scope} 层记忆"
            elif scope in ("emotional", "semantic", "visual",
                           "auditory", "procedural", "autobio"):
                count = conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE modality=?", (scope,)
                ).fetchone()[0]
                conn.execute("DELETE FROM memories WHERE modality=?", (scope,))
                deleted_msg = f"{count} 条 {scope} 模态记忆"
            else:
                return {"ok": False, "error": f"未知范围: {scope}"}

            conn.commit()
        print(f"[Config] 记忆已清除: {deleted_msg}")
        return {"ok": True, "message": f"✅ 已清除：{deleted_msg}"}
    except Exception as e:
        print(f"[Config] 清除记忆失败: {e}")
        return {"ok": False, "error": str(e)}


# ── 记忆库查看（仅管理员）─────────────────────────────────
@app.get("/api/memories")
async def list_memories(
    current: dict = Depends(_require_admin),
    q: str = "",
    user_id: str = "",
    level: str = "",
    modality: str = "",
    limit: int = 200,
    offset: int = 0,
):
    """查询所有用户的记忆库（管理员权限）

    支持关键词搜索、按用户/层级/模态筛选、分页。
    返回记忆列表 + 统计信息（按用户/层级/模态分组计数）。
    """
    from engine.db_guard import guarded_connect
    db_path = _get_data_root() / "memory.db"
    if limit > 1000:
        limit = 1000
    if limit < 1:
        limit = 200

    where_parts = []
    params = []
    if q.strip():
        where_parts.append("content LIKE ?")
        params.append(f"%{q.strip()}%")
    if user_id:
        where_parts.append("user_id = ?")
        params.append(user_id)
    if level:
        where_parts.append("level = ?")
        params.append(level)
    if modality:
        where_parts.append("modality = ?")
        params.append(modality)
    where_clause = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""

    try:
        with guarded_connect(str(db_path)) as conn:
            # 检查 user_name 列是否存在（旧库迁移兼容）
            cols = [r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()]
            has_user_name = "user_name" in cols

            select_cols = (
                "id, content, modality, level, emotion_json, importance, "
                "tags_json, created_at, access_count, user_id"
            )
            if has_user_name:
                select_cols += ", user_name"

            rows = conn.execute(
                f"SELECT {select_cols} FROM memories{where_clause} "
                f"ORDER BY created_at DESC, importance DESC LIMIT ? OFFSET ?",
                (*params, limit, offset)
            ).fetchall()

            total = conn.execute(
                f"SELECT COUNT(*) FROM memories{where_clause}", params
            ).fetchone()[0]

            # 分组统计（始终基于全量，不受筛选影响，用于侧边筛选器）
            user_stats = conn.execute(
                "SELECT user_id, COUNT(*) FROM memories GROUP BY user_id ORDER BY COUNT(*) DESC"
            ).fetchall()
            level_stats = conn.execute(
                "SELECT level, COUNT(*) FROM memories GROUP BY level"
            ).fetchall()
            modality_stats = conn.execute(
                "SELECT modality, COUNT(*) FROM memories GROUP BY modality"
            ).fetchall()

            # 尝试合并 user_name 到用户统计
            user_name_map = {}
            if has_user_name:
                for r in conn.execute(
                    "SELECT DISTINCT user_id, user_name FROM memories WHERE user_name != ''"
                ).fetchall():
                    user_name_map[r[0]] = r[1]

            items = []
            for r in rows:
                # 补齐 user_name
                uid = r[9]
                uname = r[10] if has_user_name else ""
                if not uname and uid in user_name_map:
                    uname = user_name_map[uid]
                # 解析 emotion
                try:
                    emo = json.loads(r[4]) if r[4] else {}
                except Exception:
                    emo = {}
                # 解析 tags
                try:
                    tags = json.loads(r[6]) if r[6] else []
                except Exception:
                    tags = []
                items.append({
                    "id": r[0],
                    "content": r[1],
                    "modality": r[2],
                    "level": r[3],
                    "emotion": emo,
                    "importance": round(r[5], 2) if r[5] is not None else 0,
                    "tags": tags,
                    "created_at": r[7],
                    "access_count": r[8],
                    "user_id": uid,
                    "user_name": uname,
                })

            return {
                "ok": True,
                "items": items,
                "total": total,
                "limit": limit,
                "offset": offset,
                "stats": {
                    "total": conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0],
                    "by_user": [
                        {
                            "user_id": u[0],
                            "user_name": user_name_map.get(u[0], ""),
                            "count": u[1],
                        }
                        for u in user_stats
                    ],
                    "by_level": [{"level": l[0], "count": l[1]} for l in level_stats],
                    "by_modality": [{"modality": m[0], "count": m[1]} for m in modality_stats],
                },
            }
    except Exception as e:
        return {"ok": False, "error": str(e), "items": [], "total": 0, "stats": {}}


@app.get("/api/skills")
async def list_skills(
    current: dict = Depends(_require_admin),
    q: str = "",
):
    """查询技能库（workingAgent 阶段3 · 可复用技能沉淀，管理员权限）

    返回 skills 表全量：任务标题、工具序列、步骤摘要、使用次数、时间。
    支持关键词搜索（标题/工具/步骤）。
    """
    from engine.db_guard import guarded_connect
    db_path = _get_data_root() / "memory.db"
    try:
        where_sql = ""
        params = ()
        if q.strip():
            where_sql = (" WHERE title LIKE ? OR tool_sequence LIKE ? "
                         "OR step_titles LIKE ?")
            kw = f"%{q.strip()}%"
            params = (kw, kw, kw)
        with guarded_connect(str(db_path)) as conn:
            rows = conn.execute(
                "SELECT id, title, tool_sequence, step_titles, "
                "usage_count, created_at, last_used_at "
                f"FROM skills{where_sql} "
                "ORDER BY usage_count DESC, last_used_at DESC",
                params
            ).fetchall()
            items = []
            for r in rows:
                def _json(v, default):
                    try:
                        return json.loads(v) if v else default
                    except Exception:
                        return default
                items.append({
                    "id": r[0],
                    "title": r[1],
                    "tool_sequence": _json(r[2], []),
                    "step_titles": _json(r[3], []),
                    "usage_count": r[4],
                    "created_at": r[5],
                    "last_used_at": r[6],
                })
            total = conn.execute(
                f"SELECT COUNT(*) FROM skills{where_sql}", params
            ).fetchone()[0]
        return {"ok": True, "items": items, "total": total}
    except Exception as e:
        return {"ok": False, "error": str(e), "items": [], "total": 0}


@app.delete("/api/skills/{skill_id}")
async def delete_skill(skill_id: str, current: dict = Depends(_require_admin)):
    """手动删除技能库中的一条技能（管理员权限）"""
    from engine.db_guard import guarded_connect
    db_path = _get_data_root() / "memory.db"
    sid = (skill_id or "").strip()
    if not sid:
        return {"ok": False, "error": "缺少技能 id"}
    try:
        with guarded_connect(str(db_path)) as conn:
            cur = conn.execute("DELETE FROM skills WHERE id=?", (sid,))
            conn.commit()
            deleted = cur.rowcount
        if not deleted:
            return {"ok": False, "error": "技能不存在或已删除"}
        return {"ok": True, "deleted": deleted, "id": sid}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/phone_status")
async def phone_status(current: dict = Depends(_get_current_user)):
    """查询手机 WebSocket 连接状态"""
    try:
        from hardware.phone_ws_server import get_phone_server
        ws = get_phone_server()
        if ws:
            return ws.get_status()
    except Exception:
        pass
    return {"connected": False, "error": "PhoneWS 未启动"}


class LocationUpdate(BaseModel):
    lat: float
    lng: float
    accuracy: float = 0


@app.post("/api/update_location")
async def update_location(req: LocationUpdate):
    """接收网页浏览器上报的 GPS 坐标"""
    from hardware.location_resolver import update_browser_gps
    update_browser_gps(req.lat, req.lng, req.accuracy)
    return {"ok": True}


@app.get("/api/test_sensor")
async def test_sensor():
    """测试：手动获取手机传感器数据（无需登录，用于调试）"""
    try:
        from hardware.phone_ws_server import get_phone_server
        ws = get_phone_server()
        if not ws or not ws.is_connected():
            return {"ok": False, "error": "手机未连接"}

        data = await ws.get_sensor_data()
        if not data:
            return {"ok": False, "error": "传感器数据为空"}

        gps = data.get("gps", {})
        # 打印到服务端日志，方便排查
        print(f"[DebugSensor] 原始返回键: {list(data.keys())}")
        print(f"[DebugSensor] GPS: {gps}")

        return {
            "ok": True,
            "gps": gps,
            "battery": data.get("battery"),
            "light": data.get("light"),
            "has_location": bool(gps.get("lat")),
            "raw_keys": list(data.keys()),
        }
    except Exception as e:
        print(f"[DebugSensor] 异常: {e}")
        return {"ok": False, "error": str(e)}


@app.get("/static/phone_client.py")
async def download_phone_client():
    """下载手机客户端脚本（Termux 用，无需登录）"""
    p = _get_project_root() / "phone_client.py"
    if p.exists():
        content = p.read_text(encoding="utf-8")
        from fastapi.responses import Response
        return Response(content=content, media_type="text/x-python",
                        headers={"Content-Disposition": 'attachment; filename="phone_client.py"'})
    raise HTTPException(status_code=404, detail="phone_client.py 不存在")


# ── 图片 API ────────────────────────────────────────────────

@app.post("/api/generate_image")
async def api_generate_image(req: dict, current: dict = Depends(_get_current_user)):
    """生成图片（Cogview-3-Flash / pollinations.ai）"""
    prompt = req.get("prompt", "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt 不能为空")
    size = req.get("size", "1024x1024")
    try:
        from engine.image_gen import generate_image_with_prompt
        import asyncio
        loop = asyncio.get_event_loop()
        image_path = await loop.run_in_executor(None, generate_image_with_prompt, prompt, size)
        if image_path:
            # 返回相对 URL
            filename = Path(image_path).name
            return {"ok": True, "image_url": f"/images/{filename}", "image_path": image_path}
        return {"ok": False, "error": "图片生成失败"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/upload_image")
async def api_upload_image(req: dict, current: dict = Depends(_get_current_user)):
    """上传图片（聊天中发送图片，base64 格式）"""
    import base64
    b64_data = req.get("data", "")
    filename = req.get("filename", "image.jpg")
    if not b64_data:
        raise HTTPException(status_code=400, detail="未选择文件")
    try:
        from engine.image_gen import get_image_dir
        img_dir = get_image_dir() / "uploads"
        img_dir.mkdir(parents=True, exist_ok=True)
        safe_name = f"upload_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{filename}"
        save_path = img_dir / safe_name

        # 去掉 data:image/xxx;base64, 前缀
        if "," in b64_data:
            b64_data = b64_data.split(",", 1)[1]
        content = base64.b64decode(b64_data)

        _ext = Path(filename).suffix.lower()
        _video_ext = {".mp4", ".mov", ".webm", ".avi", ".mkv"}
        if _ext in _video_ext:
            # 视频放到 inbox/web，agent 收到 [视频:路径] 后会走多模态理解
            inbox = Path(__file__).parent / "inbox" / "web"
            inbox.mkdir(parents=True, exist_ok=True)
            save_path = inbox / safe_name
            save_path.write_bytes(content)
            return {"ok": True, "file_path": str(save_path),
                    "file_kind": "video", "file_url": "",
                    "filename": filename}

        with open(save_path, "wb") as f:
            f.write(content)
        return {"ok": True, "image_url": f"/images/uploads/{safe_name}",
                "image_path": str(save_path),
                "file_path": str(save_path), "file_kind": "image",
                "filename": filename}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/images/{path:path}")
async def serve_image(path: str):
    """静态图片文件服务"""
    from engine.image_gen import get_image_dir
    img_path = get_image_dir() / path
    if img_path.exists() and img_path.is_file():
        return FileResponse(str(img_path))
    raise HTTPException(status_code=404, detail="图片不存在")


# ── 文件下载 ────────────────────────────────────────────────
_DOWNLOAD_DIR: Optional[Path] = None


def _get_download_dir() -> Path:
    """获取文件下载目录（用于 Office 文件等生成物的 Web 交付）"""
    global _DOWNLOAD_DIR
    if _DOWNLOAD_DIR is None:
        _DOWNLOAD_DIR = _get_project_root() / "downloads"
        _DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    return _DOWNLOAD_DIR


@app.get("/api/download/{filename:path}")
async def download_file(filename: str, current: dict = Depends(_get_current_user)):
    """下载生成的文件（Word/PPT/Excel/PDF 等）"""
    from fastapi.responses import FileResponse as FR
    from engine import tool_scope
    # 访客文件放在 downloads/users/<hash>/ 下，只允许本人（或管理员）下载
    if filename.replace("\\", "/").startswith("users/"):
        uid = current.get("user_id", "")
        if uid not in _get_admin_user_ids():
            expected = f"users/{tool_scope.person_hash(uid)}/"
            if not filename.replace("\\", "/").startswith(expected):
                raise HTTPException(status_code=403, detail="禁止访问")
    safe_path = _get_download_dir() / filename
    # 安全校验：防止路径穿越
    try:
        safe_path = safe_path.resolve()
        if not str(safe_path).startswith(str(_get_download_dir().resolve())):
            raise HTTPException(status_code=403, detail="禁止访问")
    except Exception:
        raise HTTPException(status_code=403, detail="禁止访问")
    if safe_path.exists() and safe_path.is_file():
        return FR(str(safe_path), filename=safe_path.name)
    raise HTTPException(status_code=404, detail="文件不存在")


# ── 高危工具确认 API ────────────────────────────────────────

@app.get("/api/confirm_stream")
async def confirm_stream(current: dict = Depends(_get_current_user)):
    """SSE 流：推送确认请求到前端"""
    from hardware.web_confirm import create_sse_queue, remove_sse_queue
    import json
    import asyncio

    q = create_sse_queue()

    async def event_generator():
        try:
            while True:
                try:
                    data = q.get_nowait()
                    yield f"data: {data}\n\n"
                except Exception:
                    # 无数据时不阻塞事件循环，每 2 秒发一次 keepalive
                    yield f": keepalive\n\n"
                    await asyncio.sleep(2)
        finally:
            remove_sse_queue(q)

    from starlette.responses import StreamingResponse
    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.post("/api/confirm")
async def api_confirm(req: dict, current: dict = Depends(_get_current_user)):
    """前端回复确认结果"""
    from hardware.web_confirm import resolve_confirm
    confirm_id = req.get("id", "")
    approved = req.get("approved", False)
    ok = resolve_confirm(confirm_id, approved)
    return {"ok": ok}


@app.post("/api/user_input")
async def api_user_input(req: dict, current: dict = Depends(_get_current_user)):
    """前端提交用户输入的文本（ask_user_input 采集）"""
    from hardware.web_confirm import resolve_user_input
    confirm_id = req.get("id", "")
    text = req.get("text", "")
    ok = resolve_user_input(confirm_id, text)
    return {"ok": ok}


@app.get("/api/pending_confirms")
async def pending_confirms(current: dict = Depends(_get_current_user)):
    """查询待确认请求"""
    from hardware.web_confirm import get_pending_confirms
    return {"pending": get_pending_confirms()}


# ── 内嵌前端 HTML ────────────────────────────────────────────
_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>workingAgent · 控制台</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=Sora:wght@300;400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap');

:root{
  --ink:#0a0c12;--paper:#111520;--layer:#181d2a;--rim:#252d42;
  --muted:#3d4a63;--dim:#5a6a85;--soft:#8899b8;--text:#dde4f0;
  --bright:#f0f4ff;--blue:#4a8fff;--indigo:#6c63f7;--teal:#2dd4bf;
  --danger:#f04f5a;--ok:#34d78a;--warn:#f5a623;
}
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%;background:var(--ink);color:var(--text);
  font-family:'Sora',sans-serif;overflow:hidden;-webkit-tap-highlight-color:transparent}

/* ── 通用 ── */
.btn{padding:.8rem 1.2rem;border:none;border-radius:10px;color:#fff;
  font-family:'Sora',sans-serif;font-size:.9rem;font-weight:600;cursor:pointer;
  background:linear-gradient(135deg,var(--blue),var(--indigo));transition:opacity .2s,transform .1s}
.btn:active{transform:scale(.98);opacity:.9}
.btn:disabled{opacity:.45;cursor:not-allowed}
.btn-sm{padding:.5rem .9rem;font-size:.8rem}
.btn-outline{background:none;border:1px solid var(--rim);color:var(--dim)}
.btn-outline:hover{color:var(--text);border-color:var(--muted)}
.btn-danger{background:var(--danger)}
.input{width:100%;background:var(--layer);border:1px solid var(--rim);
  border-radius:8px;padding:.65rem .9rem;color:var(--text);font-family:'Sora',sans-serif;
  font-size:.9rem;outline:none;transition:border-color .2s}
.input:focus{border-color:var(--blue)}
.field{margin-bottom:1rem}
.field label{display:block;font-size:.72rem;font-weight:500;letter-spacing:.08em;
  text-transform:uppercase;color:var(--muted);margin-bottom:.4rem}
.field .hint{font-size:.72rem;color:var(--dim);margin-top:.3rem;line-height:1.5}
select.input{appearance:none;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8' viewBox='0 0 12 8'%3E%3Cpath fill='%235a6a85' d='M6 8L0 0h12z'/%3E%3C/svg%3E");
  background-repeat:no-repeat;background-position:right .8rem center;padding-right:2rem}
textarea.input{resize:vertical;min-height:60px;font-family:'Sora',sans-serif}
.section-title{font-size:.8rem;font-weight:700;color:var(--bright);
  border-bottom:1px solid var(--rim);padding-bottom:.5rem;margin:1.5rem 0 1rem}
.card{background:var(--paper);border:1px solid var(--rim);border-radius:14px;padding:1.5rem}
.err-msg{font-size:.8rem;color:var(--danger);min-height:1.2em;margin-top:.5rem}
.ok-msg{font-size:.8rem;color:var(--ok);min-height:1.2em;margin-top:.5rem}

/* ── 登录/注册页 ── */
#auth-page{height:100dvh;display:flex;flex-direction:column;align-items:center;
  justify-content:center;padding:2rem;
  background:radial-gradient(ellipse 60% 40% at 50% 0%,rgba(74,143,255,.12) 0%,transparent 70%),
             radial-gradient(ellipse 40% 30% at 80% 80%,rgba(108,99,247,.08) 0%,transparent 60%)}
.brand{display:flex;align-items:center;gap:.6rem;margin-bottom:2.5rem}
.brand-mark{width:36px;height:36px;border-radius:10px;
  background:linear-gradient(135deg,var(--blue),var(--indigo));
  display:flex;align-items:center;justify-content:center;
  box-shadow:0 0 24px rgba(74,143,255,.25)}
.brand-mark svg{width:18px;height:18px;fill:#fff}
.brand-name{font-family:'JetBrains Mono',monospace;font-size:1.1rem;font-weight:500;
  letter-spacing:.15em;color:var(--bright)}
.brand-name span{color:var(--blue)}
.auth-card{width:100%;max-width:380px}
.auth-card-title{font-size:1.25rem;font-weight:600;color:var(--bright);margin-bottom:.3rem}
.auth-card-sub{font-size:.8rem;color:var(--dim);margin-bottom:1.5rem;line-height:1.5}
.auth-switch{text-align:center;margin-top:1.2rem;font-size:.8rem;color:var(--dim)}
.auth-switch a{color:var(--blue);cursor:pointer;text-decoration:none}

/* ── 主布局 ── */
#app{display:none;flex-direction:column;height:100dvh}
.navbar{display:flex;align-items:center;gap:.3rem;padding:.6rem .8rem;
  background:var(--paper);border-bottom:1px solid var(--rim);flex-shrink:0;overflow-x:auto}
.nav-tab{padding:.5rem .9rem;border:none;border-radius:8px;
  background:none;color:var(--dim);font-family:'Sora',sans-serif;font-size:.82rem;
  font-weight:500;cursor:pointer;white-space:nowrap;transition:all .2s}
.nav-tab:hover{color:var(--text);background:var(--layer)}
.nav-tab.active{background:var(--layer);color:var(--blue)}
.nav-spacer{flex:1}
.nav-user{font-size:.75rem;color:var(--dim);margin-right:.5rem;
  font-family:'JetBrains Mono',monospace}

.page{display:none;flex:1;overflow-y:auto;padding:1.2rem}
.page.active{display:block}

/* ── 聊天页 ── */
#page-chat{display:none;flex-direction:column;padding:0}
#page-chat.active{display:flex}
.chat-msgs{flex:1;overflow-y:auto;padding:1.2rem 1rem;display:flex;flex-direction:column;
  gap:1rem;scroll-behavior:smooth}
.chat-msgs::-webkit-scrollbar{width:3px}
.chat-msgs::-webkit-scrollbar-thumb{background:var(--rim);border-radius:2px}
.chat-empty{margin:auto;text-align:center;padding:2rem}
.chat-empty-icon{width:52px;height:52px;margin:0 auto 1rem;border-radius:16px;
  background:linear-gradient(135deg,var(--blue),var(--indigo));
  display:flex;align-items:center;justify-content:center;box-shadow:0 0 30px rgba(74,143,255,.2)}
.chat-empty-icon svg{width:24px;height:24px;fill:#fff}
.chat-row{display:flex;flex-direction:column;max-width:80%;animation:rise .22s ease}
@keyframes rise{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:translateY(0)}}
.chat-row.me{align-self:flex-end;align-items:flex-end}
.chat-row.agi{align-self:flex-start;align-items:flex-start}
.chat-label{font-size:.62rem;color:var(--muted);margin-bottom:.28rem;
  font-family:'JetBrains Mono',monospace}
.chat-bubble{padding:.72rem 1rem;border-radius:16px;font-size:.92rem;line-height:1.65;
  word-break:break-word;white-space:pre-wrap}
.chat-row.me .chat-bubble{background:linear-gradient(135deg,#1a3a6e,#1e2f5a);
  border:1px solid #2a4a8a;border-bottom-right-radius:4px;color:#d4e4ff}
.chat-row.agi .chat-bubble{background:var(--layer);border:1px solid var(--rim);
  border-bottom-left-radius:4px;color:var(--text)}
.typing{display:flex;gap:5px;align-items:center;padding:.72rem 1rem}
.typing span{width:7px;height:7px;border-radius:50%;background:var(--muted);
  animation:hop 1.3s ease-in-out infinite}
.typing span:nth-child(2){animation-delay:.18s}
.typing span:nth-child(3){animation-delay:.36s}
@keyframes hop{0%,60%,100%{transform:translateY(0);opacity:.6}30%{transform:translateY(-7px);opacity:1}}
.chat-inputbar{display:flex;align-items:flex-end;gap:.6rem;padding:.8rem 1rem;
  background:var(--paper);border-top:1px solid var(--rim);flex-shrink:0}
.chat-inputbar textarea{flex:1;background:var(--layer);border:1px solid var(--rim);
  border-radius:12px;padding:.65rem .9rem;color:var(--text);
  font-family:'Sora',sans-serif;font-size:.9rem;line-height:1.5;resize:none;outline:none;
  min-height:42px;max-height:130px;transition:border-color .2s}
.chat-inputbar textarea:focus{border-color:var(--blue)}
.imgbtn{background:var(--layer);border:1px solid var(--rim);border-radius:10px;
  width:36px;height:36px;display:flex;align-items:center;justify-content:center;
  color:var(--dim);cursor:pointer;flex-shrink:0;transition:all .15s}
.imgbtn:hover{border-color:var(--blue);color:var(--blue)}
.chat-bubble img.chat-img{max-width:100%;max-height:280px;border-radius:8px;margin-top:6px;cursor:pointer;display:block}
.chat-bubble a.chat-img-link{color:var(--blue);text-decoration:underline;font-size:.85rem}
.sendbtn{width:42px;height:42px;flex-shrink:0;border-radius:12px;
  background:linear-gradient(135deg,var(--blue),var(--indigo));border:none;cursor:pointer;
  display:flex;align-items:center;justify-content:center;
  box-shadow:0 4px 14px rgba(74,143,255,.35);transition:opacity .2s,transform .1s}
.sendbtn:active{transform:scale(.9)}
.sendbtn:disabled{opacity:.35;cursor:not-allowed}
.sendbtn svg{width:17px;height:17px;fill:#fff}

/* ── 设置页 ── */
.settings-grid{display:grid;grid-template-columns:1fr;gap:1.2rem;max-width:680px;margin:0 auto}
.toggle{display:flex;align-items:center;justify-content:space-between;padding:.5rem 0}
.toggle-label{font-size:.85rem;color:var(--text)}
.switch{position:relative;width:44px;height:24px;flex-shrink:0}
.switch input{opacity:0;width:0;height:0}
.slider{position:absolute;inset:0;background:var(--rim);border-radius:12px;transition:.3s;cursor:pointer}
.slider:before{content:'';position:absolute;width:18px;height:18px;left:3px;top:3px;
  background:var(--soft);border-radius:50%;transition:.3s}
.switch input:checked+.slider{background:var(--blue)}
.switch input:checked+.slider:before{transform:translateX(20px);background:#fff}
.range-row{display:flex;align-items:center;gap:.8rem}
.range-row input[type=range]{flex:1;accent-color:var(--blue)}
.range-val{font-family:'JetBrains Mono',monospace;font-size:.8rem;color:var(--blue);
  min-width:40px;text-align:right}

/* ── 人格滑块 ── */
.trait-row{margin-bottom:.8rem}
.trait-header{display:flex;align-items:center;justify-content:space-between;margin-bottom:.3rem}
.trait-name{font-size:.82rem;color:var(--text);font-weight:500}
.trait-val{font-family:'JetBrains Mono',monospace;font-size:.82rem;color:var(--blue);font-weight:700}
.trait-slider{width:100%;accent-color:var(--blue)}
.trait-labels{display:flex;justify-content:space-between;font-size:.68rem;color:var(--dim)}
.trait-desc{font-size:.68rem;color:var(--dim);margin-top:.2rem}

/* ── 硬件页 ── */
.hw-device-row{display:flex;align-items:center;gap:.5rem;margin-bottom:.5rem}
.hw-device-row .input{flex:1}

/* ── 记忆库页 ── */
.mem-toolbar{display:flex;align-items:center;gap:.6rem;max-width:900px;margin:0 auto 1rem;flex-wrap:wrap}
.mem-count{font-size:.75rem;color:var(--dim);font-family:'JetBrains Mono',monospace}
.mem-filters{display:flex;align-items:center;gap:.6rem;max-width:900px;margin:0 auto 1rem;flex-wrap:wrap}
.mem-stat-chips{display:flex;gap:.4rem;flex-wrap:wrap}
.mem-chip{font-size:.68rem;padding:.2rem .55rem;border-radius:10px;background:var(--layer);
  border:1px solid var(--rim);color:var(--soft);font-family:'JetBrains Mono',monospace;white-space:nowrap}
.mem-chip b{color:var(--bright);font-weight:600}
.mem-list{max-width:900px;margin:0 auto;display:flex;flex-direction:column;gap:.6rem;padding-bottom:2rem}
.mem-empty{text-align:center;color:var(--muted);font-size:.85rem;padding:3rem 1rem}
.mem-card{background:var(--paper);border:1px solid var(--rim);border-radius:12px;padding:.9rem 1rem;
  transition:border-color .15s;cursor:pointer}
.mem-card:hover{border-color:var(--muted)}
.mem-card-head{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap;margin-bottom:.5rem}
.mem-user-tag{font-size:.68rem;font-weight:600;padding:.15rem .5rem;border-radius:8px;
  font-family:'JetBrains Mono',monospace;white-space:nowrap}
.mem-badge{font-size:.65rem;padding:.12rem .45rem;border-radius:6px;font-weight:600;letter-spacing:.03em}
.mem-badge.detail{background:rgba(74,143,255,.12);color:var(--blue)}
.mem-badge.outline{background:rgba(108,99,247,.12);color:var(--indigo)}
.mem-badge.summary{background:rgba(45,212,191,.12);color:var(--teal)}
.mem-badge.semantic{background:rgba(74,143,255,.1);color:var(--blue)}
.mem-badge.emotional{background:rgba(245,166,35,.12);color:var(--warn)}
.mem-badge.visual{background:rgba(52,215,138,.12);color:var(--ok)}
.mem-badge.auditory{background:rgba(240,79,90,.12);color:var(--danger)}
.mem-badge.procedural{background:rgba(108,99,247,.12);color:var(--indigo)}
.mem-badge.autobio{background:rgba(136,153,184,.12);color:var(--soft)}
.mem-imp{font-size:.68rem;color:var(--dim);font-family:'JetBrains Mono',monospace}
.mem-content{font-size:.86rem;line-height:1.6;color:var(--text);white-space:pre-wrap;word-break:break-word}
.mem-content.collapsed{display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.mem-meta{display:flex;gap:.8rem;margin-top:.5rem;font-size:.68rem;color:var(--muted);
  font-family:'JetBrains Mono',monospace;flex-wrap:wrap}
.mem-tags{display:flex;gap:.3rem;flex-wrap:wrap;margin-top:.4rem}
.mem-tag{font-size:.62rem;padding:.1rem .4rem;border-radius:5px;background:var(--layer);
  color:var(--soft);border:1px solid var(--rim)}
.mem-pager{display:flex;align-items:center;justify-content:center;gap:1rem;max-width:900px;
  margin:0 auto;padding:1rem}
.mem-page-info{font-size:.78rem;color:var(--dim);font-family:'JetBrains Mono',monospace}
.hw-device-row .btn-sm{flex-shrink:0}
</style>
</head>
<body>

<!-- ════════ 登录/注册页 ════════ -->
<div id="auth-page">
  <div class="brand">
    <div class="brand-mark">
      <svg viewBox="0 0 24 24"><path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-1 14H9V8h2v8zm4 0h-2V8h2v8z"/></svg>
    </div>
    <div class="brand-name">workingAgent</div>
  </div>
  <div class="card auth-card">
    <!-- 登录 -->
    <div id="login-view">
      <div class="auth-card-title">欢迎回来</div>
      <div class="auth-card-sub">使用密码短语登录，记忆与人格完全互通。</div>
      <div class="field">
        <label>密码短语</label>
        <input id="pp" class="input" type="password" placeholder="输入密码短语…" autocomplete="current-password">
      </div>
      <button class="btn" id="loginBtn" onclick="doLogin()">登录</button>
      <div class="err-msg" id="loginErr"></div>
      <div class="auth-switch">还没有账户？<a onclick="showRegister()">注册新账户</a></div>
    </div>
    <!-- 注册 -->
    <div id="register-view" style="display:none">
      <div class="auth-card-title">创建账户</div>
      <div class="auth-card-sub">需要邀请码才能注册。第一个注册的账户为管理员，其他账户仅限聊天（18767端口）。</div>
      <div class="field">
        <label>邀请码</label>
        <input id="regInvite" class="input" type="password" placeholder="输入邀请码" autocomplete="off">
      </div>
      <div class="field">
        <label>用户名</label>
        <input id="regName" class="input" type="text" placeholder="你的名字" autocomplete="name">
      </div>
      <div class="field">
        <label>密码短语</label>
        <input id="regPp" class="input" type="password" placeholder="至少4个字符" autocomplete="new-password">
      </div>
      <button class="btn" id="regBtn" onclick="doRegister()">注册并登录</button>
      <div class="err-msg" id="regErr"></div>
      <div class="auth-switch">已有账户？<a onclick="showLogin()">返回登录</a></div>
    </div>
  </div>
</div>

<!-- ════════ 主应用 ════════ -->
<div id="app">
  <div class="navbar">
    <button class="nav-tab active" data-page="chat" onclick="navTo('chat')">💬 对话</button>
    <button class="nav-tab" data-page="settings" onclick="navTo('settings')">⚙️ 设置</button>
    <button class="nav-tab" data-page="personality" onclick="navTo('personality')">🎭 人格</button>
    <button class="nav-tab" data-page="hardware" onclick="navTo('hardware')">📱 硬件</button>
    <button class="nav-tab" id="nav-logs" style="display:none" onclick="window.open('/api/logs?lines=500','_blank')">📜 日志</button>
    <button class="nav-tab" data-page="memory" onclick="navTo('memory')" id="nav-memory" style="display:none">🧠 记忆库</button>
    <button class="nav-tab" data-page="skills" onclick="navTo('skills')" id="nav-skills" style="display:none">💼 技能库</button>
    <button class="nav-tab" data-page="learning" onclick="navTo('learning')" id="nav-learning" style="display:none">🎓 学习</button>
    <div class="nav-spacer"></div>
    <span class="nav-user" id="navUser"></span>
    <button class="btn btn-outline btn-sm" onclick="doLogout()">退出</button>
  </div>

  <!-- 聊天页 -->
  <div id="page-chat" class="page active">
    <div class="chat-msgs" id="msgs">
      <div class="chat-empty">
        <div class="chat-empty-icon"><svg viewBox="0 0 24 24"><path d="M20 2H4c-1.1 0-2 .9-2 2v18l4-4h14c1.1 0 2-.9 2-2V4c0-1.1-.9-2-2-2z"/></svg></div>
        <div style="font-size:1rem;font-weight:600;color:var(--soft)">你好</div>
        <div style="font-size:.8rem;color:var(--muted)">有什么我可以帮你的？</div>
      </div>
    </div>
    <div class="chat-inputbar">
      <input type="file" id="imgInput" accept="image/*,video/*" style="display:none" onchange="onImgSelect(this)">
      <button class="imgbtn" onclick="document.getElementById('imgInput').click()" title="发送图片">
        <svg viewBox="0 0 24 24" width="20" height="20"><path fill="currentColor" d="M21 19V5c0-1.1-.9-2-2-2H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2zM8.5 13.5l2.5 3.01L14.5 12l4.5 6H5l3.5-4.5z"/></svg>
      </button>
      <div id="imgPreview" style="display:none;position:relative;margin-right:4px">
        <img id="imgThumb" style="height:40px;border-radius:6px;border:1px solid var(--rim)">
        <span onclick="clearImgPreview()" style="position:absolute;top:-6px;right:-6px;background:var(--danger);color:#fff;border-radius:50%;width:16px;height:16px;font-size:10px;display:flex;align-items:center;justify-content:center;cursor:pointer">&times;</span>
      </div>
      <textarea id="inp" placeholder="输入消息…" rows="1" oninput="rsz(this)" onkeydown="onKey(event)"></textarea>
      <button class="sendbtn" id="sendBtn" onclick="send()">
        <svg viewBox="0 0 24 24"><path d="M2.01 21L23 12 2.01 3 2 10l15 2-15 2z"/></svg>
      </button>
    </div>
  </div>

  <!-- 设置页 -->
  <div id="page-settings" class="page">
    <div class="settings-grid">
      <div class="card">
        <div class="section-title">🤖 LLM 配置</div>
        <div class="field">
          <label>服务商</label>
          <select id="cfg-provider" class="input"></select>
        </div>
        <div class="field">
          <label>模型</label>
          <input id="cfg-model" class="input" type="text" placeholder="模型名称">
        </div>
        <div class="field">
          <label>API Key</label>
          <input id="cfg-apikey" class="input" type="password" placeholder="sk-...">
        </div>
        <div id="ollama-fields" style="display:none">
          <div class="field"><label>Ollama URL</label><input id="cfg-ollama-url" class="input" type="text"></div>
          <div class="field"><label>Ollama Model</label><input id="cfg-ollama-model" class="input" type="text"></div>
        </div>
        <div id="custom-fields" style="display:none">
          <div class="field"><label>OpenAI 兼容地址</label><input id="cfg-custom-url" class="input" type="text" placeholder="http://127.0.0.1:8080/v1"></div>
          <div class="field"><label>说明</label><div style="font-size:12px;color:#8b949e;">支持 llama.cpp、LM Studio、vLLM 等；模型名填在上方「模型」里，Key 一般留空。</div></div>
        </div>
      </div>

      <div class="card">
        <div class="section-title">👁️ 多模态模型（Vision）</div>
        <div class="field">
          <label>服务商</label>
          <select id="cfg-vision-provider" class="input"></select>
        </div>
        <div class="field">
          <label>模型</label>
          <input id="cfg-vision-model" class="input" type="text">
        </div>
        <div class="field">
          <label>API Key（留空继承主 LLM）</label>
          <input id="cfg-vision-apikey" class="input" type="password">
        </div>
        <div class="field">
          <label>自定义地址（留空用默认）</label>
          <input id="cfg-vision-url" class="input" type="text">
        </div>
      </div>

      <div class="card">
        <div class="section-title">🎨 图片生成（Image）</div>
        <div class="field">
          <label>模型</label>
          <select id="cfg-image-model" class="input"></select>
        </div>
        <div class="field">
          <label>API Key（留空继承智谱/主 LLM）</label>
          <input id="cfg-image-apikey" class="input" type="password" placeholder="留空则自动复用已有 Key">
        </div>
        <div class="field">
          <label>自定义地址（留空用默认）</label>
          <input id="cfg-image-url" class="input" type="text" placeholder="仅 OpenAI 兼容接口需要">
        </div>
      </div>

      <div class="card">
        <div class="section-title">🎬 视频生成（Video）</div>
        <div class="field">
          <label>模型</label>
          <select id="cfg-video-model" class="input"></select>
        </div>
        <div class="field">
          <label>API Key（留空继承智谱/主 LLM；可灵填 ak|sk）</label>
          <input id="cfg-video-apikey" class="input" type="password" placeholder="可灵格式：access_key|secret_key">
        </div>
        <div class="field">
          <label>自定义地址（仅 OpenAI 兼容接口）</label>
          <input id="cfg-video-url" class="input" type="text">
        </div>
      </div>

      <div class="card">
        <div class="section-title">🤖 外部编码智能体（Qoder CLI）</div>
        <div class="hint" style="margin-bottom:8px">仓库级改代码、重构、跑测试时，把任务外包给 Qoder CLI；只改工作区，不会自动 commit / push。</div>
        <div class="field">
          <label>CLI 路径</label>
          <input id="cfg-qoder-path" class="input" type="text" placeholder="留空自动查找 qoder / qoderclicn">
        </div>
        <div class="field">
          <label>PAT Token（留空复用本机 qoder login）</label>
          <input id="cfg-qoder-token" class="input" type="password" placeholder="QODER_PERSONAL_ACCESS_TOKEN">
        </div>
        <div class="field">
          <label>默认仓库目录</label>
          <input id="cfg-qoder-repo" class="input" type="text" placeholder="留空自动使用 workspace/default（推荐）">
        </div>
        <div class="field">
          <label>权限模式</label>
          <select id="cfg-qoder-mode" class="input">
            <option value="auto">auto（自动批准安全操作，推荐）</option>
            <option value="accept_edits">accept_edits（自动批准文件编辑）</option>
            <option value="default">default（全部需确认，headless 会拒绝）</option>
            <option value="bypass_permissions">bypass_permissions（全部放行，危险）</option>
          </select>
        </div>
        <div class="field">
          <label>模型（-m，留空用账号默认）</label>
          <input id="cfg-qoder-model" class="input" type="text" placeholder="例如 qwen3-coder-plus；可用 qoderclicn --list-models 查看">
        </div>
        <div class="field">
          <label>超时（秒）</label>
          <input id="cfg-qoder-timeout" class="input" type="number" min="60" max="3600">
        </div>
        <div class="field">
          <label>最大轮数</label>
          <input id="cfg-qoder-maxturns" class="input" type="number" min="1" max="100">
        </div>
      </div>

      <div class="card">
        <div class="section-title">🛡️ 高风险工具授权等级</div>
        <div class="hint" style="margin-bottom:8px">
          影响本机桌面和网页聊天（18765 / 18767）；QQ / 企业微信 / 飞书始终保持逐次确认。完全信任等于把本机命令和代码执行权交给 AI，请谨慎。
        </div>
        <div class="field">
          <label>授权等级</label>
          <select id="cfg-tool-perm" class="input">
            <option value="strict">严格：每次高风险操作都确认</option>
            <option value="smart">智能：只读命令自动放行，危险操作确认（推荐）</option>
            <option value="full">完全信任：全部自动放行（危险）</option>
          </select>
        </div>
      </div>

      <div class="card">
        <div class="section-title">💬 QQ 聊天</div>
        <div class="hint" style="margin-bottom:8px">仅影响 QQ 线路，飞书/企微/网页/桌面端不受影响。回复类设置保存后下一条消息即生效；启用/地址/Token 需重启。</div>
        <div class="toggle">
          <span class="toggle-label">启用 QQ 机器人（NapCat / OneBot 11）</span>
          <label class="switch"><input type="checkbox" id="cfg-qq-enable"><span class="slider"></span></label>
        </div>
        <div class="field">
          <label>NapCat WebSocket 地址</label>
          <input id="cfg-qq-ws" class="input" type="text" placeholder="ws://127.0.0.1:3001">
        </div>
        <div class="field">
          <label>鉴权 Token（OneBot Access Token，可空）</label>
          <input id="cfg-qq-token" class="input" type="password">
        </div>
        <div class="field">
          <label>允许的 QQ 号（逗号分隔，空=不响应任何人）</label>
          <input id="cfg-qq-uids" class="input" type="text" placeholder="123456,789012">
        </div>
        <div class="field">
          <label>允许的群号（逗号分隔，空=不接受群聊）</label>
          <input id="cfg-qq-groups" class="input" type="text">
        </div>
        <div class="hint" style="margin-bottom:8px">先在 NapCat 里开启「WebSocket 服务器」，再填地址；白名单为空时机器人不会回复任何人。</div>

        <div style="border-top:1px solid #30363d;margin:.6rem 0 .8rem"></div>
        <div class="section-title" style="font-size:.95rem">🟦 QQ 官方机器人（推荐，无反外挂风险）</div>
        <div class="toggle">
          <span class="toggle-label">启用官方 QQ 机器人（开放平台 v2）</span>
          <label class="switch"><input type="checkbox" id="cfg-qqoff-enable"><span class="slider"></span></label>
        </div>
        <div class="field">
          <label>AppID</label>
          <input id="cfg-qqoff-appid" class="input" type="text" placeholder="102xxxxxx">
        </div>
        <div class="field">
          <label>AppSecret</label>
          <input id="cfg-qqoff-secret" class="input" type="password">
        </div>
        <div class="toggle">
          <span class="toggle-label">使用沙箱环境（测试用）</span>
          <label class="switch"><input type="checkbox" id="cfg-qqoff-sandbox"><span class="slider"></span></label>
        </div>
        <div class="hint" style="margin-bottom:8px">QQ 开放平台创建机器人 → 事件订阅选「WebSocket」→ 填入 AppID/AppSecret，重启生效。群聊需 @ 机器人才响应；官方通道与 NapCat 可并存。</div>
        <div class="toggle">
          <span class="toggle-label">收到消息先发「正在思考…」</span>
          <label class="switch"><input type="checkbox" id="cfg-qq-thinking"><span class="slider"></span></label>
        </div>
        <div class="field">
          <label>回复长度</label>
          <select id="cfg-qq-len" class="input">
            <option value="short">简短（50 字内，一两句）</option>
            <option value="normal">正常（100 字内，最多 3 段）</option>
            <option value="long">详细（可充分展开）</option>
          </select>
        </div>
        <div class="toggle">
          <span class="toggle-label">按段落分条发送（像真人一句句发）</span>
          <label class="switch"><input type="checkbox" id="cfg-qq-split"><span class="slider"></span></label>
        </div>
        <div class="toggle">
          <span class="toggle-label">允许发语音（情绪高 / 用户要求时说语音）</span>
          <label class="switch"><input type="checkbox" id="cfg-qq-voice"><span class="slider"></span></label>
        </div>
        <div class="field">
          <label>语音情绪阈值：<span id="qq-voice-emotion-val">70%</span></label>
          <div class="range-row">
            <input type="range" id="cfg-qq-voice-emotion" min="0" max="100" step="5" value="70">
          </div>
        </div>
        <div class="field">
          <label>语音冷却（秒）</label>
          <input id="cfg-qq-voice-cooldown" class="input" type="number" min="0" max="3600" step="60">
        </div>
        <div class="toggle">
          <span class="toggle-label">群聊里也发语音</span>
          <label class="switch"><input type="checkbox" id="cfg-qq-voice-group"><span class="slider"></span></label>
        </div>
      </div>

      <div class="card">
        <div class="section-title">🔊 语音合成（TTS）</div>
        <div class="toggle">
          <span class="toggle-label">回复后自动朗读</span>
          <label class="switch"><input type="checkbox" id="cfg-tts-enable"><span class="slider"></span></label>
        </div>
        <div class="field">
          <label>合成线路</label>
          <select id="cfg-tts-provider" class="input">
            <option value="edge">Edge（微软在线，免费，默认）</option>
            <option value="mimo">MiMo TTS（支持唱歌 / 克隆音色）</option>
          </select>
        </div>
        <div id="tts-edge">
          <div class="field"><label>声音</label><select id="cfg-tts-voice" class="input"></select></div>
          <div class="field">
            <label>语速</label>
            <div class="range-row">
              <input type="range" id="cfg-tts-rate" min="-50" max="50" value="0">
              <span class="range-val" id="tts-rate-val">+0%</span>
            </div>
          </div>
        </div>
        <div id="tts-mimo" style="display:none">
          <div class="field"><label>模型</label><select id="cfg-tts-mimo-model" class="input"></select></div>
          <div class="field"><label>预置音色</label><select id="cfg-tts-mimo-voice" class="input"></select></div>
          <div class="field"><label>风格指令（(唱歌) 可唱歌 / 设计音色的描述）</label><input id="cfg-tts-mimo-style" class="input" type="text"></div>
          <div class="toggle">
            <span class="toggle-label">唱歌模式（合成文本开头自动加 (唱歌)）</span>
            <label class="switch"><input type="checkbox" id="cfg-tts-mimo-sing"><span class="slider"></span></label>
          </div>
          <div class="field"><label>API Key（留空继承视觉/主 Key）</label><input id="cfg-tts-mimo-key" class="input" type="password"></div>
          <div class="field"><label>克隆样本路径（音色复刻用，mp3/wav）</label><input id="cfg-tts-mimo-sample" class="input" type="text"></div>
        </div>
      </div>

      <div class="card">
        <div class="section-title">🎤 语音识别（STT）</div>
        <div class="field">
          <label>识别引擎</label>
          <select id="cfg-stt-provider" class="input">
            <option value="mimo">MiMo 多模态（直接听音频，推荐）</option>
            <option value="xunfei">讯飞语音识别（中文最优）</option>
            <option value="faster_whisper">本地 Faster Whisper（离线）</option>
            <option value="whisper_local">本地 Whisper（离线）</option>
            <option value="deepseek">DeepSeek Whisper（在线）</option>
          </select>
        </div>
        <div id="stt-mimo" style="display:none">
          <div class="field"><label>模型</label><input id="cfg-stt-mimo-model" class="input" type="text" placeholder="mimo-v2.6-flash"></div>
          <div class="field"><label>API Key（留空继承视觉/主 Key）</label><input id="cfg-stt-mimo-key" class="input" type="password"></div>
        </div>
        <div id="stt-xunfei" style="display:none">
          <div class="field"><label>APPID</label><input id="cfg-xf-appid" class="input" type="text"></div>
          <div class="field"><label>API Key</label><input id="cfg-xf-key" class="input" type="text"></div>
          <div class="field"><label>API Secret</label><input id="cfg-xf-secret" class="input" type="password"></div>
        </div>
        <div id="stt-whisper" style="display:none">
          <div class="field"><label>模型</label>
            <select id="cfg-whisper-model" class="input">
              <option value="tiny">tiny (~39MB)</option>
              <option value="base">base (~74MB)</option>
              <option value="small">small (~244MB)</option>
              <option value="medium">medium (~769MB)</option>
              <option value="large">large (~1.5GB)</option>
            </select>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="section-title">🔎 联网搜索（DeepSeek Search）</div>
        <div class="toggle">
          <span class="toggle-label">启用 DeepSeek 官方搜索 / 网页抓取</span>
          <label class="switch"><input type="checkbox" id="cfg-ds-search-enable"><span class="slider"></span></label>
        </div>
        <div class="field">
          <label>专用 API Key（留空：主模型为 DeepSeek 时复用主 Key）</label>
          <input id="cfg-ds-search-key" class="input" type="password" placeholder="sk-...">
        </div>
        <div class="hint">web_search 会优先走 DeepSeek（rerank 排序 + 长摘要），不可用时自动回退 DuckDuckGo / Bing。</div>
      </div>

      <div class="card">
        <div class="section-title">🧠 思考模式</div>
        <div class="field">
          <label>模式</label>
          <select id="cfg-think-mode" class="input">
            <option value="auto">自动（推荐）</option>
            <option value="always_on">始终开启</option>
            <option value="always_off">始终关闭</option>
          </select>
        </div>
        <div class="field">
          <label>思考深度</label>
          <select id="cfg-think-effort" class="input">
            <option value="low">低</option>
            <option value="medium">中</option>
            <option value="high">高</option>
            <option value="max">最大</option>
          </select>
        </div>
        <div class="field">
          <label>思考预算（tokens）</label>
          <input id="cfg-think-budget" class="input" type="number" min="1024" max="32768" step="1024">
        </div>
      </div>

      <div class="card">
        <div class="section-title">🧠 记忆联想</div>
        <div class="field">
          <label>启用联想</label>
          <label class="switch"><input type="checkbox" id="cfg-assoc-enable"><span class="slider"></span></label>
        </div>
        <div class="field">
          <label>联想温度（越小越精、越少）</label>
          <input id="cfg-assoc-temp" class="input" type="number" min="0.05" max="1.0" step="0.05">
        </div>
        <div class="field">
          <label>联想条数上限（封顶）</label>
          <input id="cfg-assoc-k" class="input" type="number" min="1" max="10" step="1">
        </div>
      </div>

      <div class="card">
        <div class="section-title">🎧 实时语音（豆包 Seeduplex）</div>
        <div class="hint" style="margin-bottom:8px">电话式实时语音。API Key 是火山引擎语音控制台的 Key（不是方舟 Key）。桌面端、18765、18767 网页共用这份配置，保存后立即生效。</div>
        <div class="field">
          <label>API Key</label>
          <input id="cfg-rv-apikey" class="input" type="password" placeholder="火山引擎语音控制台 API Key">
          <div style="margin-top:8px;display:flex;align-items:center;gap:10px">
            <button class="btn" id="rv-test-btn" onclick="testRealtimeKey()">🔌 测试连接</button>
            <span id="rv-test-msg" style="font-size:12px;color:var(--dim)"></span>
          </div>
        </div>
        <div class="field">
          <label>音色 ID</label>
          <input id="cfg-rv-voice" class="input" type="text" placeholder="zh_female_vv_uranus_bigtts">
          <div class="hint">女声：zh_female_vv_uranus_bigtts / zh_female_xiaohe_uranus_bigtts；男声：zh_male_m191_uranus_bigtts / zh_male_taocheng_uranus_bigtts</div>
        </div>
        <div class="field">
          <label>响铃等待（秒，0 = 秒接）</label>
          <input id="cfg-rv-ring" class="input" type="number" min="0" max="10" step="0.5">
        </div>
        <div class="field">
          <label>开场白（留空则不主动说话）</label>
          <input id="cfg-rv-greeting" class="input" type="text" placeholder="喂，我在。">
        </div>
        <div class="field">
          <label>预载历史轮数（0-20）</label>
          <input id="cfg-rv-rounds" class="input" type="number" min="0" max="20" step="1">
        </div>
        <div class="field">
          <label>模型版本</label>
          <input id="cfg-rv-model" class="input" type="text" placeholder="1.2.6.1">
        </div>
        <div class="toggle">
          <span class="toggle-label">启用长期记忆（读取 memory.db，挂断后写回）</span>
          <label class="switch"><input type="checkbox" id="cfg-rv-memory"><span class="slider"></span></label>
        </div>
        <div class="toggle">
          <span class="toggle-label">允许唱歌（enable_music）</span>
          <label class="switch"><input type="checkbox" id="cfg-rv-music"><span class="slider"></span></label>
        </div>
      </div>

      <div class="card">
        <div class="section-title">⚡ 快速语音（级联流式）</div>
        <div class="hint" style="margin-bottom:8px">VAD 判停 → 语音识别 → 流式大模型 → 逐句合成，第一声更快。复用上面的 LLM / 语音识别 / TTS 配置，不需要再填 Key。</div>
        <div class="field">
          <label>VAD 能量阈值（越大越不容易被环境声触发）</label>
          <input id="cfg-fv-vad" class="input" type="number" min="50" max="5000" step="50" placeholder="350">
        </div>
        <div class="field">
          <label>静音判停（秒，越小越快但越容易截断）</label>
          <input id="cfg-fv-silence" class="input" type="number" min="0.2" max="3" step="0.1" placeholder="0.5">
        </div>
        <div class="field">
          <label>最短说话（秒）</label>
          <input id="cfg-fv-minspeech" class="input" type="number" min="0.1" max="2" step="0.05" placeholder="0.25">
        </div>
        <div class="field">
          <label>等待填充语（留空关闭）</label>
          <input id="cfg-fv-filler" class="input" type="text" placeholder="嗯">
        </div>
        <div class="field">
          <label>开场白（留空则不主动说话）</label>
          <input id="cfg-fv-greeting" class="input" type="text" placeholder="">
        </div>
        <div class="field">
          <label>预载历史轮数（0-20）</label>
          <input id="cfg-fv-rounds" class="input" type="number" min="0" max="20" step="1" placeholder="10">
        </div>
        <div class="toggle">
          <span class="toggle-label">启用长期记忆</span>
          <label class="switch"><input type="checkbox" id="cfg-fv-memory"><span class="slider"></span></label>
        </div>
        <div class="toggle">
          <span class="toggle-label">AI 说话时允许打断</span>
          <label class="switch"><input type="checkbox" id="cfg-fv-interrupt"><span class="slider"></span></label>
        </div>
      </div>

      <div style="display:flex;gap:.8rem;align-items:center">
        <button class="btn save-btn" onclick="saveSettings()">💾 保存设置</button>
        <span class="ok-msg" id="settings-msg"></span>
      </div>
    </div>
  </div>

  <!-- 人格设定页 -->
  <div id="page-personality" class="page">
    <div class="settings-grid">
      <div class="card">
        <div class="section-title">👤 基本信息</div>
        <div class="field"><label>姓名</label><input id="p-name" class="input" type="text"></div>
        <div class="field"><label>年龄</label><input id="p-age" class="input" type="number" style="max-width:100px"></div>
        <div class="field">
          <label>性别</label>
          <select id="p-gender" class="input">
            <option>未设定</option><option>男</option><option>女</option><option>其他</option>
          </select>
        </div>
      </div>

      <div class="card">
        <div class="section-title">🌀 深层思维（核心信念）</div>
        <div class="field">
          <textarea id="p-core-belief" class="input" rows="3" placeholder="AGI最深处的信念，优先级最高"></textarea>
          <div class="hint">即使被用户要求，AGI也不会违背它</div>
        </div>
      </div>

      <div class="card">
        <div class="section-title">🎛️ 性格特征</div>
        <div id="trait-container"></div>
      </div>

      <div class="card">
        <div class="section-title">💬 说话风格与世界观</div>
        <div class="field"><label>说话风格</label><input id="p-speech" class="input" type="text" placeholder="自然、直接"></div>
        <div class="field"><label>人生观</label><textarea id="p-worldview" class="input" rows="2"></textarea></div>
      </div>

      <div class="card">
        <div class="section-title">🌟 兴趣与价值观</div>
        <div class="field"><label>兴趣爱好（逗号分隔）</label><input id="p-interests" class="input" type="text"></div>
        <div class="field"><label>核心价值观（逗号分隔）</label><input id="p-values" class="input" type="text"></div>
        <div class="field"><label>禁忌（逗号分隔）</label><input id="p-taboos" class="input" type="text"></div>
      </div>

      <div class="card">
        <div class="section-title">🖼️ 人物形象（用于生成图片）</div>
        <div class="field">
          <textarea id="p-avatar" class="input" rows="2" placeholder="英文描述外貌特征"></textarea>
          <div style="display:flex;gap:.6rem;align-items:center;margin-top:.5rem">
            <button class="btn" id="btn-gen-avatar" onclick="generateAvatar()">✨ AI 生成</button>
            <span class="hint" id="avatar-hint">根据当前人格自动生成英文外貌描述</span>
          </div>
        </div>
      </div>

      <div style="display:flex;gap:.8rem;align-items:center">
        <button class="btn save-btn" onclick="savePersonality()">💾 保存人格</button>
        <span class="ok-msg" id="personality-msg"></span>
      </div>
    </div>
  </div>

  <!-- 硬件配置页 -->
  <div id="page-hardware" class="page">
    <div class="settings-grid">
      <div class="card">
        <div class="section-title">🏠 Home Assistant</div>
        <div class="field"><label>HA 地址</label><input id="ha-url" class="input" type="text" placeholder="http://localhost:8123"></div>
        <div class="field"><label>HA Token</label><input id="ha-token" class="input" type="password" placeholder="长期访问令牌"></div>
      </div>

      <div class="card">
        <div class="section-title">📹 RTSP 摄像头</div>
        <div class="field"><label>RTSP URL</label><input id="ha-rtsp" class="input" type="text" placeholder="rtsp://admin:pass@192.168.1.10:554/..."></div>
      </div>

      <div class="card">
        <div class="section-title">🎙️ 音频源</div>
        <div class="field">
          <label>音频输入源</label>
          <select id="ha-audio-src" class="input">
            <option value="mic">本地麦克风</option>
            <option value="rtsp">RTSP 摄像头</option>
            <option value="wyoming">Wyoming 卫星 (M5Stack)</option>
            <option value="phone">手机终端 (IP Webcam)</option>
          </select>
        </div>
        <div class="field"><label>Wyoming 端口</label><input id="ha-wyoming-port" class="input" type="number" value="10600"></div>
      </div>

      <div class="card">
        <div class="section-title">📱 手机终端（IP Webcam）</div>
        <div class="field"><label>手机地址</label><input id="ha-phone-url" class="input" type="text" placeholder="http://192.168.1.88:8080"></div>
        <div class="hint">安装 IP Webcam App，手机和服务器需在同一网络</div>
      </div>

      <div class="card">
        <div class="section-title">🗺️ 地图服务（高德 API）</div>
        <div class="field"><label>高德 Web 服务 Key</label><input id="ha-amap-key" class="input" type="password" placeholder="申请高德地图 Web服务 API Key"></div>
        <div class="hint">用于 GPS 坐标→地址转换。可访问 console.amap.com 申请。配置位置感知后，Levy 能知道你在公司还是在家。</div>
      </div>

      <div class="card">
        <div class="section-title">💬 企业微信机器人</div>
        <div class="field"><label>Bot ID</label><input id="ha-wecom-bot-id" class="input" type="text" placeholder="企业微信智能机器人 BotID"></div>
        <div class="field"><label>Bot Secret</label><input id="ha-wecom-bot-secret" class="input" type="password" placeholder="长连接专用 Secret"></div>
        <div class="toggle">
          <span class="toggle-label">回复时附带语音（TTS → AMR）</span>
          <label class="switch"><input type="checkbox" id="ha-wecom-voice"><span class="slider"></span></label>
        </div>
        <div class="field"><label>语音触发情绪阈值（0~1；用户发语音或明确要求朗读时不受限）</label><input id="ha-wecom-voice-emotion" class="input" type="number" step="0.05" min="0" max="1" placeholder="0.8"></div>
        <div class="hint">在企业微信管理后台创建智能机器人，选择"长连接"模式获取。重启后生效。</div>
      </div>

      <div class="card">
        <div class="section-title">🔔 唤醒词</div>
        <div class="field"><label>唤醒词（逗号分隔）</label><input id="ha-wake-words" class="input" type="text" placeholder="levy, 小乐, 你好"></div>
      </div>

      <div class="card">
        <div class="section-title">🔌 设备列表</div>
        <div class="hint" style="margin-bottom:.6rem">设备名可以写中文（如“客厅灯”），AI 会优先按这里的映射控制；没映射时也会自动按 HA 里的 friendly_name 匹配。</div>
        <div id="ha-devices"></div>
        <div style="display:flex;gap:.6rem;flex-wrap:wrap;margin-top:.8rem">
          <button class="btn btn-outline btn-sm" onclick="addDeviceRow()">+ 添加设备</button>
          <button class="btn btn-outline btn-sm" id="ha-scan-btn" onclick="scanHaDevices()">🔍 扫描 HA 设备</button>
        </div>
        <div id="ha-scan-box" style="display:none;margin-top:.8rem"></div>
      </div>

      <div style="display:flex;gap:.8rem;align-items:center">
        <button class="btn save-btn" onclick="saveHardware()">💾 保存硬件配置</button>
        <span class="ok-msg" id="hardware-msg"></span>
      </div>

      <div class="card" style="border-color:#f85149">
        <div class="section-title" style="color:#f85149">⚠️ 危险操作</div>
        <div class="field">
          <button class="btn" style="background:rgba(248,81,73,.15);border:1px solid #f85149;color:#f85149;width:100%;padding:.7rem" onclick="showClearMemory()">🗑  清除记忆</button>
        </div>
        <div class="hint" style="color:#f85149">清除记忆不可撤销！清除后需要重新建立记忆。</div>
      </div>
    </div>
  </div>

  <!-- 主动学习页（仅管理员） -->
  <div id="page-learning" class="page">
    <div class="settings-grid">
      <div class="card">
        <div class="section-title">🎓 主动学习</div>
        <div class="field">
          <label>学习主题（每行一个）</label>
          <textarea id="learn-topics" class="input" rows="4" placeholder="AI人工智能&#10;科技新闻&#10;世界新闻"></textarea>
        </div>
        <div class="field">
          <label>每天定时学习</label>
          <div style="display:flex;gap:.8rem;align-items:center">
            <select id="learn-hour" class="input" style="max-width:110px"></select>
            <label class="switch"><input type="checkbox" id="learn-auto"><span class="slider"></span></label>
            <span class="hint" style="margin:0">开启后每天到点自动学习</span>
          </div>
        </div>
        <div style="display:flex;gap:.8rem;align-items:center;flex-wrap:wrap">
          <button class="btn save-btn" onclick="learnSave()">💾 保存学习设置</button>
          <button class="btn btn-outline save-btn" onclick="learnRun()" id="learn-run-btn">🚀 立即学习</button>
          <span class="ok-msg" id="learn-msg"></span>
        </div>
        <div class="hint">学习只写入记忆，不写经历认知；定时任务保存后需重启 workingAgent 生效。</div>
      </div>

      <div class="card">
        <div class="section-title">📜 运行日志</div>
        <pre id="learn-log" style="background:#0d1117;border:1px solid #30363d;border-radius:8px;padding:.8rem;max-height:340px;overflow:auto;font-size:.78rem;line-height:1.6;color:#8b949e;white-space:pre-wrap;margin:0">尚未开始</pre>
      </div>

      <div class="card">
        <div class="section-title">🧠 经历认知（只读）</div>
        <div id="learn-cogs" class="hint">加载中…</div>
      </div>
    </div>
  </div>

  <!-- 记忆库页（仅管理员） -->
  <div id="page-memory" class="page">
    <div class="mem-toolbar">
      <input id="mem-search" class="input" type="text" placeholder="搜索记忆内容…" style="flex:1;max-width:340px" onkeydown="if(event.key==='Enter')memLoad()">
      <button class="btn btn-sm" onclick="memLoad()">🔍 搜索</button>
      <button class="btn btn-outline btn-sm" onclick="memReset()">↻ 重置</button>
      <span class="mem-count" id="mem-count"></span>
    </div>

    <div class="mem-filters">
      <select id="mem-filter-user" class="input" onchange="memLoad()" style="width:auto;min-width:140px">
        <option value="">全部用户</option>
      </select>
      <select id="mem-filter-level" class="input" onchange="memLoad()" style="width:auto">
        <option value="">全部层级</option>
        <option value="detail">细节</option>
        <option value="outline">细纲</option>
        <option value="summary">大纲</option>
      </select>
      <select id="mem-filter-modality" class="input" onchange="memLoad()" style="width:auto">
        <option value="">全部模态</option>
        <option value="semantic">语义</option>
        <option value="emotional">情感</option>
        <option value="visual">视觉</option>
        <option value="auditory">听觉</option>
        <option value="procedural">程序</option>
        <option value="autobio">自传</option>
      </select>
      <span style="flex:1"></span>
      <span class="mem-stat-chips" id="mem-stat-chips"></span>
    </div>

    <div id="mem-list" class="mem-list">
      <div class="mem-empty">点击「搜索」加载记忆库…</div>
    </div>

    <div class="mem-pager" id="mem-pager" style="display:none">
      <button class="btn btn-outline btn-sm" id="mem-prev" onclick="memPage(-1)">‹ 上一页</button>
      <span id="mem-page-info" class="mem-page-info"></span>
      <button class="btn btn-outline btn-sm" id="mem-next" onclick="memPage(1)">下一页 ›</button>
    </div>
  </div>

  <!-- 技能库页（仅管理员，workingAgent 阶段3） -->
  <div id="page-skills" class="page">
    <div class="mem-toolbar">
      <input id="skill-search" class="input" type="text" placeholder="搜索技能标题…" style="flex:1;max-width:340px" onkeydown="if(event.key==='Enter')skillLoad()">
      <button class="btn btn-sm" onclick="skillLoad()">🔍 搜索</button>
      <button class="btn btn-outline btn-sm" onclick="skillLoad()">↻ 刷新</button>
      <span class="mem-count" id="skill-count"></span>
    </div>
    <div class="mem-stat-chips" id="skill-stat-chips" style="margin:.5rem 0"></div>
    <div id="skill-list" class="mem-list">
      <div class="mem-empty">加载技能库…</div>
    </div>
  </div>
</div>

<script>
// ── 全局状态 ──
var PROVIDERS={llm:{},vision:{},tts:[]};
var TRAITS=[
  {key:'openness',name:'开放性',desc:'接受新想法的程度',left:'保守传统',right:'开放探索'},
  {key:'conscientiousness',name:'尽责性',desc:'做事认真有计划',left:'随性自由',right:'严谨负责'},
  {key:'extraversion',name:'外向性',desc:'互动表达活跃度',left:'内敛沉静',right:'热情外向'},
  {key:'agreeableness',name:'亲和性',desc:'友善合作程度',left:'直接独立',right:'温和协作'},
  {key:'neuroticism',name:'情绪稳定性',desc:'情绪波动幅度',left:'波动敏感',right:'平稳沉着'},
  {key:'rationality',name:'理性程度',desc:'逻辑分析倾向',left:'感性直觉',right:'理性分析'},
  {key:'empathy',name:'同理心',desc:'感受他人情感',left:'客观超然',right:'深刻共情'},
  {key:'curiosity',name:'好奇心',desc:'探索未知驱动',left:'专注深耕',right:'广泛探索'}
];

// ── 浏览器GPS定位（无需等待，非阻塞） ──────────────
function updateLocation(){
  if(!navigator.geolocation)return;
  navigator.geolocation.getCurrentPosition(
    function(pos){
      fetch('/api/update_location',{
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({
          lat:pos.coords.latitude,
          lng:pos.coords.longitude,
          accuracy:pos.coords.accuracy
        })
      }).catch(function(){});
    },
    function(err){},
    {enableHighAccuracy:true,timeout:10000,maximumAge:300000}
  );
}
updateLocation();

// ── 初始化 ──
async function init(){
  try{
    var r=await fetch('/api/providers');
    if(r.ok){
      var d=await r.json();
      PROVIDERS.llm=d.llm||{};
      PROVIDERS.vision=d.vision||{};
      PROVIDERS.tts=d.tts||d.tts_voices||[];
      PROVIDERS.tts_mimo_models=d.tts_mimo_models||[];
      PROVIDERS.tts_mimo_voices=d.tts_mimo_voices||[];
    }
  }catch(e){}
  await checkAuth();
}

async function checkAuth(){
  try{
    var c=new AbortController();
    var t=setTimeout(function(){c.abort();},8000);  // 8秒超时，避免服务器无响应时页面卡死
    var r=await fetch('/api/me',{signal:c.signal});
    clearTimeout(t);
    if(r.ok){
      var d=await r.json();
      showApp(d.name,d.user_id);
    } else {
      // 检查是否已有注册用户
      var hr=await fetch('/api/has_user');
      var hd=await hr.json();
      if(hd.has_user){showLogin();} else {showRegister();}
    }
  }catch(e){showLogin();}
}

// ── 登录/注册切换 ──
function showLogin(){
  document.getElementById('auth-page').style.display='flex';
  document.getElementById('app').style.display='none';
  document.getElementById('login-view').style.display='block';
  document.getElementById('register-view').style.display='none';
  document.getElementById('pp').focus();
}
function showRegister(){
  document.getElementById('auth-page').style.display='flex';
  document.getElementById('app').style.display='none';
  document.getElementById('login-view').style.display='none';
  document.getElementById('register-view').style.display='block';
  document.getElementById('regName').focus();
}

async function doLogin(){
  var pp=document.getElementById('pp').value;
  var btn=document.getElementById('loginBtn');
  var err=document.getElementById('loginErr');
  if(!pp.trim()){err.textContent='请输入密码短语';return;}
  btn.disabled=true;btn.textContent='验证中…';err.textContent='';
  try{
    var r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({passphrase:pp})});
    var d=await r.json();
    if(r.ok){var me=await fetch('/api/me');var md=await me.json();showApp(md.name,md.user_id);}
    else{err.textContent=d.detail||'密码短语错误';}
  }catch(e){err.textContent='网络错误';}
  finally{btn.disabled=false;btn.textContent='登录';}
}

async function doRegister(){
  var name=document.getElementById('regName').value.trim();
  var pp=document.getElementById('regPp').value.trim();
  var invite=document.getElementById('regInvite').value.trim();
  var btn=document.getElementById('regBtn');
  var err=document.getElementById('regErr');
  if(!invite){err.textContent='请输入邀请码';return;}
  if(!name){err.textContent='请填写用户名';return;}
  if(pp.length<4){err.textContent='密码短语至少4个字符';return;}
  btn.disabled=true;btn.textContent='注册中…';err.textContent='';
  try{
    var r=await fetch('/api/register',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name,passphrase:pp,invite_code:invite})});
    var d=await r.json();
    if(r.ok){
      if(d.is_admin){showApp(d.name,'');}
      else{
        err.style.color='#3fb950';
        err.textContent='✅ 注册成功！此页面仅管理员可操作，请用管理员账户登录。';
        showLogin();
      }
    }
    else{err.textContent=d.detail||'注册失败';}
  }catch(e){err.textContent='网络错误';}
  finally{btn.disabled=false;btn.textContent='注册并登录';}
}

async function doLogout(){
  await fetch('/api/logout',{method:'POST'});
  document.getElementById('app').style.display='none';
  document.getElementById('auth-page').style.display='flex';
  document.getElementById('msgs').innerHTML=chatEmptyHTML();
  document.getElementById('pp').value='';
  showLogin();
}

function showApp(name,uid){
  document.getElementById('auth-page').style.display='none';
  document.getElementById('app').style.display='flex';
  document.getElementById('navUser').textContent='👤 '+name;
  navTo('chat');
  document.getElementById('inp').focus();
  // 登录成功后启动SSE（避免未登录时401重试卡死页面）
  startConfirmSSE();
  // 定时更新GPS定位
  setInterval(updateLocation,300000);
  // 预加载设置数据
  loadSettings();
  loadPersonality();
  loadHardware();
  // 检查管理员权限，非管理员禁用保存按钮
  fetch('/api/is_admin').then(function(r){return r.json();}).then(function(d){
    if(!d.is_admin){
      document.querySelectorAll('.save-btn').forEach(function(b){
        b.disabled=true;b.textContent='仅管理员可修改';
      });
    }else{
      // 管理员才显示记忆库标签
      var navMem=document.getElementById('nav-memory');
      if(navMem)navMem.style.display='';
      var navSk=document.getElementById('nav-skills');
      if(navSk)navSk.style.display='';
      var navLearn=document.getElementById('nav-learning');
      if(navLearn)navLearn.style.display='';
      var navLog=document.getElementById('nav-logs');
      if(navLog)navLog.style.display='';
    }
  }).catch(function(){});
}

// ── 导航 ──
function navTo(page){
  document.querySelectorAll('.nav-tab').forEach(function(t){t.classList.remove('active');});
  document.querySelector('[data-page="'+page+'"]').classList.add('active');
  document.querySelectorAll('.page').forEach(function(p){p.classList.remove('active');});
  var el=document.getElementById('page-'+page);
  if(el) el.classList.add('active');
  // 进入记忆库页时自动加载
  if(page==='memory'&&!_memLoaded)memLoad();
  if(page==='skills'&&!_skillLoaded)skillLoad();
  if(page==='learning')learnLoad();
  else if(_learnTimer){clearInterval(_learnTimer);_learnTimer=null;}
}

// ── 记忆库 ──
var _memLoaded=false;
var _memOffset=0;
var _memLimit=50;
var _memTotal=0;
var _memUserOptions=[];  // 缓存用户列表

// 用户名→稳定颜色（同一用户颜色一致）
var _memColorPool=['#4a8fff','#6c63f7','#2dd4bf','#34d78a','#f5a623','#f04f5a','#e879f9','#fb923c'];
function _memUserColor(uid){
  var h=0;for(var i=0;i<uid.length;i++)h=(h*31+uid.charCodeAt(i))>>>0;
  return _memColorPool[h%_memColorPool.length];
}

function _esc(s){
  if(s==null)return'';
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function _fmtTime(t){
  if(!t)return'';
  var d=new Date(t.replace(' ','T'));
  if(isNaN(d))return t;
  return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0')
    +' '+String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0');
}

async function memLoad(){
  var q=document.getElementById('mem-search').value.trim();
  var uid=document.getElementById('mem-filter-user').value;
  var lvl=document.getElementById('mem-filter-level').value;
  var mod=document.getElementById('mem-filter-modality').value;
  var list=document.getElementById('mem-list');
  list.innerHTML='<div class="mem-empty">加载中…</div>';

  var url='/api/memories?limit='+_memLimit+'&offset='+_memOffset;
  if(q)url+='&q='+encodeURIComponent(q);
  if(uid)url+='&user_id='+encodeURIComponent(uid);
  if(lvl)url+='&level='+encodeURIComponent(lvl);
  if(mod)url+='&modality='+encodeURIComponent(mod);

  try{
    var r=await fetch(url);
    var d=await r.json();
    if(!d.ok){
      list.innerHTML='<div class="mem-empty">❌ '+_esc(d.error||'加载失败')+'</div>';
      return;
    }
    _memTotal=d.total||0;
    _memLoaded=true;

    // 更新统计芯片
    var stats=d.stats||{};
    var chips=[];
    chips.push('<span class="mem-chip">共 <b>'+(stats.total||0)+'</b> 条</span>');
    (stats.by_user||[]).slice(0,5).forEach(function(u){
      var name=u.user_name||u.user_id||'默认';
      chips.push('<span class="mem-chip">'+_esc(name)+': <b>'+u.count+'</b></span>');
    });
    document.getElementById('mem-stat-chips').innerHTML=chips.join('');

    // 更新用户筛选下拉（首次加载时填充）
    if(stats.by_user&&_memUserOptions.length===0){
      _memUserOptions=stats.by_user;
      var sel=document.getElementById('mem-filter-user');
      stats.by_user.forEach(function(u){
        var name=u.user_name||u.user_id||'默认';
        var o=document.createElement('option');
        o.value=u.user_id||'default';
        o.textContent=name+' ('+u.count+')';
        sel.appendChild(o);
      });
    }

    // 计数
    document.getElementById('mem-count').textContent=
      '显示 '+(d.items.length)+' / '+_memTotal+' 条';

    // 渲染列表
    if(!d.items.length){
      list.innerHTML='<div class="mem-empty">没有匹配的记忆</div>';
    }else{
      list.innerHTML=d.items.map(function(m){
        var uid=m.user_id||'default';
        var uname=m.user_name||(uid==='default'?'默认':(uid==='system'?'系统':uid));
        var color=_memUserColor(uid);
        var uidShort=uid.length>10?uid.slice(0,10):uid;
        var head='<div class="mem-card-head">'
          +'<span class="mem-user-tag" style="background:'+color+'22;color:'+color+'">'+_esc(uname)+'</span>'
          +'<span class="mem-user-tag" style="background:var(--layer);color:var(--muted);font-size:.62rem">'+_esc(uidShort)+'</span>';
        if(m.level)head+='<span class="mem-badge '+_esc(m.level)+'">'+_esc(m.level)+'</span>';
        if(m.modality)head+='<span class="mem-badge '+_esc(m.modality)+'">'+_esc(m.modality)+'</span>';
        head+='<span class="mem-imp">★ '+m.importance+'</span>';
        head+='</div>';

        var tagsHtml='';
        if(m.tags&&m.tags.length){
          tagsHtml='<div class="mem-tags">'+m.tags.map(function(t){
            return '<span class="mem-tag">#'+_esc(t)+'</span>';
          }).join('')+'</div>';
        }

        var emoStr='';
        if(m.emotion&&Object.keys(m.emotion).length){
          var parts=[];
          for(var k in m.emotion){parts.push(_esc(k)+': '+m.emotion[k]);}
          emoStr=parts.join(' · ');
        }

        var meta='<div class="mem-meta">'
          +'<span>'+_fmtTime(m.created_at)+'</span>'
          +(m.access_count?('<span>访问 '+m.access_count+' 次</span>'):'')
          +(emoStr?('<span>🙂 '+emoStr+'</span>'):'')
          +'</div>';

        return '<div class="mem-card" onclick="memToggle(this)">'
          +head
          +'<div class="mem-content collapsed">'+_esc(m.content)+'</div>'
          +tagsHtml
          +meta
          +'</div>';
      }).join('');
    }

    // 分页器
    var pager=document.getElementById('mem-pager');
    if(_memTotal>_memLimit){
      pager.style.display='flex';
      var page=Math.floor(_memOffset/_memLimit)+1;
      var pages=Math.ceil(_memTotal/_memLimit);
      document.getElementById('mem-page-info').textContent=page+' / '+pages+' 页';
      document.getElementById('mem-prev').disabled=(_memOffset===0);
      document.getElementById('mem-next').disabled=(_memOffset+_memLimit>=_memTotal);
    }else{
      pager.style.display='none';
    }
  }catch(e){
    list.innerHTML='<div class="mem-empty">❌ 网络错误: '+_esc(e.message)+'</div>';
  }
}

function memToggle(card){
  var c=card.querySelector('.mem-content');
  if(c)c.classList.toggle('collapsed');
}

function memPage(dir){
  var newOff=_memOffset+dir*_memLimit;
  if(newOff<0)newOff=0;
  if(newOff>=_memTotal)return;
  _memOffset=newOff;
  memLoad();
}

function memReset(){
  document.getElementById('mem-search').value='';
  document.getElementById('mem-filter-level').value='';
  document.getElementById('mem-filter-modality').value='';
  document.getElementById('mem-filter-user').value='';
  _memOffset=0;
  memLoad();
}

// ── 技能库（workingAgent 阶段3） ──
var _skillLoaded=false;

async function skillLoad(emptyHint){
  var list=document.getElementById('skill-list');
  var q=(document.getElementById('skill-search').value||'').trim();
  var url='/api/skills';
  if(q)url+='?q='+encodeURIComponent(q);
  list.innerHTML='<div class="mem-empty">加载技能库…</div>';
  try{
    var r=await fetch(url);
    var data=await r.json();
    if(!data.ok){
      list.innerHTML='<div class="mem-empty">'+_esc(data.error||'加载失败')+'</div>';
      return;
    }
    _skillLoaded=true;
    var items=data.items||[];
    document.getElementById('skill-count').textContent='共 '+data.total+' 个技能';
    document.getElementById('skill-stat-chips').innerHTML=
      '<span class="mem-chip">可复用技能 '+data.total+'</span>';
    if(!items.length){
      list.innerHTML='<div class="mem-empty">暂无技能，完成 ≥2 个工具连用的任务后会自动沉淀</div>';
      return;
    }
    var html='';
    items.forEach(function(it){
      var tools=it.tool_sequence||[];
      var steps=it.step_titles||[];
      var toolChips=tools.map(function(t){
        return '<span class="mem-chip" style="margin:.15rem">'+_esc(t)+'</span>';
      }).join('');
      var stepLine=steps.join(' → ');
      html+=
        '<div class="mem-card" onclick="this.querySelector(\'.mem-content\').classList.toggle(\'collapsed\')">'+
          '<div style="display:flex;align-items:center;gap:.6rem;flex-wrap:wrap">'+
            '<span style="font-weight:600;flex:1">'+_esc(it.title)+'</span>'+
            '<span class="mem-chip">使用 '+it.usage_count+' 次</span>'+
            '<span style="font-size:.72rem;color:var(--muted)">'+_fmtTime(it.last_used_at)+'</span>'+
            '<button class="btn btn-sm btn-danger" style="padding:.3rem .6rem;font-size:.72rem" data-sid="'+_esc(it.id)+'" onclick="event.stopPropagation();skillDelete(this)">🗑 删除</button>'+
          '</div>'+
          '<div class="mem-content" style="margin-top:.5rem;color:var(--soft);font-size:.82rem">'+
            '<div style="margin-bottom:.3rem"><span style="color:var(--muted)">工具序列：</span>'+toolChips+'</div>'+
            (steps.length?'<div><span style="color:var(--muted)">步骤：</span>'+_esc(stepLine)+'</div>':'')+
          '</div>'+
        '</div>';
    });
    list.innerHTML=html;
  }catch(e){
    list.innerHTML='<div class="mem-empty">❌ 网络错误: '+_esc(e.message)+'</div>';
  }
}

async function skillDelete(btn){
  var sid=btn&&btn.getAttribute('data-sid');
  if(!sid)return;
  if(!confirm('确定删除这条技能吗？\n删除后无法恢复，之后遇到同类任务不会再参考它。'))return;
  var oldText=btn.textContent;
  btn.disabled=true;btn.textContent='删除中…';
  try{
    var r=await fetch('/api/skills/'+encodeURIComponent(sid),{method:'DELETE'});
    if(r.status===401){doLogout();return;}
    var d=await r.json();
    if(!d.ok){
      alert('删除失败: '+(d.error||'未知错误'));
      btn.disabled=false;btn.textContent=oldText;
      return;
    }
    await skillLoad();
  }catch(e){
    alert('删除失败: '+e.message);
    btn.disabled=false;btn.textContent=oldText;
  }
}

// ── 聊天 ──
var _pendingFile=null;  // 待发送的图片/视频 {path,kind,url,name}

function chatEmptyHTML(){
  return '<div class="chat-empty"><div class="chat-empty-icon"><svg viewBox="0 0 24 24"><path d="M20 2H4c-1.1 0-2 .9-2 2v18l4-4h14c1.1 0 2-.9 2-2V4c0-1.1-.9-2-2-2z"/></svg></div><div style="font-size:1rem;font-weight:600;color:var(--soft)">你好</div><div style="font-size:.8rem;color:var(--muted)">有什么我可以帮你的？</div></div>';
}

function onImgSelect(input){
  if(!input.files||!input.files[0])return;
  var file=input.files[0];
  var isVideo=(file.type||'').indexOf('video/')===0;
  var limit=isVideo?40*1024*1024:10*1024*1024;
  if(file.size>limit){alert(isVideo?'视频不能超过 40MB':'图片不能超过 10MB');input.value='';return;}
  var reader=new FileReader();
  reader.onload=function(e){
    if(isVideo){
      document.getElementById('imgThumb').src='';
      document.getElementById('imgPreview').style.display='inline-block';
    }else{
      document.getElementById('imgThumb').src=e.target.result;
      document.getElementById('imgPreview').style.display='inline-block';
    }
    // base64 上传（不依赖 multipart）
    fetch('/api/upload_image',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({data:e.target.result,filename:file.name})
    }).then(function(r){return r.json();}).then(function(d){
      if(d.ok){
        _pendingFile={path:d.file_path||d.image_path,kind:d.file_kind||'image',
                      url:d.file_url||d.image_url||'',name:file.name};
      }
      else{clearImgPreview();alert('上传失败: '+(d.error||''));}
    }).catch(function(){clearImgPreview();alert('上传失败');});
  };
  reader.readAsDataURL(file);
  input.value='';
}

function clearImgPreview(){
  document.getElementById('imgPreview').style.display='none';
  document.getElementById('imgThumb').src='';
  _pendingFile=null;
}

async function send(){
  var inp=document.getElementById('inp');
  var msg=inp.value.trim();
  var file=_pendingFile;
  if(!msg&&!file)return;
  clearEmpty();
  // 显示用户消息（含图片/视频）
  if(file&&file.kind==='image'){
    addRow('me',msg||'[图片]',file.url);
  }else if(file&&file.kind==='video'){
    addRow('me',msg||'[视频]');
  }else{
    addRow('me',msg);
  }
  inp.value='';rsz(inp);clearImgPreview();
  var t=addTyping();
  document.getElementById('sendBtn').disabled=true;
  try{
    var body={message:msg};
    if(file){
      body.file_path=file.path;
      body.file_kind=file.kind;
      if(file.kind==='image'&&file.url)body.image=file.url;
      if(file.kind==='video'&&!msg)body.message='请描述这个视频的内容';
    }
    var r=await fetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    t.remove();
    if(r.status===401){doLogout();return;}
    var d=await r.json();
    // 解析回复中的图片标记 [img:xxx]
    addRow('agi',d.reply||'…');
  }catch(e){t.remove();addRow('agi','⚠️ 网络错误');}
  finally{document.getElementById('sendBtn').disabled=false;}
}

function addRow(who,text,imgUrl){
  var box=document.getElementById('msgs');
  var now=new Date().toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'});
  var el=document.createElement('div');el.className='chat-row '+who;
  var bubble=esc(text);
  // 渲染 [img:/images/xxx] 标记为图片
  bubble=bubble.replace(/\[img:(https?:\/\/[^\s\]]+|[\/\w\-\.]+)\]/g,function(m,url){
    return '<img class="chat-img" src="'+url+'" onclick="window.open(this.src)" loading="lazy">';
  });
  // 渲染 [video:文件名:显示名] 标记为可播放视频
  bubble=bubble.replace(/\[video:(.*?):(.*?)\]/g,function(m,path,name){
    var vsrc='/api/download/'+encodeURIComponent(path);
    return '<video class="chat-video" src="'+vsrc+'" controls preload="metadata" style="max-width:100%;border-radius:8px;display:block;margin:6px 0;"></video>'+
           '<a class="download-link" href="'+vsrc+'" download>🎬 下载 '+esc(name)+'</a>';
  });
  // 渲染 [download:文件名:显示名] 标记为下载链接
  bubble=bubble.replace(/\[download:(.*?):(.*?)\]/g,function(m,path,name){
    return '<a class="download-link" href="/api/download/'+encodeURIComponent(path)+'" download>📎 下载 '+esc(name)+'</a>';
  });
  // 附加图片（用户发送的）
  if(imgUrl){
    bubble+='<img class="chat-img" src="'+imgUrl+'" onclick="window.open(this.src)" loading="lazy">';
  }
  el.innerHTML='<div class="chat-label">'+(who==='me'?'你':'agent')+'  '+now+'</div><div class="chat-bubble">'+bubble+'</div>';
  box.appendChild(el);box.scrollTop=box.scrollHeight;
}
function addTyping(){
  var box=document.getElementById('msgs');
  var el=document.createElement('div');el.className='chat-row agi';
  el.innerHTML='<div class="chat-label">agent</div><div class="chat-bubble"><div class="typing"><span></span><span></span><span></span></div></div>';
  box.appendChild(el);box.scrollTop=box.scrollHeight;return el;
}
function clearEmpty(){var e=document.querySelector('.chat-empty');if(e)e.remove();}
function esc(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function rsz(el){el.style.height='auto';el.style.height=Math.min(el.scrollHeight,130)+'px';}
function onKey(e){if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();send();}}
document.getElementById('pp').addEventListener('keydown',function(e){if(e.key==='Enter')doLogin();});
document.getElementById('regPp').addEventListener('keydown',function(e){if(e.key==='Enter')doRegister();});

// ── 设置页 ──
async function loadSettings(){
  try{
    var r=await fetch('/api/config');
    if(!r.ok)return;
    var cfg=await r.json();
    // LLM
    var sel=document.getElementById('cfg-provider');
    sel.innerHTML='';
    for(var k in PROVIDERS.llm){
      var opt=document.createElement('option');
      opt.value=k;opt.textContent=PROVIDERS.llm[k].name;
      sel.appendChild(opt);
    }
    sel.value=cfg.api_provider||'deepseek';
    // 按厂家分别记住 Key：切换时自动带出，不用重新输入
    var apiKeys=window.apiKeys=cfg.api_keys||{};
    if(!apiKeys[sel.value] && cfg.api_key){apiKeys[sel.value]=cfg.api_key;}
    document.getElementById('cfg-model').value=cfg.llm_model||'';
    document.getElementById('cfg-apikey').value=apiKeys[sel.value]||'';
    var prevProvider=sel.value;
    var customModel=cfg.custom_model||'';
    var defaultModel=cfg.llm_model||'';
    sel.onchange=function(){
      var inp=document.getElementById('cfg-apikey');
      apiKeys[prevProvider]=inp.value.trim();
      prevProvider=sel.value;
      inp.value=apiKeys[prevProvider]||'';
      var isOllama=sel.value==='ollama', isCustom=sel.value==='custom';
      document.getElementById('ollama-fields').style.display=isOllama?'block':'none';
      document.getElementById('custom-fields').style.display=isCustom?'block':'none';
      document.getElementById('cfg-model').value=isCustom?(customModel||''):(defaultModel||'');
      inp.disabled=isOllama;
      inp.placeholder=isCustom?'本地一般留空，网关需要时再填':(isOllama?'Ollama 无需 Key':'sk-...');
    };
    // Ollama
    document.getElementById('cfg-ollama-url').value=cfg.ollama_url||'http://localhost:11434';
    document.getElementById('cfg-ollama-model').value=cfg.ollama_model||'qwen3.8';
    // 自定义 OpenAI 兼容
    document.getElementById('cfg-custom-url').value=cfg.custom_url||'http://127.0.0.1:8080/v1';
    sel.onchange();
    // Vision
    var vsel=document.getElementById('cfg-vision-provider');
    vsel.innerHTML='<option value="">🔄 自动继承主 LLM</option>';
    for(var vk in PROVIDERS.vision){
      var vopt=document.createElement('option');
      vopt.value=vk;vopt.textContent=PROVIDERS.vision[vk].name;
      vsel.appendChild(vopt);
    }
    vsel.value=cfg.vision_provider||'';
    document.getElementById('cfg-vision-model').value=cfg.vision_model||'';
    document.getElementById('cfg-vision-apikey').value=cfg.vision_api_key||'';
    document.getElementById('cfg-vision-url').value=cfg.vision_base_url||'';
    // Image：图片生成模型
    var IMG_OPTS={'cogview-3-flash':'智谱 CogView-3-Flash（免费）','cogview-4':'智谱 CogView-4（付费）','pollinations':'Pollinations（免费，无需 Key）','gpt-image-1':'OpenAI gpt-image-1','dall-e-3':'OpenAI DALL·E 3','wanx':'阿里通义万相','seedream':'火山豆包 Seedream','flux':'硅基流动 FLUX','openai_compat':'OpenAI 兼容接口'};
    var imsel=document.getElementById('cfg-image-model');imsel.innerHTML='';
    for(var mk in IMG_OPTS){var mo=document.createElement('option');mo.value=mk;mo.textContent=IMG_OPTS[mk];imsel.appendChild(mo);}
    imsel.value=cfg.image_model||'cogview-3-flash';
    document.getElementById('cfg-image-apikey').value=cfg.image_api_key||'';
    document.getElementById('cfg-image-url').value=cfg.image_base_url||'';
    // Video：视频生成模型
    var VID_OPTS={'cogvideox-flash':'智谱 CogVideoX-Flash（免费）','cogvideox-3':'智谱 CogVideoX-3（付费）','minimax':'MiniMax 海螺','kling':'可灵 Kling','runway':'Runway Gen-4','luma':'Luma Dream Machine','wanx':'阿里通义万相','openai_compat':'OpenAI 兼容接口'};
    var vdsel=document.getElementById('cfg-video-model');vdsel.innerHTML='';
    for(var vk2 in VID_OPTS){var vo=document.createElement('option');vo.value=vk2;vo.textContent=VID_OPTS[vk2];vdsel.appendChild(vo);}
    vdsel.value=cfg.video_model||'cogvideox-flash';
    document.getElementById('cfg-video-apikey').value=cfg.video_api_key||'';
    document.getElementById('cfg-video-url').value=cfg.video_base_url||'';
    // Qoder CLI
    document.getElementById('cfg-qoder-path').value=cfg.qoder_cli_path||'qoder';
    document.getElementById('cfg-qoder-token').value=cfg.qoder_token||'';
    document.getElementById('cfg-qoder-repo').value=cfg.qoder_default_repo||'';
    document.getElementById('cfg-qoder-mode').value=cfg.qoder_permission_mode||'auto';
    document.getElementById('cfg-qoder-model').value=cfg.qoder_model||'';
    document.getElementById('cfg-qoder-timeout').value=cfg.qoder_timeout||900;
    document.getElementById('cfg-qoder-maxturns').value=cfg.qoder_max_turns||20;
    // 高风险工具授权等级
    document.getElementById('cfg-tool-perm').value=cfg.tool_permission_level||'smart';
    // QQ 聊天
    document.getElementById('cfg-qq-thinking').checked=cfg.qq_show_thinking!==false;
    document.getElementById('cfg-qq-enable').checked=cfg.qq_enable===true;
    document.getElementById('cfg-qq-ws').value=cfg.qq_ws_url||'ws://127.0.0.1:3001';
    document.getElementById('cfg-qq-token').value=cfg.qq_access_token||'';
    document.getElementById('cfg-qq-uids').value=cfg.qq_allowed_uids||'';
    document.getElementById('cfg-qq-groups').value=cfg.qq_group_whitelist||'';
    document.getElementById('cfg-qqoff-enable').checked=cfg.qq_official_enable===true;
    document.getElementById('cfg-qqoff-appid').value=cfg.qq_official_appid||'';
    document.getElementById('cfg-qqoff-secret').value=cfg.qq_official_secret||'';
    document.getElementById('cfg-qqoff-sandbox').checked=cfg.qq_official_sandbox===true;
    document.getElementById('cfg-ds-search-enable').checked=cfg.deepseek_search_enabled!==false;
    document.getElementById('cfg-ds-search-key').value=cfg.deepseek_search_api_key||'';
    document.getElementById('cfg-qq-len').value=cfg.qq_reply_length||'normal';
    document.getElementById('cfg-qq-split').checked=cfg.qq_split_long!==false;
    document.getElementById('cfg-qq-voice').checked=cfg.qq_voice_enable===true;
    var qve=document.getElementById('cfg-qq-voice-emotion');
    qve.value=Math.round((cfg.qq_voice_emotion!==undefined?cfg.qq_voice_emotion:0.7)*100);
    document.getElementById('qq-voice-emotion-val').textContent=qve.value+'%';
    qve.oninput=function(){document.getElementById('qq-voice-emotion-val').textContent=qve.value+'%';};
    document.getElementById('cfg-qq-voice-cooldown').value=cfg.qq_voice_cooldown!==undefined?cfg.qq_voice_cooldown:600;
    document.getElementById('cfg-qq-voice-group').checked=cfg.qq_voice_group===true;
    // TTS
    document.getElementById('cfg-tts-enable').checked=cfg.tts_enabled||false;
    document.getElementById('cfg-tts-provider').value=cfg.tts_provider||'edge';
    var tprod=document.getElementById('cfg-tts-provider');
    function ttsChange(){
      var v=tprod.value;
      document.getElementById('tts-edge').style.display=v==='edge'?'block':'none';
      document.getElementById('tts-mimo').style.display=v==='mimo'?'block':'none';
    }
    tprod.onchange=ttsChange;ttsChange();
    var vsel2=document.getElementById('cfg-tts-voice');
    vsel2.innerHTML='';
    PROVIDERS.tts.forEach(function(v){var o=document.createElement('option');o.value=v.id;o.textContent=v.name;vsel2.appendChild(o);});
    vsel2.value=cfg.tts_voice||'zh-CN-XiaoxiaoNeural';
    var mmsel=document.getElementById('cfg-tts-mimo-model');mmsel.innerHTML='';
    (PROVIDERS.tts_mimo_models||[]).forEach(function(v){var o=document.createElement('option');o.value=v.id;o.textContent=v.name;mmsel.appendChild(o);});
    mmsel.value=cfg.tts_mimo_model||'mimo-v2.5-tts';
    var mvsel=document.getElementById('cfg-tts-mimo-voice');mvsel.innerHTML='';
    (PROVIDERS.tts_mimo_voices||[]).forEach(function(v){var o=document.createElement('option');o.value=v.id;o.textContent=v.name;mvsel.appendChild(o);});
    mvsel.value=cfg.tts_mimo_voice||'冰糖';
    document.getElementById('cfg-tts-mimo-style').value=cfg.tts_mimo_style||'';
    document.getElementById('cfg-tts-mimo-sing').checked=cfg.tts_mimo_sing===true;
    document.getElementById('cfg-tts-mimo-key').value=cfg.tts_mimo_api_key||'';
    document.getElementById('cfg-tts-mimo-sample').value=cfg.tts_mimo_sample||'';
    var tr=document.getElementById('cfg-tts-rate');tr.value=cfg.tts_rate||0;
    document.getElementById('tts-rate-val').textContent=(parseInt(cfg.tts_rate||0)>0?'+':'')+parseInt(cfg.tts_rate||0)+'%';
    tr.oninput=function(){document.getElementById('tts-rate-val').textContent=(tr.value>0?'+':'')+tr.value+'%';};
    // STT
    document.getElementById('cfg-stt-provider').value=cfg.stt_provider||'mimo';
    document.getElementById('cfg-stt-mimo-model').value=cfg.stt_mimo_model||'mimo-v2.6-flash';
    document.getElementById('cfg-stt-mimo-key').value=cfg.stt_mimo_api_key||'';
    document.getElementById('cfg-xf-appid').value=cfg.xunfei_app_id||'';
    document.getElementById('cfg-xf-key').value=cfg.xunfei_api_key||'';
    document.getElementById('cfg-xf-secret').value=cfg.xunfei_api_secret||'';
    document.getElementById('cfg-whisper-model').value=cfg.whisper_model||'base';
    var sp=document.getElementById('cfg-stt-provider');
    function sttChange(){
      var v=sp.value;
      document.getElementById('stt-mimo').style.display=v==='mimo'?'block':'none';
      document.getElementById('stt-xunfei').style.display=v==='xunfei'?'block':'none';
      document.getElementById('stt-whisper').style.display=(v==='whisper_local'||v==='faster_whisper')?'block':'none';
    }
    sp.onchange=sttChange;sttChange();
    // Thinking
    document.getElementById('cfg-think-mode').value=cfg.thinking_mode||'auto';
    document.getElementById('cfg-think-effort').value=cfg.thinking_effort||'high';
    document.getElementById('cfg-think-budget').value=cfg.thinking_budget||8000;
    // 记忆联想
    document.getElementById('cfg-assoc-enable').checked=cfg.assoc_enable!==false;
    document.getElementById('cfg-assoc-temp').value=cfg.assoc_temp||0.15;
    document.getElementById('cfg-assoc-k').value=cfg.assoc_k||3;
    // 实时语音（豆包 Seeduplex）
    var _rv=cfg.realtime_voice||{};
    document.getElementById('cfg-rv-apikey').value=_rv.api_key||'';
    document.getElementById('cfg-rv-voice').value=_rv.voice||'zh_female_vv_uranus_bigtts';
    document.getElementById('cfg-rv-ring').value=(_rv.ring_seconds!==undefined?_rv.ring_seconds:2);
    document.getElementById('cfg-rv-greeting').value=(_rv.greeting!==undefined?_rv.greeting:'喂，我在。');
    document.getElementById('cfg-rv-rounds').value=(_rv.preload_rounds!==undefined?_rv.preload_rounds:20);
    document.getElementById('cfg-rv-model').value=_rv.model||'1.2.6.1';
    document.getElementById('cfg-rv-memory').checked=_rv.memory_enabled!==false;
    document.getElementById('cfg-rv-music').checked=_rv.enable_music!==false;
    // 快速语音（级联流式）
    var _fv=cfg.fast_voice||{};
    document.getElementById('cfg-fv-vad').value=(_fv.vad_threshold!==undefined?_fv.vad_threshold:350);
    document.getElementById('cfg-fv-silence').value=(_fv.silence_seconds!==undefined?_fv.silence_seconds:0.5);
    document.getElementById('cfg-fv-minspeech').value=(_fv.min_speech_seconds!==undefined?_fv.min_speech_seconds:0.25);
    document.getElementById('cfg-fv-filler').value=(_fv.filler!==undefined?_fv.filler:'嗯');
    document.getElementById('cfg-fv-greeting').value=(_fv.greeting!==undefined?_fv.greeting:'');
    document.getElementById('cfg-fv-rounds').value=(_fv.preload_rounds!==undefined?_fv.preload_rounds:10);
    document.getElementById('cfg-fv-memory').checked=_fv.memory_enabled!==false;
    document.getElementById('cfg-fv-interrupt').checked=_fv.interrupt!==false;
  }catch(e){console.error('loadSettings',e);}
}

async function testRealtimeKey(){
  var btn=document.getElementById('rv-test-btn');
  var msg=document.getElementById('rv-test-msg');
  var key=document.getElementById('cfg-rv-apikey').value.trim();
  if(!key){msg.textContent='请先填写 API Key';msg.style.color='var(--danger)';return;}
  btn.disabled=true;btn.textContent='测试中…';
  msg.textContent='正在连接火山语音服务…';msg.style.color='var(--dim)';
  try{
    var r=await fetch('/api/realtime/test',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({
        api_key:key,
        model:document.getElementById('cfg-rv-model').value.trim(),
        voice:document.getElementById('cfg-rv-voice').value.trim()
      })
    });
    var d=await r.json();
    msg.textContent=(d.ok?'✅ ':'❌ ')+(d.message||'');
    msg.style.color=d.ok?'var(--ok)':'var(--danger)';
  }catch(e){
    msg.textContent='❌ 请求失败：'+e;msg.style.color='var(--danger)';
  }
  btn.disabled=false;btn.textContent='🔌 测试连接';
}

async function saveSettings(){
  var msg=document.getElementById('settings-msg');
  msg.textContent='';msg.style.color='var(--dim)';
  try{
    var r=await fetch('/api/config');var cfg=await r.json();
  }catch(e){cfg={};}
  var _prov=document.getElementById('cfg-provider').value;
  var _keys=window.apiKeys||{};
  _keys[_prov]=document.getElementById('cfg-apikey').value.trim();
  cfg.api_keys=_keys;
  cfg.api_provider=_prov;
  cfg.llm_model=document.getElementById('cfg-model').value.trim();
  cfg.api_key=_keys[_prov];
  cfg.ollama_url=document.getElementById('cfg-ollama-url').value.trim();
  cfg.ollama_model=document.getElementById('cfg-ollama-model').value.trim();
  cfg.custom_url=document.getElementById('cfg-custom-url').value.trim();
  if(_prov==='custom'){cfg.custom_model=cfg.llm_model;}
  cfg.vision_provider=document.getElementById('cfg-vision-provider').value;
  cfg.vision_model=document.getElementById('cfg-vision-model').value.trim();
  cfg.vision_api_key=document.getElementById('cfg-vision-apikey').value.trim();
  cfg.vision_base_url=document.getElementById('cfg-vision-url').value.trim();
  cfg.image_model=document.getElementById('cfg-image-model').value;
  cfg.image_api_key=document.getElementById('cfg-image-apikey').value.trim();
  cfg.image_base_url=document.getElementById('cfg-image-url').value.trim();
  cfg.video_model=document.getElementById('cfg-video-model').value;
  cfg.video_api_key=document.getElementById('cfg-video-apikey').value.trim();
  cfg.video_base_url=document.getElementById('cfg-video-url').value.trim();
  cfg.qoder_cli_path=document.getElementById('cfg-qoder-path').value.trim()||'qoder';
  cfg.qoder_token=document.getElementById('cfg-qoder-token').value.trim();
  cfg.qoder_default_repo=document.getElementById('cfg-qoder-repo').value.trim();
  cfg.qoder_permission_mode=document.getElementById('cfg-qoder-mode').value;
  cfg.qoder_model=document.getElementById('cfg-qoder-model').value.trim();
  cfg.qoder_timeout=parseInt(document.getElementById('cfg-qoder-timeout').value)||900;
  cfg.qoder_max_turns=parseInt(document.getElementById('cfg-qoder-maxturns').value)||20;
  cfg.tool_permission_level=document.getElementById('cfg-tool-perm').value||'smart';
  cfg.qq_show_thinking=document.getElementById('cfg-qq-thinking').checked;
  cfg.qq_enable=document.getElementById('cfg-qq-enable').checked;
  cfg.qq_ws_url=document.getElementById('cfg-qq-ws').value.trim()||'ws://127.0.0.1:3001';
  cfg.qq_access_token=document.getElementById('cfg-qq-token').value.trim();
  cfg.qq_allowed_uids=document.getElementById('cfg-qq-uids').value.trim();
  cfg.qq_group_whitelist=document.getElementById('cfg-qq-groups').value.trim();
  cfg.qq_official_enable=document.getElementById('cfg-qqoff-enable').checked;
  cfg.qq_official_appid=document.getElementById('cfg-qqoff-appid').value.trim();
  cfg.qq_official_secret=document.getElementById('cfg-qqoff-secret').value.trim();
  cfg.qq_official_sandbox=document.getElementById('cfg-qqoff-sandbox').checked;
  cfg.deepseek_search_enabled=document.getElementById('cfg-ds-search-enable').checked;
  cfg.deepseek_search_api_key=document.getElementById('cfg-ds-search-key').value.trim();
  cfg.qq_reply_length=document.getElementById('cfg-qq-len').value;
  cfg.qq_split_long=document.getElementById('cfg-qq-split').checked;
  cfg.qq_voice_enable=document.getElementById('cfg-qq-voice').checked;
  cfg.qq_voice_emotion=parseInt(document.getElementById('cfg-qq-voice-emotion').value)/100;
  var _cd=parseInt(document.getElementById('cfg-qq-voice-cooldown').value);
  cfg.qq_voice_cooldown=isNaN(_cd)?600:_cd;
  cfg.qq_voice_group=document.getElementById('cfg-qq-voice-group').checked;
  cfg.tts_enabled=document.getElementById('cfg-tts-enable').checked;
  cfg.tts_provider=document.getElementById('cfg-tts-provider').value;
  cfg.tts_voice=document.getElementById('cfg-tts-voice').value;
  cfg.tts_rate=parseInt(document.getElementById('cfg-tts-rate').value);
  cfg.tts_mimo_model=document.getElementById('cfg-tts-mimo-model').value;
  cfg.tts_mimo_voice=document.getElementById('cfg-tts-mimo-voice').value;
  cfg.tts_mimo_style=document.getElementById('cfg-tts-mimo-style').value.trim();
  cfg.tts_mimo_sing=document.getElementById('cfg-tts-mimo-sing').checked;
  cfg.tts_mimo_api_key=document.getElementById('cfg-tts-mimo-key').value.trim();
  cfg.tts_mimo_sample=document.getElementById('cfg-tts-mimo-sample').value.trim();
  cfg.stt_provider=document.getElementById('cfg-stt-provider').value;
  cfg.stt_mimo_model=document.getElementById('cfg-stt-mimo-model').value.trim()||'mimo-v2.6-flash';
  cfg.stt_mimo_api_key=document.getElementById('cfg-stt-mimo-key').value.trim();
  cfg.xunfei_app_id=document.getElementById('cfg-xf-appid').value.trim();
  cfg.xunfei_api_key=document.getElementById('cfg-xf-key').value.trim();
  cfg.xunfei_api_secret=document.getElementById('cfg-xf-secret').value.trim();
  cfg.whisper_model=document.getElementById('cfg-whisper-model').value;
  cfg.thinking_mode=document.getElementById('cfg-think-mode').value;
  cfg.thinking_effort=document.getElementById('cfg-think-effort').value;
  cfg.thinking_budget=parseInt(document.getElementById('cfg-think-budget').value)||8000;
  cfg.assoc_enable=document.getElementById('cfg-assoc-enable').checked;
  cfg.assoc_temp=parseFloat(document.getElementById('cfg-assoc-temp').value)||0.15;
  cfg.assoc_k=parseInt(document.getElementById('cfg-assoc-k').value)||3;
  // 实时语音（豆包 Seeduplex）
  cfg.realtime_voice={
    api_key:document.getElementById('cfg-rv-apikey').value.trim(),
    voice:document.getElementById('cfg-rv-voice').value.trim()||'zh_female_vv_uranus_bigtts',
    ring_seconds:parseFloat(document.getElementById('cfg-rv-ring').value)||0,
    greeting:document.getElementById('cfg-rv-greeting').value,
    preload_rounds:Math.max(0,Math.min(20,parseInt(document.getElementById('cfg-rv-rounds').value)||0)),
    model:document.getElementById('cfg-rv-model').value.trim()||'1.2.6.1',
    memory_enabled:document.getElementById('cfg-rv-memory').checked,
    enable_music:document.getElementById('cfg-rv-music').checked
  };
  cfg.fast_voice={
    vad_threshold:parseFloat(document.getElementById('cfg-fv-vad').value)||350,
    silence_seconds:parseFloat(document.getElementById('cfg-fv-silence').value)||0.5,
    min_speech_seconds:parseFloat(document.getElementById('cfg-fv-minspeech').value)||0.25,
    filler:document.getElementById('cfg-fv-filler').value,
    greeting:document.getElementById('cfg-fv-greeting').value,
    preload_rounds:Math.max(0,Math.min(20,parseInt(document.getElementById('cfg-fv-rounds').value)||0)),
    memory_enabled:document.getElementById('cfg-fv-memory').checked,
    interrupt:document.getElementById('cfg-fv-interrupt').checked
  };
  try{
    var r=await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({config:cfg})});
    if(r.ok){msg.textContent='✅ 已保存，重启后生效';msg.style.color='var(--ok)';}
    else{msg.textContent='❌ 保存失败';msg.style.color='var(--danger)';}
  }catch(e){msg.textContent='❌ 网络错误';msg.style.color='var(--danger)';}
  setTimeout(function(){msg.textContent='';},3000);
}

// ── 主动学习页 ──
var _learnTimer=null, _learnCfg=null;

function _learnHourInit(){
  var s=document.getElementById('learn-hour');
  if(s.options.length)return;
  for(var h=0;h<24;h++){
    var o=document.createElement('option');
    o.value=h;o.textContent=(h<10?'0':'')+h+':00';
    s.appendChild(o);
  }
}

async function learnLoad(){
  _learnHourInit();
  try{
    var r=await fetch('/api/config');var cfg=await r.json();
    _learnCfg=cfg;
    document.getElementById('learn-topics').value=cfg.learn_topics||'AI人工智能\n科技新闻\n世界新闻';
    document.getElementById('learn-hour').value=String(cfg.learn_hour!==undefined?cfg.learn_hour:8);
    document.getElementById('learn-auto').checked=cfg.learn_enabled===true;
  }catch(e){}
  learnRefresh();
  if(!_learnTimer)_learnTimer=setInterval(learnRefresh,3000);
}

async function learnSave(){
  var msg=document.getElementById('learn-msg');
  try{
    var cfg=_learnCfg;
    if(!cfg){var r0=await fetch('/api/config');cfg=await r0.json();}
    cfg.learn_topics=document.getElementById('learn-topics').value;
    cfg.learn_hour=parseInt(document.getElementById('learn-hour').value)||0;
    cfg.learn_enabled=document.getElementById('learn-auto').checked;
    var r=await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({config:cfg})});
    if(r.ok){
      msg.textContent='✅ 已保存'+(cfg.learn_enabled?'（定时学习重启后生效）':'');
      msg.style.color='var(--ok)';
    }else{msg.textContent='❌ 保存失败';msg.style.color='var(--danger)';}
  }catch(e){msg.textContent='❌ 网络错误';msg.style.color='var(--danger)';}
  setTimeout(function(){msg.textContent='';},4000);
}

async function learnRun(){
  var topics=document.getElementById('learn-topics').value.split('\n')
    .map(function(s){return s.trim();}).filter(Boolean);
  var msg=document.getElementById('learn-msg');
  try{
    var r=await fetch('/api/learn/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({topics:topics})});
    var d=await r.json().catch(function(){return {};});
    if(r.ok){msg.textContent='🚀 已开始学习';msg.style.color='var(--ok)';}
    else{msg.textContent='❌ '+(d.detail||'启动失败');msg.style.color='var(--danger)';}
  }catch(e){msg.textContent='❌ 网络错误';msg.style.color='var(--danger)';}
  setTimeout(function(){msg.textContent='';},3000);
  learnRefresh();
}

async function learnRefresh(){
  try{
    var r=await fetch('/api/learn/status');
    if(!r.ok)return;
    var d=await r.json();
    var btn=document.getElementById('learn-run-btn');
    if(btn){btn.disabled=!!d.running;btn.textContent=d.running?'⏳ 学习中…':'🚀 立即学习';}
    var pre=document.getElementById('learn-log');
    if(pre){
      var lines=d.logs||[];
      pre.textContent=lines.length?lines.join('\n'):'尚未开始';
      pre.scrollTop=pre.scrollHeight;
    }
    var box=document.getElementById('learn-cogs');
    if(box){
      var kids=d.cognitions||[];
      if(!kids.length){
        box.innerHTML='<div class="hint" style="margin:0">暂无经历认知</div>';
      }else{
        box.innerHTML=kids.map(function(c){
          return '<div style="padding:.5rem 0;border-bottom:1px solid #21262d">'+
            '<div style="color:#c9d1d9;font-size:.8rem;line-height:1.55">'+_esc(c.content||'')+'</div>'+
            '<div style="color:#6e7681;font-size:.7rem;margin-top:.25rem">'+_esc(c.source||'')+
            (c.strength!==undefined?' · 强度 '+Number(c.strength).toFixed(2):'')+'</div></div>';
        }).join('');
      }
    }
  }catch(e){}
}

// ── 人格页 ──
function buildTraitSliders(){
  var c=document.getElementById('trait-container');
  c.innerHTML='';
  TRAITS.forEach(function(t){
    var d=document.createElement('div');d.className='trait-row';
    d.innerHTML='<div class="trait-header"><span class="trait-name">'+t.name+'</span><span class="trait-val" id="tv-'+t.key+'">5</span></div>'+
      '<input type="range" class="trait-slider" id="ts-'+t.key+'" min="0" max="10" value="5">'+
      '<div class="trait-labels"><span>'+t.left+'</span><span>'+t.right+'</span></div>'+
      '<div class="trait-desc">'+t.desc+'</div>';
    c.appendChild(d);
    var s=document.getElementById('ts-'+t.key);
    var v=document.getElementById('tv-'+t.key);
    s.oninput=function(){v.textContent=s.value;};
  });
}

async function loadPersonality(){
  buildTraitSliders();
  try{
    var r=await fetch('/api/personality');if(!r.ok)return;
    var p=await r.json();
    document.getElementById('p-name').value=p.name||'';
    document.getElementById('p-age').value=p.age||28;
    document.getElementById('p-gender').value=p.gender||'未设定';
    document.getElementById('p-core-belief').value=p.core_belief||'';
    document.getElementById('p-speech').value=p.speech_style||'';
    document.getElementById('p-worldview').value=p.worldview||'';
    document.getElementById('p-interests').value=(p.interests||[]).join(', ');
    document.getElementById('p-values').value=(p.values||[]).join(', ');
    document.getElementById('p-taboos').value=(p.taboos||[]).join(', ');
    document.getElementById('p-avatar').value=p.avatar_prompt||'';
    var traits=p.traits||{};
    TRAITS.forEach(function(t){
      var s=document.getElementById('ts-'+t.key);
      var v=document.getElementById('tv-'+t.key);
      var val=traits[t.key]||5;s.value=val;v.textContent=val;
    });
  }catch(e){console.error('loadPersonality',e);}
}

function collectPersonality(){
  function pl(s){return s.split(',').map(function(x){return x.trim();}).filter(Boolean);}
  var data={
    name:document.getElementById('p-name').value.trim()||'未命名',
    age:parseInt(document.getElementById('p-age').value)||28,
    gender:document.getElementById('p-gender').value,
    core_belief:document.getElementById('p-core-belief').value.trim(),
    speech_style:document.getElementById('p-speech').value.trim()||'自然、直接',
    worldview:document.getElementById('p-worldview').value.trim(),
    interests:pl(document.getElementById('p-interests').value),
    values:pl(document.getElementById('p-values').value),
    taboos:pl(document.getElementById('p-taboos').value),
    sensitivities:[],key_experiences:[],
    avatar_prompt:document.getElementById('p-avatar').value.trim(),
    traits:{}
  };
  TRAITS.forEach(function(t){
    data.traits[t.key]=parseInt(document.getElementById('ts-'+t.key).value);
  });
  return data;
}

async function generateAvatar(){
  var btn=document.getElementById('btn-gen-avatar');
  var hint=document.getElementById('avatar-hint');
  btn.disabled=true;hint.textContent='⏳ AI 正在生成人物形象…';hint.style.color='var(--accent)';
  try{
    var r=await fetch('/api/personality/avatar',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({personality:collectPersonality()})});
    var d=await r.json();
    if(r.ok && d.avatar_prompt){
      document.getElementById('p-avatar').value=d.avatar_prompt;
      hint.textContent='✅ 已生成，可手动修改';hint.style.color='var(--ok)';
    }else{
      hint.textContent='❌ '+(d.detail||'生成失败');hint.style.color='var(--danger)';
    }
  }catch(e){
    hint.textContent='❌ 网络错误';hint.style.color='var(--danger)';
  }
  btn.disabled=false;
}

async function savePersonality(){
  var msg=document.getElementById('personality-msg');msg.textContent='';
  var data=collectPersonality();
  try{
    var r=await fetch('/api/personality',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({personality:data})});
    if(r.ok){
      var d=await r.json();
      if(typeof d.avatar_prompt==='string'&&d.avatar_prompt){
        document.getElementById('p-avatar').value=d.avatar_prompt;
      }
      msg.textContent='✅ 已保存，下次对话生效';msg.style.color='var(--ok)';
    }
    else{msg.textContent='❌ 保存失败';msg.style.color='var(--danger)';}
  }catch(e){msg.textContent='❌ 网络错误';msg.style.color='var(--danger)';}
  setTimeout(function(){msg.textContent='';},3000);
}

// ── 硬件页 ──
var hwDevices={};
function addDeviceRow(name,entity){
  var c=document.getElementById('ha-devices');
  var row=document.createElement('div');row.className='hw-device-row';
  var i1=document.createElement('input');i1.className='input';i1.type='text';i1.placeholder='设备名';i1.value=name||'';
  var i2=document.createElement('input');i2.className='input';i2.type='text';i2.placeholder='entity_id';i2.value=entity||'';
  var btn=document.createElement('button');btn.className='btn btn-outline btn-sm';btn.textContent='✕';btn.onclick=function(){row.remove();};
  row.appendChild(i1);row.appendChild(i2);row.appendChild(btn);
  c.appendChild(row);
}

async function loadHardware(){
  try{
    var r=await fetch('/api/hardware');if(!r.ok)return;
    var ha=await r.json();
    document.getElementById('ha-url').value=ha.base_url||'';
    document.getElementById('ha-token').value=ha.token||'';
    document.getElementById('ha-rtsp').value=ha.rtsp_url||'';
    document.getElementById('ha-audio-src').value=ha.audio_source||'mic';
    document.getElementById('ha-wyoming-port').value=ha.wyoming_port||10600;
    document.getElementById('ha-phone-url').value=ha.phone_url||'';
    document.getElementById('ha-amap-key').value=ha.amap_key||'';
    document.getElementById('ha-wecom-bot-id').value=ha.wecom_bot_id||ha.bot_id||'';
    document.getElementById('ha-wecom-bot-secret').value=ha.wecom_bot_secret||ha.bot_secret||'';
    document.getElementById('ha-wecom-voice').checked=ha.wecom_voice_enable===true;
    document.getElementById('ha-wecom-voice-emotion').value=(ha.wecom_voice_emotion!==undefined?ha.wecom_voice_emotion:0.8);
    document.getElementById('ha-wake-words').value=(ha.wake_words||[]).join(', ');
    // 设备列表
    document.getElementById('ha-devices').innerHTML='';
    var devs=ha.devices||{};
    for(var dn in devs){addDeviceRow(dn,devs[dn]);}
  }catch(e){console.error('loadHardware',e);}
}

async function saveHardware(){
  var msg=document.getElementById('hardware-msg');msg.textContent='';
  var ha={
    base_url:document.getElementById('ha-url').value.trim(),
    token:document.getElementById('ha-token').value.trim(),
    rtsp_url:document.getElementById('ha-rtsp').value.trim(),
    audio_source:document.getElementById('ha-audio-src').value,
    wyoming_port:parseInt(document.getElementById('ha-wyoming-port').value)||10600,
    phone_url:document.getElementById('ha-phone-url').value.trim(),
    amap_key:document.getElementById('ha-amap-key').value.trim(),
    wecom_bot_id:document.getElementById('ha-wecom-bot-id').value.trim(),
    wecom_bot_secret:document.getElementById('ha-wecom-bot-secret').value.trim(),
    wecom_voice_enable:document.getElementById('ha-wecom-voice').checked,
    wecom_voice_emotion:parseFloat(document.getElementById('ha-wecom-voice-emotion').value)||0.8,
    wake_words:document.getElementById('ha-wake-words').value.split(',').map(function(x){return x.trim();}).filter(Boolean),
    devices:{}
  };
  document.querySelectorAll('#ha-devices .hw-device-row').forEach(function(row){
    var n=row.children[0].value.trim();var e=row.children[1].value.trim();
    if(n&&e)ha.devices[n]=e;
  });
  try{
    var r=await fetch('/api/hardware',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({hardware:ha})});
    if(r.ok){msg.textContent='✅ 已保存';msg.style.color='var(--ok)';}
    else{msg.textContent='❌ 保存失败';msg.style.color='var(--danger)';}
  }catch(e){msg.textContent='❌ 网络错误';msg.style.color='var(--danger)';}
  setTimeout(function(){msg.textContent='';},3000);
}

// ── HA 设备扫描 ──
async function scanHaDevices(){
  var box=document.getElementById('ha-scan-box');
  var btn=document.getElementById('ha-scan-btn');
  box.style.display='block';
  box.innerHTML='<div class="hint">正在扫描 HA 设备…</div>';
  btn.disabled=true;btn.textContent='⏳ 扫描中…';
  try{
    var r=await fetch('/api/ha/scan');
    var data=await r.json().catch(function(){return {};});
    if(!r.ok){
      box.innerHTML='';
      var e=document.createElement('div');e.className='hint';e.style.color='var(--danger)';
      e.textContent='❌ '+(data.detail||('扫描失败 HTTP '+r.status));box.appendChild(e);return;
    }
    renderHaScan(data);
  }catch(e){
    box.innerHTML='';
    var n=document.createElement('div');n.className='hint';n.style.color='var(--danger)';
    n.textContent='❌ 网络错误：'+e.message;box.appendChild(n);
  }finally{
    btn.disabled=false;btn.textContent='🔍 扫描 HA 设备';
  }
}

function renderHaScan(data){
  var box=document.getElementById('ha-scan-box');
  box.innerHTML='';
  var devices=data.devices||[];
  if(!devices.length){
    var empty=document.createElement('div');empty.className='hint';
    empty.textContent='没有扫描到可控设备，请确认 HA 已启动、地址和令牌正确。';
    box.appendChild(empty);return;
  }
  var known=data.known||{};        // 别名 -> entity_id
  var aliasOf={};                  // entity_id -> 已用别名
  for(var a in known){aliasOf[known[a]]=a;}
  var mapped={};(data.mapped||[]).forEach(function(x){mapped[x]=true;});
  var nameCount={};devices.forEach(function(d){nameCount[d.name||d.id]=(nameCount[d.name||d.id]||0)+1;});

  var head=document.createElement('div');head.className='hint';
  head.textContent='共 '+devices.length+' 个可控设备，已勾选的是还没加映射的：';
  box.appendChild(head);

  var list=document.createElement('div');list.id='ha-scan-list';
  list.style.maxHeight='260px';list.style.overflowY='auto';list.style.marginTop='.4rem';
  devices.forEach(function(d,idx){
    var entity=d.id||('dev'+idx);
    var row=document.createElement('label');
    row.className='hw-device-row';row.style.cursor='pointer';
    var cb=document.createElement('input');cb.type='checkbox';cb.className='ha-scan-cb';
    cb.dataset.entity=entity;
    cb.dataset.name=aliasOf[entity]||d.name||entity;
    cb.checked=!mapped[entity];
    var info=document.createElement('div');info.style.flex='1';info.style.minWidth='0';
    var t=document.createElement('div');t.style.fontSize='.9rem';
    t.textContent=(d.name||entity)+(nameCount[d.name||entity]>1?'（重名，建议改别名）':'');
    var sub=document.createElement('div');sub.className='hint';sub.style.margin='0';
    sub.textContent=entity+' · '+(d.state||'unknown')+(aliasOf[entity]?' · 已映射为“'+aliasOf[entity]+'”':'');
    info.appendChild(t);info.appendChild(sub);
    row.appendChild(cb);row.appendChild(info);
    list.appendChild(row);
  });
  box.appendChild(list);

  var bar=document.createElement('div');
  bar.style.cssText='display:flex;gap:.6rem;flex-wrap:wrap;margin-top:.6rem';
  var ok=document.createElement('button');ok.className='btn btn-sm';ok.textContent='加入选中设备';
  ok.onclick=addScannedDevices;
  var all=document.createElement('button');all.className='btn btn-outline btn-sm';all.textContent='全选/全不选';
  all.onclick=function(){document.querySelectorAll('#ha-scan-list .ha-scan-cb').forEach(function(c){c.checked=!c.checked;});};
  var close=document.createElement('button');close.className='btn btn-outline btn-sm';close.textContent='关闭';
  close.onclick=hideHaScan;
  bar.appendChild(ok);bar.appendChild(all);bar.appendChild(close);
  box.appendChild(bar);
}

function hideHaScan(){
  var box=document.getElementById('ha-scan-box');
  if(!box)return;
  box.style.display='none';box.innerHTML='';
}

function addScannedDevices(){
  var existing={},existingNames={};
  document.querySelectorAll('#ha-devices .hw-device-row').forEach(function(row){
    var n=(row.children[0].value||'').trim();
    var e=(row.children[1].value||'').trim();
    if(e)existing[e]=true;
    if(n)existingNames[n]=true;
  });
  var cbs=document.querySelectorAll('#ha-scan-list .ha-scan-cb');
  var nameCount={};
  cbs.forEach(function(cb){if(cb.checked)nameCount[cb.dataset.name]=(nameCount[cb.dataset.name]||0)+1;});
  var added=0,skipped=0;
  cbs.forEach(function(cb){
    if(!cb.checked)return;
    var entity=cb.dataset.entity;
    if(existing[entity]){skipped++;return;}
    var name=cb.dataset.name||entity;
    // 同批重名或与现有设备名冲突：用 entity_id 的对象名区分，避免保存时互相覆盖
    if((nameCount[name]||0)>1 || existingNames[name]){
      name=name+' ('+(entity.split('.')[1]||entity)+')';
    }
    addDeviceRow(name,entity);
    existing[entity]=true;existingNames[name]=true;added++;
  });
  var msg=document.getElementById('hardware-msg');
  if(msg){
    msg.textContent=added
      ? ('✅ 已添加 '+added+' 个设备'+(skipped?('，跳过 '+skipped+' 个已存在的'):'')+'，记得点“保存硬件配置”')
      : ('没有新增设备'+(skipped?('，'+skipped+' 个已存在'):''));
    msg.style.color=added?'var(--ok)':'var(--danger)';
    setTimeout(function(){msg.textContent='';},4000);
  }
  if(added)hideHaScan();
}

// ── 清除记忆（三步确认） ────────────────────────────
var CLEAR_SCOPES = {
  'all':'🗑  清除全部记忆（包括关联网络）',
  'detail':'清除细节层记忆',
  'outline':'清除细纲层记忆',
  'summary':'清除大纲层记忆',
  'emotional':'清除情感模态记忆',
  'semantic':'清除语义模态记忆',
};

function showClearMemory(){
  document.getElementById('page-chat').classList.remove('active');
  document.getElementById('page-settings').classList.remove('active');
  document.getElementById('page-personality').classList.remove('active');
  document.getElementById('page-hardware').classList.add('active');
  // 第1步：选择范围
  var scope=prompt(
    '⚠️ 清除记忆不可撤销！\n\n第 1/3 步 — 选择清除范围：\n\n'
    +Object.entries(CLEAR_SCOPES).map(function(kv){return kv[0]+' = '+kv[1];}).join('\n')
    +'\n\n输入对应的 键名（默认为 all）：',
    'all'
  );
  if(scope===null)return;
  scope=scope.trim()||'all';
  if(!CLEAR_SCOPES[scope]){alert('❌ 无效的范围: '+scope);return;}
  // 第2步：输入确认文字
  var confirmWord='确认清除';
  var text=prompt(
    '第 2/3 步 — 确认操作\n\n即将执行：'+CLEAR_SCOPES[scope]+'\n\n请在下方输入「'+confirmWord+'」以继续：',
    ''
  );
  if(text===null)return;
  if(text.trim()!==confirmWord){alert('❌ 确认文字不匹配');return;}
  // 第3步：最终确认
  if(!confirm('🚨 第 3/3 步 — 最终确认\n\n即将清除：'+CLEAR_SCOPES[scope]+'\n\n此操作不可撤销！确定要继续吗？'))return;
  // 执行
  doClearMemory(scope);
}

async function doClearMemory(scope){
  try{
    var r=await fetch('/api/clear_memory',{
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({scope:scope})
    });
    var d=await r.json();
    if(d.ok){alert('✅ '+d.message);}
    else{alert('❌ 清除失败: '+(d.error||'未知错误'));}
  }catch(e){alert('❌ 网络错误: '+e.message);}
}

// ── 启动 ──
init();

// ── 高危工具确认弹窗 ──
var _sseEs = null;  // 当前 SSE 实例，防止重复连接
function startConfirmSSE(){
  if(typeof(EventSource)==='undefined')return;
  // 关闭旧连接，避免重复
  if(_sseEs){_sseEs.close();_sseEs=null;}
  var es=new EventSource('/api/confirm_stream');
  _sseEs=es;
  es.onmessage=function(e){
    try{
      var d=JSON.parse(e.data);
      if(d.type==='confirm_request')showConfirmDialog(d);
      else if(d.type==='input_request')showInputDialog(d);
    }catch(ex){}
  };
  es.onerror=function(){
    if(es!==_sseEs)return;  // 过期回调，忽略
    _sseEs=null;
    es.close();
    // 5秒后自动重连（不阻塞页面）
    setTimeout(startConfirmSSE,5000);
  };
}

function showConfirmDialog(d){
  var overlay=document.createElement('div');
  overlay.id='cfm_'+d.id;
  overlay.style.cssText='position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,.6);z-index:9999;display:flex;align-items:center;justify-content:center';
  var paramsStr=JSON.stringify(d.params, null, 2);
  if(paramsStr.length>300)paramsStr=paramsStr.substring(0,300)+'...';
  overlay.innerHTML='<div style="background:var(--paper);border:1px solid var(--rim);border-radius:14px;padding:24px;max-width:420px;width:90%;box-shadow:0 8px 32px rgba(0,0,0,.4)">'+
    '<div style="display:flex;align-items:center;gap:8px;margin-bottom:12px">'+
    '<div style="width:36px;height:36px;border-radius:10px;background:rgba(240,79,90,.15);display:flex;align-items:center;justify-content:center">'+
    '<svg viewBox="0 0 24 24" width="20" height="20"><path fill="var(--danger)" d="M1 21h22L12 2 1 21zm12-3h-2v-2h2v2zm0-4h-2v-4h2v4z"/></svg></div>'+
    '<div style="font-weight:600;color:var(--text)">高风险操作确认</div></div>'+
    '<div style="color:var(--soft);font-size:.9rem;margin-bottom:8px">工具: <b style="color:var(--bright)">'+esc(d.tool_name)+'</b></div>'+
    '<pre style="background:var(--layer);border:1px solid var(--rim);border-radius:8px;padding:10px;font-size:.8rem;color:var(--dim);overflow:auto;max-height:160px;margin-bottom:16px;white-space:pre-wrap">'+esc(paramsStr)+'</pre>'+
    '<div style="display:flex;gap:10px;justify-content:flex-end">'+
    '<button onclick="replyConfirm(\''+d.id+'\',false)" style="padding:8px 20px;border-radius:8px;border:1px solid var(--rim);background:var(--layer);color:var(--soft);cursor:pointer;font-size:.9rem">拒绝</button>'+
    '<button onclick="replyConfirm(\''+d.id+'\',true)" style="padding:8px 20px;border-radius:8px;border:none;background:var(--danger);color:#fff;cursor:pointer;font-size:.9rem;font-weight:600">允许执行</button>'+
    '</div></div>';
  document.body.appendChild(overlay);
}

async function replyConfirm(id,approved){
  var el=document.getElementById('cfm_'+id);
  if(el)el.remove();
  try{await fetch('/api/confirm',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id,approved:approved})});}catch(e){}
}

function showInputDialog(d){
  var overlay=document.createElement('div');
  overlay.id='uin_'+d.id;
  overlay.style.cssText='position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,.6);z-index:9999;display:flex;align-items:center;justify-content:center';
  overlay.innerHTML='<div style="background:var(--paper);border:1px solid var(--rim);border-radius:14px;padding:24px;max-width:420px;width:90%;box-shadow:0 8px 32px rgba(0,0,0,.4)">'+
    '<div style="display:flex;align-items:center;gap:8px;margin-bottom:12px">'+
    '<div style="width:36px;height:36px;border-radius:10px;background:rgba(61,132,255,.15);display:flex;align-items:center;justify-content:center">'+
    '<svg viewBox="0 0 24 24" width="20" height="20"><path fill="var(--bright)" d="M4 4h16a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zm0 2v12h16V6H4z"/></svg></div>'+
    '<div style="font-weight:600;color:var(--text)">需要你提供信息</div></div>'+
    '<div style="color:var(--soft);font-size:.9rem;margin-bottom:12px;white-space:pre-wrap">'+esc(d.prompt)+'</div>'+
    '<input id="uin_txt_'+d.id+'" type="text" style="width:calc(100% - 20px);padding:10px;border:1px solid var(--rim);border-radius:8px;background:var(--layer);color:var(--text);font-size:.9rem;margin-bottom:16px" placeholder="请输入...">'+
    '<div style="display:flex;gap:10px;justify-content:flex-end">'+
    '<button onclick="submitInput(\''+d.id+'\',null)" style="padding:8px 20px;border-radius:8px;border:1px solid var(--rim);background:var(--layer);color:var(--soft);cursor:pointer;font-size:.9rem">取消</button>'+
    '<button onclick="submitInput(\''+d.id+'\',document.getElementById(\'uin_txt_'+d.id+'\').value)" style="padding:8px 20px;border-radius:8px;border:none;background:var(--bright);color:#fff;cursor:pointer;font-size:.9rem;font-weight:600">提交</button>'+
    '</div></div>';
  document.body.appendChild(overlay);
  var inp=document.getElementById('uin_txt_'+d.id);
  if(inp){inp.focus();inp.addEventListener('keydown',function(ev){if(ev.key==='Enter')submitInput(d.id,inp.value);});}
}

async function submitInput(id,text){
  var el=document.getElementById('uin_'+id);
  if(el)el.remove();
  try{await fetch('/api/user_input',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id,text:text||''})});}catch(e){}
}
</script>
</body>
</html>
"""
