"""
跨渠道身份关联

把网页/桌面账号与 QQ / 企业微信 / 飞书等外部账号合并成同一个“人”：
- 记忆检索：一次检索该人名下所有账号的记忆
- 对话历史：所有渠道的历史合并加载
- 用户画像：绑定时合并到主身份，之后统一读写

存储不迁移：memories / interactions 里的 user_id 仍是“来源账号”，
只是检索时按“主身份 + 全部已绑定账号”一起查。
"""

import re
import secrets
import time
import threading
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from engine.db_guard import guarded_connect


# 绑定码有效期 / 同人重新生成的冷却时间
CODE_TTL_SECONDS = 300
CODE_COOLDOWN_SECONDS = 60

CHANNEL_LABELS = {
    "qq": "QQ",
    "qqoff": "QQ官方机器人",
    "wecom": "企业微信",
    "lark": "飞书",
    "web": "网页",
}

# 渠道 uid 前缀 → 渠道标识（用于历史消息标注来源，不依赖额外列）
_UID_PREFIXES = (
    ("qq_group", "QQ群"),
    ("qq_", "QQ"),
    ("qqoff_", "QQ官方"),
    ("wecom_", "企业微信"),
    ("lark_", "飞书"),
)


def channel_label(channel: str) -> str:
    return CHANNEL_LABELS.get((channel or "").lower(), channel or "外部账号")


def uid_channel(uid: str) -> str:
    """从 uid 前缀推断渠道名称，未知渠道返回空串"""
    uid = uid or ""
    for prefix, label in _UID_PREFIXES:
        if uid.startswith(prefix):
            return label
    return ""


class IdentityResolver:
    """身份映射解析器（线程安全，带内存缓存）"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._cache: Optional[Dict[str, str]] = None   # external_id -> person_id
        self._cache_ts = 0.0
        self._lock = threading.RLock()
        # 绑定码爆破防护：external_id -> [失败次数, 锁定截止时间戳]
        self._fail_count: Dict[str, list] = {}
        self._init_db()

    # ── 建表 ──────────────────────────────────────
    def _init_db(self):
        with guarded_connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS identity_links (
                    external_id  TEXT PRIMARY KEY,
                    channel      TEXT NOT NULL,
                    person_id    TEXT NOT NULL,
                    display_name TEXT DEFAULT '',
                    created_at   TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS link_codes (
                    code       TEXT PRIMARY KEY,
                    person_id  TEXT NOT NULL,
                    created_at TEXT,
                    expires_at TEXT,
                    used       INTEGER DEFAULT 0
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_links_person "
                "ON identity_links(person_id)"
            )
            conn.commit()

    # ── 缓存 ──────────────────────────────────────
    def _load_cache(self) -> Dict[str, str]:
        # 30 秒 TTL：多进程（桌面端 + 服务器）共用一个库时也能及时看到新绑定
        now = time.time()
        if self._cache is not None and now - self._cache_ts < 30:
            return self._cache
        with guarded_connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT external_id, person_id FROM identity_links"
            ).fetchall()
        self._cache = {r[0]: r[1] for r in rows}
        self._cache_ts = now
        return self._cache

    def _invalidate(self):
        with self._lock:
            self._cache = None

    # ── 查询 ──────────────────────────────────────
    def person_of(self, uid: str) -> str:
        """外部账号 → 主身份；未绑定则返回自身"""
        if not uid:
            return uid
        with self._lock:
            return self._load_cache().get(uid, uid)

    def uid_set(self, uid: str) -> List[str]:
        """主身份 → 该人名下全部账号（含自身），用于合并检索"""
        if not uid:
            return [uid]
        with self._lock:
            cache = self._load_cache()
            person = cache.get(uid, uid)
            ids = [person]
            for ext, pid in cache.items():
                if pid == person and ext not in ids:
                    ids.append(ext)
            return ids

    def links(self, person_id: str) -> List[Dict]:
        """列出该人名下已绑定的外部账号"""
        with guarded_connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT external_id, channel, display_name, created_at "
                "FROM identity_links WHERE person_id=? ORDER BY created_at",
                (person_id,)
            ).fetchall()
        return [
            {
                "external_id": r[0],
                "channel": r[1],
                "channel_label": channel_label(r[1]),
                "display_name": r[2] or "",
                "created_at": r[3] or "",
            }
            for r in rows
        ]

    # ── 绑定 / 解绑 ────────────────────────────────
    def link(self, person_id: str, external_id: str, channel: str,
             display_name: str = "") -> Tuple[bool, str]:
        """把外部账号绑定到主身份"""
        if not person_id or not external_id:
            return False, "身份信息不完整"
        with self._lock:
            cache = self._load_cache()
            bound = cache.get(external_id)
            if bound and bound != person_id:
                return False, "该账号已绑定其他角色，请先在原账号解绑"
            if bound == person_id:
                return False, "该账号已经绑定过了"
            with guarded_connect(self.db_path) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO identity_links "
                    "(external_id, channel, person_id, display_name, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (external_id, channel, person_id, display_name or "",
                     datetime.now().isoformat()),
                )
                conn.commit()
            self._cache = None
        self._merge_profile(person_id, external_id)
        return True, "绑定成功"

    def unlink(self, external_id: str, person_id: str = "") -> Tuple[bool, str]:
        """解绑外部账号；person_id 非空时要求匹配，防止越权解绑"""
        with self._lock:
            cache = self._load_cache()
            bound = cache.get(external_id)
            if not bound:
                return False, "该账号尚未绑定"
            if person_id and bound != person_id:
                return False, "无权解绑其他角色的账号"
            with guarded_connect(self.db_path) as conn:
                conn.execute(
                    "DELETE FROM identity_links WHERE external_id=?",
                    (external_id,),
                )
                conn.commit()
            self._cache = None
        return True, "已解绑"

    def _merge_profile(self, person_id: str, external_id: str):
        """把外部账号已有的画像数据并入主身份（一次性，解绑不迁回）"""
        with guarded_connect(self.db_path) as conn:
            for table in ("user_profile", "personality_traits"):
                try:
                    # 主身份已有同 key 时保留主身份，丢弃冲突行
                    conn.execute(
                        f"UPDATE OR IGNORE {table} SET user_id=? WHERE user_id=?",
                        (person_id, external_id),
                    )
                    conn.execute(
                        f"DELETE FROM {table} WHERE user_id=?",
                        (external_id,),
                    )
                except Exception:
                    pass
            try:
                conn.execute(
                    "UPDATE anomaly_records SET user_id=? WHERE user_id=?",
                    (person_id, external_id),
                )
            except Exception:
                pass
            conn.commit()

    # ── 绑定码 ────────────────────────────────────
    def make_code(self, person_id: str) -> Tuple[str, str]:
        """生成 6 位一次性绑定码，返回 (code, error)"""
        if not person_id:
            return "", "请先登录"
        now = datetime.now()
        with self._lock:
            with guarded_connect(self.db_path) as conn:
                row = conn.execute(
                    "SELECT code, created_at, used FROM link_codes "
                    "WHERE person_id=? ORDER BY created_at DESC LIMIT 1",
                    (person_id,)
                ).fetchone()
                if row and not row[2]:
                    try:
                        created = datetime.fromisoformat(row[1])
                        if (now - created).total_seconds() < CODE_COOLDOWN_SECONDS:
                            return row[0], ""   # 冷却期内直接复用，避免重复点击刷码
                    except Exception:
                        pass

                # 清理该用户的过期码
                conn.execute(
                    "DELETE FROM link_codes WHERE person_id=? AND (used=1 OR expires_at<?)",
                    (person_id, now.isoformat()),
                )
                code = ""
                for _ in range(10):
                    candidate = f"{secrets.randbelow(1000000):06d}"
                    exists = conn.execute(
                        "SELECT 1 FROM link_codes WHERE code=?", (candidate,)
                    ).fetchone()
                    if not exists:
                        code = candidate
                        break
                if not code:
                    return "", "生成失败，请稍后再试"
                conn.execute(
                    "INSERT INTO link_codes (code, person_id, created_at, expires_at, used) "
                    "VALUES (?,?,?,?,0)",
                    (code, person_id, now.isoformat(),
                     (now + timedelta(seconds=CODE_TTL_SECONDS)).isoformat()),
                )
                conn.commit()
        return code, ""

    def is_pending_code(self, code: str) -> bool:
        """判断是否为当前有效、未使用、未过期的绑定码（用于识别“直接发 6 位数字”）"""
        code = (code or "").strip()
        if not code:
            return False
        with guarded_connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT expires_at, used FROM link_codes WHERE code=?", (code,)
            ).fetchone()
        if not row:
            return False
        expires_at, used = row
        if used:
            return False
        try:
            return datetime.fromisoformat(expires_at) >= datetime.now()
        except Exception:
            return False

    def redeem(self, code: str, external_id: str, channel: str,
               display_name: str = "") -> Tuple[bool, str]:
        """用绑定码把外部账号绑到主身份"""
        code = (code or "").strip()
        if not code or not external_id:
            return False, "绑定码无效"
        with self._lock:
            info = self._fail_count.get(external_id)
            if info and info[1] > time.time():
                return False, "尝试次数过多，请 10 分钟后再试"
            with guarded_connect(self.db_path) as conn:
                row = conn.execute(
                    "SELECT person_id, expires_at, used FROM link_codes WHERE code=?",
                    (code,)
                ).fetchone()
            if not row:
                self._record_failure(external_id)
                return False, "绑定码无效"
            person_id, expires_at, used = row
            if used:
                self._record_failure(external_id)
                return False, "绑定码已使用，请重新生成"
            try:
                if datetime.fromisoformat(expires_at) < datetime.now():
                    self._record_failure(external_id)
                    return False, "绑定码已过期，请重新生成"
            except Exception:
                pass

            ok, msg = self.link(person_id, external_id, channel, display_name)
            if not ok:
                self._record_failure(external_id)
                return False, msg
            self._fail_count.pop(external_id, None)   # 成功后清零
            with guarded_connect(self.db_path) as conn:
                conn.execute(
                    "UPDATE link_codes SET used=1 WHERE code=?", (code,)
                )
                conn.commit()
        return True, "绑定成功"

    def _record_failure(self, external_id: str):
        """连续 5 次失败后锁定 10 分钟，防止穷举绑定码"""
        entry = self._fail_count.setdefault(external_id, [0, 0.0])
        entry[0] += 1
        if entry[0] >= 5:
            entry[0] = 0
            entry[1] = time.time() + 600


# ── 单例（按 db_path 复用）──────────────────────
_resolvers: Dict[str, IdentityResolver] = {}
_resolvers_lock = threading.Lock()


def get_resolver(db_path: str) -> IdentityResolver:
    with _resolvers_lock:
        resolver = _resolvers.get(db_path)
        if resolver is None:
            resolver = IdentityResolver(db_path)
            _resolvers[db_path] = resolver
        return resolver


# ── 渠道指令解析 ────────────────────────────────
_BIND_RE = re.compile(r"^(?:绑定|绑定码|/bind)\s*(\d{4,8})$", re.IGNORECASE)
_BARE_CODE_RE = re.compile(r"^\d{6}$")
_UNBIND_RE = re.compile(r"^(?:解绑|解除绑定|/unbind)$", re.IGNORECASE)


def handle_bind_command(resolver: Optional[IdentityResolver], text: str,
                        external_id: str, channel: str,
                        display_name: str = "") -> Optional[str]:
    """识别“绑定 123456 / 解绑”指令。

    返回要回复的文本；不是身份指令时返回 None（调用方继续正常对话流程）。
    """
    if resolver is None:
        return None
    text = (text or "").strip()
    if not text:
        return None

    m = _BIND_RE.match(text)
    if m:
        code = m.group(1)
        ok, msg = resolver.redeem(code, external_id, channel, display_name)
        if ok:
            return (f"✅ 已绑定成功。之后你在{channel_label(channel)}里的对话，"
                    f"会和网页/桌面上的同一个角色共享记忆。")
        return f"❌ {msg}"

    if _UNBIND_RE.match(text):
        ok, msg = resolver.unlink(external_id)
        if ok:
            return "✅ 已解除绑定，之后这个账号的记忆不再与主账号合并。"
        return f"❌ {msg}"

    # 直接发 6 位数字：只有确实是当前有效绑定码时才拦截；
    # 否则返回 None，继续当普通聊天处理，避免误伤验证码、日期等数字。
    if _BARE_CODE_RE.match(text) and resolver.is_pending_code(text):
        ok, msg = resolver.redeem(text, external_id, channel, display_name)
        if ok:
            return (f"✅ 已绑定成功。之后你在{channel_label(channel)}里的对话，"
                    f"会和网页/桌面上的同一个角色共享记忆。")
        return f"❌ {msg}"

    return None
