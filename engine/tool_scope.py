"""
工具权限作用域（按请求/线程隔离）

- 管理员、关联账号：不受限（role=owner）
- 访客：文件类工具只能访问自己的沙箱目录，且只能使用白名单工具
- 通过 contextvars 传递，B 层并行线程需复制上下文（见 executor）
"""

from __future__ import annotations

import contextvars
import hashlib
import os
import re
from pathlib import Path
from typing import Optional

_SCOPE = contextvars.ContextVar("workingagent_tool_scope", default=None)

# 访客可用工具白名单。不在名单内的一律拒绝，包括 shell、系统控制、摄像头、HA。
GUEST_ALLOWED = {
    # 沙箱内文件操作
    "read_file", "write_file", "list_directory", "search_files", "search_in_file",
    "create_zip", "read_office", "annotate_pdf",
    # 文档产出（create_ppt 未列入：它的 code 分支会执行 Python）
    "create_pdf", "create_word", "create_excel",
    # 联网查询：fetch_url 在访客下强制只走模型原生抓取
    "web_search", "fetch_url",
    # 只读资讯
    "get_news", "get_news_sources", "get_trending", "get_stock_info", "search_stock",
    # 记忆/交互（记忆本身按 person_id 隔离）
    "search_memories_by_date", "remember_person", "ask_user_input",
    # 语音
    "tts_tool",
}


class ToolPathError(PermissionError):
    """路径越界或访客无权访问"""


def _hash_id(person_id: str) -> str:
    return hashlib.sha1((person_id or "guest").encode("utf-8")).hexdigest()[:12]


def person_hash(person_id: str) -> str:
    """访客交付目录的哈希段（下载鉴权用）"""
    return _hash_id(person_id)


def _safe_name(person_id: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]", "_", str(person_id or "guest"))[:32]
    return s or "guest"


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _data_root() -> Path:
    try:
        from desktop.config import DATA_ROOT
        return Path(DATA_ROOT)
    except Exception:
        return _project_root() / "data"


def sandbox_root(person_id: str) -> Path:
    root = _data_root() / "users" / f"{_safe_name(person_id)}_{_hash_id(person_id)}"
    for sub in ("workspace", "downloads", "uploads"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def set_scope(role: str, person_id: str) -> None:
    """设置当前请求的工具作用域。owner=不受限，guest=沙箱+白名单。"""
    role = "guest" if str(role).lower() == "guest" else "owner"
    _SCOPE.set({
        "role": role,
        "person_id": person_id or "guest",
        "root": sandbox_root(person_id) if role == "guest" else None,
    })


def get_scope() -> dict:
    return _SCOPE.get() or {"role": "owner", "person_id": "default", "root": None}


def is_guest() -> bool:
    return get_scope().get("role") == "guest"


def is_tool_allowed(name: str) -> bool:
    """当前作用域是否允许调用该工具"""
    if not is_guest():
        return True
    if name.startswith("ha_"):
        return False
    return name in GUEST_ALLOWED


def filter_schemas(schemas: list) -> list:
    if not is_guest():
        return schemas
    return [s for s in schemas if is_tool_allowed(s.get("name", ""))]


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _is_inside(child: str, root: str) -> bool:
    child, root = _norm(child), _norm(root)
    return child == root or child.startswith(root + os.sep)


def resolve_tool_path(path: str, default_sub: str = "workspace") -> str:
    """校验并返回工具可访问的路径。

    owner：原样返回（保持现有行为）。
    guest：相对路径落到沙箱对应子目录；绝对路径必须已在沙箱内。
    """
    scope = get_scope()
    raw = str(path or "").strip()
    if not raw:
        raise ToolPathError("路径不能为空")

    if scope.get("role") != "guest":
        return os.path.expanduser(raw)

    root = Path(scope["root"])
    p = Path(os.path.expanduser(raw))
    if p.is_absolute():
        target = p
    else:
        parts = p.parts
        if parts and parts[0] in ("workspace", "downloads", "uploads"):
            target = root / p
        else:
            target = root / default_sub / p

    real = os.path.realpath(str(target))
    # 沙箱根目录 + 本人交付目录（生成的文档放在 downloads/users/<hash>/）
    if not (_is_inside(real, str(root)) or
            _is_inside(real, str(delivery_dir()))):
        raise ToolPathError("访客只能访问自己的工作区，不能访问该路径")
    return real


def resolve_output_path(path: str) -> str:
    """文档产物的保存路径。访客强制落到自己的交付目录，只保留文件名。"""
    scope = get_scope()
    if scope.get("role") != "guest":
        return path
    name = Path(str(path or "output")).name or "output"
    dst = delivery_dir() / name
    dst.parent.mkdir(parents=True, exist_ok=True)
    return str(dst)


def delivery_dir() -> Path:
    """交付目录：owner 用项目 downloads，guest 用 downloads/users/<hash>"""
    base = _project_root() / "downloads"
    scope = get_scope()
    if scope.get("role") == "guest":
        d = base / "users" / _hash_id(scope.get("person_id", "guest"))
        d.mkdir(parents=True, exist_ok=True)
        return d
    base.mkdir(parents=True, exist_ok=True)
    return base


def delivery_relpath(name: str) -> str:
    """给 [download:...] 标记用的相对路径"""
    scope = get_scope()
    if scope.get("role") == "guest":
        return f"users/{_hash_id(scope.get('person_id', 'guest'))}/{Path(name).name}"
    return Path(name).name


def resolve_delivery_path(name: str) -> Path:
    """解析 [download:...]/[image:...] 标记里的路径，只允许 downloads 内"""
    base = _project_root() / "downloads"
    p = Path(str(name or ""))
    target = p if p.is_absolute() else base / p
    real = Path(os.path.realpath(str(target)))
    if not _is_inside(str(real), str(base)):
        raise ToolPathError("交付路径越界")
    return real


def is_trusted_attachment(path: str) -> bool:
    """访客附件预处理例外：沙箱内，或各渠道统一落盘的 inbox/"""
    scope = get_scope()
    if scope.get("role") != "guest":
        return True
    try:
        if _is_inside(path, str(scope["root"])):
            return True
        if _is_inside(path, str(delivery_dir())):
            return True
        inbox = _project_root() / "inbox"
        return _is_inside(path, str(inbox))
    except Exception:
        return False
