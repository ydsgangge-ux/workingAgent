"""把实时语音接到现有 memory.db 的桥接层。

只读写既有的 memory.db / personality.json，不修改 engine 里的任何代码。
- 响铃前：预载人格、当前时间、最近 20 轮对话、近期长期记忆摘要
- 通话中：提供 recall_memory 检索（语义模型未就绪时退回近期摘要）
- 挂断后：把本轮对话写回 interactions 和 memories
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import threading
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass
class MemorySnapshot:
    instructions: str = ""
    dialog_context: List[Dict[str, str]] = field(default_factory=list)
    user_id: str = ""
    user_name: str = ""
    recent_summary: str = ""
    rounds: int = 0


def _data_root() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", str(Path.home()))) / "workingAgent"
    return Path.home() / ".workingagent"


def default_db_path() -> Path:
    return _data_root() / "memory.db"


def default_personality_path() -> Path:
    return _data_root() / "personality.json"


class MemoryBridge:
    def __init__(
        self,
        db_path: Optional[str] = None,
        personality_path: Optional[str] = None,
        user_id: str = "",
        user_name: str = "",
        enabled: bool = True,
        preload_rounds: int = 20,
    ):
        self.db_path = str(db_path or default_db_path())
        self.personality_path = str(personality_path or default_personality_path())
        self.user_id = user_id
        self.user_name = user_name
        self.enabled = enabled
        self.preload_rounds = max(0, min(int(preload_rounds), 20))

        self.store = None
        self.manager = None
        self.recent_summary = ""
        self._semantic_ready = False
        self._warmup_started = False
        self._search_lock = threading.Lock()

    # ── 响铃前：一次把开场材料准备好 ─────────────────
    def load_snapshot(self) -> MemorySnapshot:
        persona = self._load_personality()
        now_line = self._now_line()
        header = (
            f"{persona}\n\n{now_line}\n"
            "你现在正在和用户打电话，说话要口语化、简短、自然，"
            "不要使用 Markdown、列表、括号说明或表情符号。"
        )

        if not self.enabled:
            return MemorySnapshot(instructions=header, user_id=self.user_id,
                                  user_name=self.user_name)

        try:
            from engine.memory import MemoryStore

            self.store = MemoryStore(self.db_path)
            if not self.user_id:
                self.user_id = self._detect_user_id()
            if not self.user_id:
                # SQL 直查失败时，再从最近对话里取出现最多的账号
                try:
                    rows_all = self.store.get_recent_interactions(limit=50)
                    counts = Counter(
                        str(row[3]) for row in rows_all
                        if len(row) > 3 and row[3]
                    )
                    if counts:
                        self.user_id = counts.most_common(1)[0][0]
                except Exception:
                    pass
            self.user_id = self.user_id or "default"

            rows = self.store.get_recent_interactions(
                limit=self.preload_rounds, user_id=self.user_id
            )
            if not self.user_name:
                for row in rows:
                    if len(row) > 4 and row[4]:
                        self.user_name = str(row[4])
                        break

            context: List[Dict[str, str]] = []
            for row in reversed(rows):
                user_text = (row[0] or "").strip()
                ai_text = (row[1] or "").strip()
                if not user_text or not ai_text:
                    continue
                context.append({"role": "user", "text": user_text[:1000]})
                context.append({"role": "assistant", "text": ai_text[:1000]})

            self.recent_summary = self._load_recent_summary()
            block = ""
            if self.recent_summary:
                block = "\n\n【你记得的近期事情】\n" + self.recent_summary
            return MemorySnapshot(
                instructions=header + block,
                dialog_context=context[: self.preload_rounds * 2],
                user_id=self.user_id,
                user_name=self.user_name,
                recent_summary=self.recent_summary,
                rounds=min(len(context) // 2, self.preload_rounds),
            )
        except Exception as exc:
            print(f"[记忆] 读取记忆库失败，按纯语音继续：{exc}")
            return MemorySnapshot(instructions=header, user_id=self.user_id,
                                  user_name=self.user_name)

    def warmup(self) -> None:
        """后台加载语义向量模型；首次约 20 秒，不阻塞通话。"""
        if not self.enabled or self.store is None or self._warmup_started:
            return
        self._warmup_started = True
        threading.Thread(target=self._warmup_worker, daemon=True).start()

    def _warmup_worker(self) -> None:
        try:
            from engine.memory import get_embedding

            get_embedding("预热")
            self._semantic_ready = True
            print("[记忆] 语义检索已就绪")
        except Exception as exc:
            print(f"[记忆] 语义检索不可用，使用近期摘要：{exc}")

    # ── 通话中：recall_memory 的本地实现 ─────────────
    def search(self, query: str) -> str:
        if not self.enabled:
            return "（本次通话未启用长期记忆）"
        if self.store is None:
            return "（记忆库不可用）"

        query = (query or "").strip()
        if not query:
            return "（没有提供检索关键词）"

        if not self._semantic_ready:
            if self.recent_summary:
                return "（语义记忆还在加载，先参考近期记忆）\n" + self.recent_summary
            return "（记忆模型还在加载，暂时没有可参考的长期记忆）"

        try:
            from engine.memory_manager import HierarchicalMemoryManager

            if self.manager is None:
                self.manager = HierarchicalMemoryManager(self.store)
            with self._search_lock:
                results = self.manager.hierarchical_search(
                    query[:200], user_id=self.user_id
                )
                text = self.manager.format_for_prompt(results)
            if not results.get("summary"):
                return "（没有找到相关长期记忆，不要编造）"
            return text[:2000]
        except Exception as exc:
            return f"（记忆检索失败：{exc}）"

    # ── 挂断后：写回 interactions + memories ─────────
    def write_call(self, turns: List[Dict[str, str]]) -> int:
        if not self.enabled or self.store is None or not turns:
            return 0

        pairs: List[tuple] = []
        pending_user = ""
        for turn in turns:
            text = (turn.get("text") or "").strip()
            if not text:
                continue
            if turn.get("role") == "user":
                pending_user = text
            elif turn.get("role") == "assistant" and pending_user:
                pairs.append((pending_user, text))
                pending_user = ""
        if not pairs:
            return 0

        for user_text, ai_text in pairs:
            try:
                self.store.log_interaction(
                    user_text, ai_text,
                    user_id=self.user_id, user_name=self.user_name,
                )
            except Exception as exc:
                print(f"[记忆] 写入对话失败：{exc}")

        transcript = "\n".join(
            f"用户：{u[:600]}\nAI：{r[:600]}" for u, r in pairs
        )
        last_user, last_ai = pairs[-1]
        summary = f"电话通话：用户说“{last_user[:160]}”，AI回应“{last_ai[:160]}”"
        emotion = _detect_emotion(transcript)
        tags = ["实时语音", "电话"]

        if self._semantic_ready:
            try:
                from engine.models import MemoryModality

                if self.manager is None:
                    from engine.memory_manager import HierarchicalMemoryManager

                    self.manager = HierarchicalMemoryManager(self.store)
                self.manager.store_with_hierarchy(
                    content=summary,
                    modality=MemoryModality.AUTOBIO,
                    emotion=emotion,
                    importance=0.55,
                    tags=tags,
                    source="voice_call",
                    user_id=self.user_id,
                    user_name=self.user_name,
                    raw_content=transcript,
                )
                return len(pairs)
            except Exception as exc:
                print(f"[记忆] 语义写入失败，改用快速写入：{exc}")

        try:
            from engine.models import MemoryLevel, MemoryModality, MemoryNode

            base_id = str(uuid.uuid4())[:8]
            nodes = [
                (MemoryLevel.SUMMARY, summary),
                (MemoryLevel.OUTLINE, transcript[:500]),
            ]
            for level, content in nodes:
                node = MemoryNode(
                    id=f"{base_id}_{level.value}",
                    content=content,
                    modality=MemoryModality.AUTOBIO,
                    level=level,
                    emotion=emotion,
                    importance=0.55,
                    tags=tags,
                    source="voice_call",
                    user_id=self.user_id,
                    user_name=self.user_name,
                    embedding=_hash_embedding(content),
                )
                self.store.add(node, user_id=self.user_id,
                               user_name=self.user_name)
        except Exception as exc:
            print(f"[记忆] 快速写入失败：{exc}")

        return len(pairs)

    # ── 内部 ────────────────────────────────────────
    def _detect_user_id(self) -> str:
        try:
            with sqlite3.connect(self.db_path, timeout=2) as conn:
                row = conn.execute(
                    "SELECT user_id, COUNT(*) AS c FROM interactions "
                    "WHERE user_id IS NOT NULL AND user_id != '' "
                    "GROUP BY user_id ORDER BY c DESC LIMIT 1"
                ).fetchone()
            return str(row[0]) if row else ""
        except Exception:
            return ""

    def _load_personality(self) -> str:
        try:
            path = Path(self.personality_path)
            if not path.exists():
                return "【人格设定】\n你是一个自然、温柔的语音聊天伙伴。"
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return "【人格设定】\n你是一个自然、温柔的语音聊天伙伴。"

        lines = ["【人格设定】"]
        name = str(data.get("name") or "").strip()
        age = data.get("age")
        gender = str(data.get("gender") or "").strip()
        if name:
            desc = f"你的名字是{name}"
            if age:
                desc += f"，{age}岁"
            if gender:
                desc += f"，{gender}"
            lines.append(desc + "。")
        for key, label in (
            ("speech_style", "说话风格"),
            ("core_belief", "深层信念"),
            ("worldview", "世界观"),
        ):
            value = str(data.get(key) or "").strip()
            if value:
                lines.append(f"{label}：{value[:300]}")
        for key, label in (("values", "价值观"), ("interests", "兴趣爱好")):
            value = data.get(key)
            if isinstance(value, list) and value:
                lines.append(f"{label}：{'、'.join(str(v) for v in value[:8])}")
        if len(lines) == 1:
            lines.append("你是一个自然、温柔的语音聊天伙伴。")
        return "\n".join(lines)

    def _load_recent_summary(self) -> str:
        try:
            from engine.models import MemoryLevel

            nodes = self.store.get_recent(
                top_k=8, level=MemoryLevel.SUMMARY, user_id=self.user_id
            )
            lines = [f"- {node.content[:160]}" for node in nodes if node.content]
            return "\n".join(lines)
        except Exception:
            return ""

    @staticmethod
    def _now_line() -> str:
        now = datetime.now()
        weekday = "一二三四五六日"[now.weekday()]
        return f"当前时间：{now.strftime('%Y年%m月%d日 %H:%M')}，星期{weekday}。"


def _hash_embedding(text: str, dim: int = 128) -> List[float]:
    """纯哈希向量，不加载语义模型；用于语义模型未就绪时的快速落库。"""
    vec = [0.0] * dim
    tokens = re.findall(r"[\w\u4e00-\u9fff]+", (text or "").lower())
    for token in tokens:
        digest = hashlib.md5(token.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if digest[4] % 2 == 0 else -1.0
        vec[index] += sign
    norm = math.sqrt(sum(x * x for x in vec))
    if norm > 0:
        vec = [x / norm for x in vec]
    return vec


def _detect_emotion(text: str):
    try:
        from engine.models import EmotionState, EmotionType
    except Exception:
        return None

    table = [
        ("开心", EmotionType.JOY), ("高兴", EmotionType.JOY),
        ("喜欢", EmotionType.JOY), ("想你", EmotionType.JOY),
        ("难过", EmotionType.SADNESS), ("伤心", EmotionType.SADNESS),
        ("生气", EmotionType.ANGER), ("烦", EmotionType.ANGER),
        ("害怕", EmotionType.FEAR), ("担心", EmotionType.FEAR),
        ("惊讶", EmotionType.SURPRISE), ("好奇", EmotionType.CURIOUS),
    ]
    for word, emotion in table:
        if word in text:
            valence = 0.7 if emotion == EmotionType.JOY else -0.4
            return EmotionState(primary=emotion, intensity=0.6, valence=valence)
    return EmotionState(primary=EmotionType.NEUTRAL, intensity=0.3, valence=0.0)
