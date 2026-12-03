"""主动消息每日配额与失败冷却

落盘到 data/proactive_state.json，服务重启不清零。
- 成功上限 5 条/天
- 尝试上限 8 次/天（失败也计数，避免渠道离线时无限重试）
- 投递失败后冷却 30 分钟
"""

import json
import time
from datetime import date
from pathlib import Path
from threading import Lock

MAX_SUCCESS = 5
MAX_ATTEMPTS = 8
COOLDOWN_SEC = 30 * 60

_FILE = Path(__file__).resolve().parent.parent / "data" / "proactive_state.json"
_LOCK = Lock()


def _empty() -> dict:
    return {"date": date.today().isoformat(), "success": 0,
            "attempts": 0, "cooldown_until": 0.0}


def _load() -> dict:
    try:
        data = json.loads(_FILE.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    st = _empty()
    if data.get("date") == st["date"]:
        for key in ("success", "attempts", "cooldown_until"):
            st[key] = data.get(key, st[key])
    return st


def _save(st: dict) -> None:
    try:
        _FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_FILE)
    except Exception as e:
        print(f"[Proactive] 状态保存失败: {e}")


def status() -> dict:
    with _LOCK:
        return _load()


def record_attempt() -> dict:
    with _LOCK:
        st = _load()
        st["attempts"] += 1
        _save(st)
        return st


def record_result(ok: bool) -> dict:
    with _LOCK:
        st = _load()
        if ok:
            st["success"] += 1
        else:
            st["cooldown_until"] = time.time() + COOLDOWN_SEC
        _save(st)
        return st
