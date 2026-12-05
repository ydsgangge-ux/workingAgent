"""快速语音的记忆触发、填充语与后台写回。

读取：用户话里出现“你记得 / 你回忆 / 上次”等关键词时，先播一句
“我想一下”，同时后台检索 memory.db，再把结果注入本轮上下文。

写入：挂断后交给后台线程，先评估这段对话值不值得记，再统一写回，
不阻塞挂断，也不影响下一次通话。
"""

from __future__ import annotations

import queue
import random
import threading
from typing import Dict, List

# 强触发：明确在问“记不记得”
STRONG_TRIGGERS = (
    "你记得", "你记不记得", "你还记得", "记得吗", "还记得吗",
    "你回忆", "回忆一下", "你想想", "想一想", "帮我想想",
    "我说过", "我告诉过你", "我跟你说过", "你忘了", "忘记了吗",
    "有没有印象", "有印象吗",
)

# 弱触发：提到过去，但还要带疑问/指代才算检索
WEAK_TRIGGERS = ("以前", "上次", "之前", "那次", "当时", "从前", "曾经")
WEAK_HINTS = ("吗", "么", "什么", "哪", "那个", "那件", "说的", "的事", "记不记得")

# 多准备几句，避免每次都说同一句
FILLERS = (
    "我想一下。",
    "这个得想一下了。",
    "让我想想。",
    "我回忆一下。",
    "嗯……我想想。",
    "稍等，我想想。",
    "我找找记忆。",
    "这个我得想一想。",
)

# 判断值不值得写入长期记忆
PERSONAL_MARKERS = (
    "我叫", "我是", "我喜欢", "我不喜欢", "我住", "我的", "我家",
    "我养", "我有一只", "我今年", "我最近", "生日",
    "工作", "公司", "学校", "家人", "爸爸", "妈妈", "孩子",
    "计划", "打算", "约定", "答应", "记得", "上次", "以前",
    "难过", "开心", "生气", "害怕", "担心", "梦想", "目标",
)


def detect_memory_intent(text: str) -> bool:
    content = (text or "").strip()
    if not content:
        return False
    if any(word in content for word in STRONG_TRIGGERS):
        return True
    if any(word in content for word in WEAK_TRIGGERS):
        return any(hint in content for hint in WEAK_HINTS)
    return False


def memory_query(text: str) -> str:
    """去掉“你记得吗”这类口头触发词，留下更适合检索的关键词。"""
    original = (text or "").strip()
    query = original
    for word in sorted(STRONG_TRIGGERS + WEAK_TRIGGERS, key=len, reverse=True):
        query = query.replace(word, "")
    query = query.strip("，。？！?!、；; 　")
    return query or original


def pick_filler(last: str = "") -> str:
    choices = [item for item in FILLERS if item != last] or list(FILLERS)
    return random.choice(choices)


def should_remember(turns: List[Dict[str, str]]) -> bool:
    if not turns:
        return False
    user_text = " ".join(
        str(t.get("text") or "") for t in turns if t.get("role") == "user"
    ).strip()
    if not user_text:
        return False
    if any(mark in user_text for mark in PERSONAL_MARKERS):
        return True
    if len(user_text) < 8:
        return False
    if len(user_text) >= 60:
        return True
    pairs = 0
    pending = False
    for turn in turns:
        if turn.get("role") == "user":
            pending = True
        elif turn.get("role") == "assistant" and pending:
            pairs += 1
            pending = False
    return pairs >= 2 and len(user_text) >= 24


# ── 后台写回：单线程串行，避免多会话同时写 SQLite ──────────────
_write_queue: "queue.Queue" = queue.Queue()
_worker = None
_worker_lock = threading.Lock()


def submit_write(bridge, turns: List[Dict[str, str]]) -> None:
    if not turns:
        return
    _ensure_worker()
    _write_queue.put((bridge, list(turns)))


def _ensure_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(
                target=_worker_loop, daemon=True, name="fast-memory-writer"
            )
            _worker.start()


def _worker_loop() -> None:
    while True:
        bridge, turns = _write_queue.get()
        try:
            if should_remember(turns):
                bridge.write_call(turns)
        except Exception as exc:  # noqa: BLE001
            print(f"[快速语音/记忆] 后台写回失败：{exc}")
        finally:
            _write_queue.task_done()
