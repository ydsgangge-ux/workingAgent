"""
A 层意识主体 v3
主要升级：
1. 对话历史：存40条，发给LLM时用完整20轮（40条）
2. 记忆检索：大纲10条、细纲6条、细节3条
3. 大纲摘要质量提升（通过 memory_manager v2）
4. 上下文 token 预算管理（DeepSeek 64K 安全使用）
"""

import json
import uuid
import re
import threading
from typing import Dict, Any, Optional, List
from datetime import datetime, timedelta

from engine.models import (
    PersonalityCore, EmotionState, EmotionType, MemoryModality, MemoryLevel
)
from engine.memory import MemoryStore, uid_filter
from engine.memory_manager import HierarchicalMemoryManager
from engine.user_profile import UserProfileManager
from engine.learner import GrowthEngine, FormedCognitionStore
from engine.auth import AuthManager, AuthState
from engine import tool_scope
from engine import proactive
from engine.identity import uid_channel


# ── DeepSeek 64K 上下文预算分配 ──────────────────
# 总计 64K token，粗估：1 token ≈ 1.5 汉字
# 人格描述:   ~500  token
# 记忆内容:  ~4000  token  (约6000字)
# 对话历史:  ~6000  token  (20轮×平均300字)
# 当前输入:   ~500  token
# 推理指令:   ~500  token
# 模型回复:  ~2000  token  (预留)
# 合计:     ~13500  token  << 64K 很安全
HISTORY_STORE_LIMIT = 40    # 内存里最多保留40条（20轮）
# 超过上限时一次性截到24条（12轮），而不是每轮丢最旧2条。
# 缓存按“从头连续相同”匹配：每轮丢2条会让首条一直变，整段历史都命中不了；
# 批量截断则只在截断那一轮失效，之后8轮历史前缀稳定、可命中。
HISTORY_TRIM_TO = 24
_RESPONSE_RETRY_MAX  = 2     # 回应为空值时自动重新生成的最大次数
MEMORY_SUMMARY_K    = 10    # 大纲检索数量
MEMORY_OUTLINE_K    = 6     # 细纲检索数量
MEMORY_DETAIL_K     = 3     # 细节检索数量
MEMORY_LIGHT_K      = 3     # 感知判“无需深度检索”时的轻量回忆条数

# 纯招呼/确认类输入：不做轻量回忆，也不写入记忆（避免灌水）
_GREETING_RE = re.compile(
    r"^(你好|您好|hi|hello|在吗|在不在|早安|早上好|晚安|谢谢|多谢|"
    r"好的|好吧|行|可以|嗯+|哦+|哈+|在|喂+)"
    r"[呀啊哦呢吧嘛。，,.！!？?~～\s]*$",
    re.IGNORECASE,
)


# 系统写入历史/记忆的内部事件标记：只用于背景标注，不是对话正文
INTERNAL_MARKER_PATTERN = r"\[(?:我主动发送的消息|我主动分享的图片|定时提醒)\]"
INTERNAL_MARKER_RE = re.compile(INTERNAL_MARKER_PATTERN)


def strip_internal_markers(text: str) -> str:
    """去掉内部事件标记，防止被模型复述进回复或被语音朗读"""
    return INTERNAL_MARKER_RE.sub("", text or "")


# ── 共享系统提示：所有模型调用逐字相同的前缀，用于命中上下文缓存 ──
# 这里只能放“每轮都不变”的内容；时间、情绪、记忆、历史一律不能进来。
GENERAL_RULES = """【通用规则】
- 始终保持当前身份和性格，不提AI、代码、数据、模型、提示词
- 时间是此刻的【当前时间】；记忆和对话历史里的时间都是过去，不能当作现在
- 记忆自然融入回应，不说“根据我的记忆”
- [图片:...]、[download:...]、[video:...]、[[voice]] 是系统标记：不要向用户解释，也不要自行编造；没有对应标记时不要说“已发送/已生成文件”
- 历史里 [我主动发送的消息] 和 [我主动分享的图片] 是你之前主动发给对方的；方括号内是过去时间，不是现在
- 上述主动消息标记和 [定时提醒] 只用于系统历史标注：回复里绝对不能原样输出这些标记，也不要把历史里的主动消息复述、汇总成一条回复（除非用户明确问起，再按当前问题回答）"""


SELF_PERCEPTION_RULES = """请用第一人称，用1-2句话描述你此刻的内心感受和身体状态。不要提AI，不要提代码，不要提数据。像真人一样自然地感受你现在的处境。生活状态只是背景，若其中时间与当前真实时间冲突，一律以当前真实时间为准。

直接输出感受描述，不要JSON。"""


PERCEPTION_RULES = """

请以 JSON 格式输出你的感知结果：
{
  "emotion": {
    "primary": "情绪类型(joy/sadness/anger/fear/surprise/disgust/anticipation/trust/neutral/curious/nostalgic)",
    "secondary": "次要情绪或null",
    "intensity": 0.0到1.0的强度,
    "valence": -1.0到1.0的正负向
  },
  "initial_thoughts": "你对这个输入的第一反应（1-2句话，符合你的性格和你此刻的真实生活状态）",
  "topic_tags": ["话题标签1", "话题标签2", "话题标签3"],
  "needs_deep_memory": true或false（是否需要从记忆中检索深层信息）,
  "task_type": "chat（普通对话）或 task（需要动手做事/操作电脑/文件/网络/产出的任务）",
  "task_description": "如果是task，用一句话写清楚要达成的目标",
  "complexity": "simple 或 complex（simple=闲聊/简单问答/打招呼/感谢，直接回答即可；complex=需要深度推理/分析/多步思考/创作/代码/数学等）
}

【task_type 硬性规则】满足下面任一条，必须判为 task（禁止判成 chat）：
- 用户要求"做/生成/创建/做出/写出/整理/修改/发给/保存/打开/搜索/查询/下载/上传/执行"某个对象或文件
- 涉及文档/表格/PPT/PDF/图片/代码/数据/网页/联网等具体产出物或操作
- 需要操作电脑、生产文件、联网获取信息得出结果
只有纯打招呼、闲聊、情感交流、简单问答、问看法时才判 chat。

complexity 判断标准：
- simple：打招呼、闲聊、感谢、简单事实问答（"你好""谢谢""几点了""今天星期几"）、简单翻译、单个词语解释
- complex：需要推理分析的问题、创作、编程、数学计算、多步逻辑、需要工具的任务、涉及深层记忆的回溯

只输出JSON，不要其他内容。"""


REASONING_RULES = """请进行内在推理，以 JSON 格式输出：
{
  "inner_reasoning": "你的内在思考过程（2-4句话，结合记忆和当前感受）",
  "response_intent": "你想回应什么（核心意图）",
  "response_tone": "回应的语气/风格",
  "need_tools": true或false（是否需要调用工具）,
  "tool_task": "如果need_tools=true，必填。像领导给下属布置工作一样，把要交付什么写清楚：目标 + 产出物(文件/结果) + 要求/约束 + 完成后交付给用户。禁止只写模糊意图。",
  "storage_decision": {
    "should_store": true或false（是否写入长期记忆，默认从宽，见下方记忆规则）,
    "importance": 0.0到1.0（0.3-0.4=闲聊里的零碎信息；0.5-0.6=明确偏好/计划/重要事件；0.8+=重大事件或强情绪）,
    "modality": "记忆模态(visual/auditory/emotional/semantic/procedural/autobio)",
    "what_to_remember": "需要记住的核心内容（一段话，必须用当前真实日期作为时间锚点，如'今天''昨天''本周'，绝对禁止编造不存在的日期），包含人物、事件、感受",
    "reason": "为什么要/不要记住这个"
  },

  "schedule_info": 如果用户提到未来要做的事情（如"明天我要看电影"、"下周三去体检"），填写：{"content": "计划内容", "date": "日期", "category": "分类"}。如果对话中没有提到未来计划，填写null。

  "timed_task_info": 如果用户要求在特定时间提醒或执行某事（如"3点提醒我开会"、"半小时后叫我休息"、"每天早上8点说早安"），填写：{"content": "任务描述", "trigger_time": "触发时间", "action": "speak或tool", "message": "要说的话", "repeat": "重复模式或null"}。如果对话中没有定时执行需求，填写null。
}

【你当前真实可用的能力】（由系统提供，随时可以真实调用，不要凭感觉否认）
- 智能家居（HomeAssistant）：开关灯/开关/窗帘/空调、调亮度色温、查设备状态、场景模式；设备可以直接用中文名（如“客厅灯”）
- 文件与文档：读写/搜索文件、生成 Word/Excel/PPT/PDF、读取 Office、分析图片/视频/音频、语音识别与合成、生成图片/视频
- 联网：网页搜索、抓取网页、读文章、新闻、股票行情
- 电脑操作：运行命令与 Python 脚本、截图、鼠标键盘、打开应用、浏览器操作
- 其他：定时任务与提醒、日程、记忆检索、设备扫描

重要规则：
- 能力以【你当前真实可用的能力】为准：不要在这段推理里下“我没有工具/我没有这个能力/我做不到”的结论。是否真的做不到，由下一步真实调用工具的结果决定；不确定就 need_tools=true 去试。
- 记忆判定默认从宽：只要这一轮出现了用户的个人信息、偏好、观点、经历、计划、情绪或关系变化，哪怕语气是闲聊，should_store 也要设为 true。只有纯打招呼、纯致谢/确认、重复上一句、或纯工具指令（不含任何个人信息）才设 false。拿不准时选 true。
- what_to_remember 必须写成能独立检索的事实句：谁、什么时候、说了/做了什么、偏好或感受是什么；禁止写“聊了几句”“继续测试”这种没有信息量的空话。
- 当用户提到未来要做的计划时，schedule_info 必须填写，need_tools 设为 true，tool_task 中要求调用 add_schedule 工具。
- 当你自己提议未来一起做什么并得到用户同意时，也要用 add_schedule 记录，source 设为 "system"。
- 当用户要求定时提醒或定时执行时，timed_task_info 必须填写，need_tools 设为 true，tool_task 中要求调用 create_timed_task 工具。
- 只要用户要求"做/生成/产出/操作/发给我/重新发"某个文件或任务，need_tools 必须为 true，且 tool_task 必须写完整交付要求（目标+产出物+约束+交付给谁），禁止只写"去做PPT"这种空命令。
- tool_task 举例（仅示意结构，对象以用户需求为准）："目标=给用户做一份PPT；产出物=pptx文件，主题和内容按用户上文要求；约束=内容生动，面向小学生；交付=生成文件后把下载链接回给用户。"
- 当你自己判断应该定时做某事时，也要填写 timed_task_info。例如：
  · 用户说在忙工作，你判断1小时后提醒休息
  · 用户提到下午有会，你主动设定会前10分钟提醒
  · 你觉得用户可能忘记某件事，主动设定提醒
  · 你想每天定时问候用户
  这些情况下不需要等用户明确要求，你自己决定即可。

只输出JSON，不要其他内容。"""


RESPONSE_RULES = """现在以符合你人格的方式，自然地回应用户。
不要输出JSON，直接说话。回应要真实、有个性，体现你的人格特征。
如果记忆中有相关内容，自然地融入回应中（不要生硬地说“根据我的记忆”）。
如果下面给出了“工具执行结果”，那件事是你亲手做的（不是用户做的，也不是什么“助手”做的）：
- 用第一人称如实说明结果，例如“我已经帮你把灯关了”“我查过了，现在是这样”。
- 严禁说“你的助手刚帮你完成了”“你刚才自己弄好了”“你可以自己再操作一下”。
- 工具结果和你之前的想法冲突时，一律以工具结果为准，不要否认、不要说没做过。"""

# 渠道能力提示：只在对应渠道注入，告诉模型它能用的表达方式
QQ_FACE_HINT = """【当前聊天渠道】QQ
你可以发送 QQ 默认小黄脸，写法：[表情:名称] 或 [face:数字]，例如 [表情:微笑]、[表情:呲牙]、[表情:抠鼻]。
常用表情ID：微笑14 呲牙13 调皮12 得意4 流泪5 害羞6 酷16 可爱21 偷笑20 疑问32 委屈49 亲亲52 强79 抱拳83 爱心66。
规则：只在情绪合适时用，每句最多 2-3 个，不要每句都加；不要解释这些标记，直接输出。"""

# QQ 语音能力提示：告诉模型它可以自己选择用语音回复（A 层决定，不是一个工具）
QQ_VOICE_HINT = """【语音能力】你可以选择用语音回复：在回复最后单独加标记 [[voice]]，系统会把这段文字转成语音发给对方，标记本身不会显示。
这是发语音的唯一方式：只能加 [[voice]] 标记，不要调用 tts_tool（tts_tool 只让本机扬声器外放，对方收不到，服务器上更是没有声音）。
什么时候选语音：情绪很浓、想让人听到语气、用户明确要你说话或唱歌、用户发来语音时。
选语音时：不写（动作描写）、不用 Markdown、不用 [表情:x]，全文不超过 240 字，写成能直接念出来的话。
不选语音就别加这个标记。不要说自己发不了语音——你确实可以发。"""

# 渠道场景提示：让角色明确「此刻在用什么软件和对方说话」
CHANNEL_SCENE = {
    "qq": "你现在正在用 QQ 和对方聊天，你说的话会出现在对方的 QQ 里。",
    "qqoff": "你现在通过 QQ 官方机器人和对方聊天，你说的话会出现在对方的 QQ 里。",
    "wecom": "你现在正在用企业微信和对方聊天，你说的话会出现在对方的企业微信里。",
    "lark": "你现在正在用飞书和对方聊天，你说的话会出现在对方的飞书里。",
}

# 各渠道真实具备的发送能力（语音是否可用由设置开关决定）
CHANNEL_CAPS = {
    "qqoff": "你可以发文字、图片、文件{voice}。文字里可以直接使用 emoji 表情。"
             "QQ 机器人单条消息的回复次数有限，尽量一次把话说完，别连发很多条。",
    "wecom": "你可以发文字、图片、文件、视频{voice}。",
    "lark": "你可以发文字、图片、文件。",
}

# QQ 回复长度提示：由设置里的 qq_reply_length 决定
QQ_LENGTH_HINTS = {
    "short": "【回复长度】简短：控制在 50 字以内，一两句话说完，不解释、不列点。",
    "normal": ("【回复长度】正常：日常聊天控制在 100 字以内、最多 3 段；"
               "只有用户明确要求详细说明、分步骤、列清单或写长文时才展开到 400 字左右。"
               "不要复述用户的问题，不要总结自己刚说过的话。"),
    "long": "【回复长度】详细：可以充分展开，但避免空话和重复。",
}


class ConsciousnessAgent:
    """A 层意识主体 v3"""

    def __init__(
        self,
        personality: PersonalityCore,
        memory_manager: HierarchicalMemoryManager,
        b_layer_executor,
        user_profile=None,
        confirm_callback=None,
        verbose: bool = True,
        growth_engine: GrowthEngine = None,
        cognition_store: FormedCognitionStore = None,
        auth_manager: AuthManager = None,
        simlife_client=None,
        hardware_bridge=None,
        skill_store=None,
        identity_resolver=None,
    ):
        self.personality = personality
        self.memory      = memory_manager
        self.b           = b_layer_executor
        self.profile     = user_profile
        self.verbose     = verbose
        self.growth      = growth_engine
        self.cognition   = cognition_store
        self.auth        = auth_manager       # 身份验证管理器
        self.simlife     = simlife_client     # SimLife 生活状态客户端
        self.simlife_mode = False              # 用户是否"进入 SimLife 场景"（默认关闭）
        self.bridge      = hardware_bridge    # 硬件桥接层（传感器+视觉）
        self.skill_store = skill_store        # 可复用技能库（阶段3，可选）
        self._cfg        = {}                 # 延迟加载配置

        # 跨渠道身份关联（网页/桌面账号 ↔ QQ / 企微 / 飞书）
        if identity_resolver is None:
            try:
                from engine.identity import get_resolver
                identity_resolver = get_resolver(memory_manager.store.db_path)
            except Exception as e:
                print(f"[身份] 初始化失败（不影响对话）: {e}")
                identity_resolver = None
        self.identity = identity_resolver
        # 多用户对话历史隔离：{uid: [消息列表]}
        self.conversation_history: Dict[str, List[Dict]] = {}
        self.current_emotion = EmotionState()
        self._verify_pending = False
        self._history_restored: set = set()  # 记录已恢复历史的 uid，防重复
        self._history_lock = threading.RLock()  # 保护 conversation_history 并发访问

        # 注入 MemoryStore 到 tool 系统，供 search_memories_by_date 使用
        try:
            from engine.tools import set_memory_store
            set_memory_store(memory_manager.store)
        except Exception:
            pass

        if hardware_bridge:
            try:
                from engine.tools import set_bridge
                set_bridge(hardware_bridge)
            except Exception:
                pass

    def _log(self, tag: str, content: str):
        if self.verbose:
            print(f"\n{'─'*50}")
            print(f"[A层·{tag}] {content}")

    # ── 缓存友好的提示词拼装 ──────────────────────────
    def _shared_system(self, call_rules: str = "", channel_hints: str = "",
                       include_lang: bool = False) -> str:
        """所有调用共用的 system 开头：逐字稳定，跨调用/跨轮命中缓存。

        只允许放不随轮次变化的内容；时间、情绪、记忆、历史一律放到 user 消息里。
        include_lang 只在最终回应时开启，避免语言指令影响 JSON 字段。
        """
        parts = [
            f"你是{self.personality.name}，一个有真实身体和生活的普通人，不是AI。",
            self.personality.to_prompt_description(),
            GENERAL_RULES,
        ]
        if channel_hints:
            parts.append(channel_hints)
        if include_lang:
            try:
                from engine.i18n import get_system_lang_instruction
                lang = get_system_lang_instruction()
                if lang:
                    parts.append(lang)
            except Exception:
                pass
        if call_rules:
            parts.append(call_rules)
        return "\n\n".join(p for p in parts if p)

    def _channel_hints(self, channel: str) -> str:
        """渠道场景与能力提示：同一渠道内稳定，放在 system 里可缓存"""
        if not channel:
            return ""
        parts = []
        scene = CHANNEL_SCENE.get(channel)
        if scene:
            scene_text = f"【你此刻的聊天场景】\n{scene}"
            cap = CHANNEL_CAPS.get(channel)
            if cap:
                voice_on = False
                try:
                    from desktop.config import load_config as _lc_scene
                    _scene_cfg = _lc_scene() or {}
                    _voice_key = ("wecom_voice_enable" if channel == "wecom"
                                  else "qq_voice_enable")
                    voice_on = bool(_scene_cfg.get(_voice_key))
                except Exception:
                    pass
                scene_text += cap.format(voice="、语音" if voice_on else "")
            scene_text += (
                "\n（这是你真实的聊天场景，自然地按这个软件的方式说话，"
                "不必向对方解释。）"
            )
            parts.append(scene_text)

        if channel == "qq":
            try:
                from desktop.config import load_config
                _style = str((load_config() or {}).get("qq_reply_length") or "normal")
            except Exception:
                _style = str(self._get_config("qq_reply_length", "normal") or "normal")
            _len_hint = QQ_LENGTH_HINTS.get(_style, QQ_LENGTH_HINTS["normal"])
            parts.append(QQ_FACE_HINT)
            parts.append(_len_hint)
            try:
                from desktop.config import load_config as _lc
                if bool((_lc() or {}).get("qq_voice_enable")):
                    parts.append(QQ_VOICE_HINT)
            except Exception:
                pass
        return "\n\n".join(parts)

    def _describe_visual_memory(self, mem) -> str:
        """把一条视觉记忆的完整精细字段拼接成可读文本，用于注入 prompt。

        保留对象、人物动作、事件、置信度等精细度，与「发图片附件」一致，
        而非只给一句 description 摘要。
        """
        parts = []
        cam_id = getattr(mem, "camera_id", "") or ""
        if cam_id and cam_id != "default":
            cam_label = getattr(mem, "camera_name", "") or cam_id
            parts.append(f"来源摄像头: {cam_label} ({cam_id})")
        parts.append(f"描述: {getattr(mem, 'description', '')}")
        objs = getattr(mem, "objects", None) or []
        if objs:
            names = []
            for o in objs[:5]:
                label = o.get("label") if isinstance(o, dict) else str(o)
                state = (o.get("state") if isinstance(o, dict) else "")
                names.append(f"{label}{('('+state+')') if state else ''}")
            parts.append(f"物体: {', '.join(names)}")
        persons = getattr(mem, "persons", None) or []
        if persons:
            acts = []
            for p in persons[:3]:
                if isinstance(p, dict):
                    acts.append(f"{p.get('name', p.get('id', '?'))} 正在{p.get('action', '')}")
                else:
                    acts.append(str(p))
            parts.append(f"人物: {'；'.join(acts)}")
        ev = getattr(mem, "event_summary", "")
        if ev:
            parts.append(f"事件: {ev}")
        conf = getattr(mem, "vision_confidence", 0)
        if conf:
            parts.append(f"置信度: {conf:.2f}")
        return "\n".join(x for x in parts if x)

    def _get_history(self, uid: str = "default") -> List[Dict]:
        """获取指定用户的对话历史，不存在则初始化空列表（线程安全）"""
        with self._history_lock:
            if uid not in self.conversation_history:
                self.conversation_history[uid] = []
            return self.conversation_history[uid]

    @staticmethod
    def _fmt_history_stamp(msg: Dict) -> str:
        """把历史消息的时间戳格式化为 [月-日 时:分]，无时间戳时返回空串"""
        ts = str(msg.get("ts") or "")
        if not ts:
            return ""
        try:
            return f"[{datetime.fromisoformat(ts).strftime('%m-%d %H:%M')}] "
        except Exception:
            return ""

    def append_to_history(self, role: str, content: str, uid: str = None) -> None:
        """供外部（如 main.py 的主动消息/定时/图片）安全追加对话历史。
        uid 为 None 时取当前登录用户，否则用 default。"""
        if uid is None:
            uid = (self.auth.user_id if self.auth and self.auth.is_verified()
                   else "default")
        with self._history_lock:
            history = self._get_history(uid)
            history.append({"role": role, "content": content,
                            "ts": datetime.now().isoformat()})
            if len(history) > HISTORY_STORE_LIMIT:
                self.conversation_history[uid] = history[-HISTORY_TRIM_TO:]

    def append_turn_to_history(self, user_input: str, response: str, uid: str = None,
                               user_name: str = "") -> None:
        """一次追加一轮对话（用户消息+AI回复），保证原子性。
        用 RLock 避免多线程下 user/assistant 消息交叉。
        user_name 记录该条消息来自哪个渠道身份，跨渠道合并时不混淆。"""
        if uid is None:
            uid = (self.auth.user_id if self.auth and self.auth.is_verified()
                   else "default")
        with self._history_lock:
            history = self._get_history(uid)
            _now = datetime.now().isoformat()
            history.append({"role": "user", "content": user_input,
                            "user_name": user_name or "", "ts": _now})
            history.append({"role": "assistant", "content": response, "ts": _now})
            if len(history) > HISTORY_STORE_LIMIT:
                self.conversation_history[uid] = history[-HISTORY_TRIM_TO:]

    def _restore_recent_conversation(self, user_id: str = "default", user_name: str = "",
                                     uid_set=None):
        """从 interactions 表恢复最近对话到 conversation_history（按用户隔离，每个 uid 只恢复一次）

        延迟到 process() 中拿到真实 user_id 后才调用，避免 __init__ 时身份未知。
        uid_set 为该人名下全部账号，传入时一起合并恢复。
        """
        if user_id in self._history_restored:
            return
        self._history_restored.add(user_id)
        try:
            rows = self.memory.store.get_recent_interactions(
                limit=10, user_id=uid_set or user_id)
            history = self._get_history(user_id)
            for row in reversed(rows):
                row_ts = str(row[2]) if len(row) > 2 and row[2] else ""
                # 跨渠道合并时标注来源，避免 AI 把别的渠道说的话当成本轮上下文
                row_uid = str(row[3]) if len(row) > 3 and row[3] else ""
                row_uname = str(row[4]) if len(row) > 4 and row[4] else ""
                _src = uid_channel(row_uid)
                _uname = row_uname or user_name or user_id
                if _src:
                    _uname = f"{_uname}（{_src}）"
                if row[0]:
                    history.append({
                        "role": "user", "content": row[0],
                        "user_name": _uname,
                        "ts": row_ts,
                    })
                if row[1]:
                    history.append({
                        "role": "assistant", "content": row[1],
                        "ts": row_ts,
                    })
            if rows:
                self._log("启动", f"已恢复 {len(rows)} 条对话上下文 (user={user_name or user_id})")
        except Exception:
            pass  # 首次启动无数据，静默跳过

    def _format_time_gap(self, user_id: str = "default") -> str:
        """计算距离上次用户发言的时间差，返回自然语言提示"""
        try:
            from datetime import datetime as _dt
            import sqlite3
            clause, params = uid_filter(user_id)
            where = f"WHERE {clause}" if clause else ""
            with sqlite3.connect(self.memory.store.db_path) as conn:
                ts = conn.execute(
                    f"SELECT timestamp FROM interactions {where} "
                    "ORDER BY timestamp DESC LIMIT 1",
                    params
                ).fetchone()
            if not ts or not ts[0]:
                return ""
            last_time = _dt.fromisoformat(ts[0])
            now = _dt.now()
            delta = now - last_time
            if delta.total_seconds() < 300:  # 5分钟内不提示
                return ""
            if delta.days >= 7:
                return f"（距离上次和你聊天已经过去 {delta.days//7} 周 {delta.days%7} 天了）"
            if delta.days >= 1:
                return f"（距离上次和你聊天已经过去 {delta.days} 天 {delta.seconds//3600} 小时了）"
            if delta.seconds >= 3600:
                return f"（距离上次和你聊天已经过去 {delta.seconds//3600} 小时 {delta.seconds%3600//60} 分钟了）"
            return f"（距离上次和你聊天已经过去 {delta.seconds//60} 分钟了）"
        except Exception:
            return ""

    def _recent_proactive_context(self, uid: str, max_age_min: int = 30) -> str:
        """取最近一条主动消息，供手机端回复时自动关联

        桌面端有“已回复”勾选会显式设置 _proactive_context；
        QQ/企微/飞书没有勾选，用时间窗口兜底，避免记忆里只剩一句“好啊”。
        """
        try:
            history = self._get_history(uid)
            cutoff = datetime.now() - timedelta(minutes=max_age_min)
            for msg in reversed(history[-8:]):
                role = msg.get("role")
                if role == "user":
                    return ""   # 主动消息之后已有用户发言，说明关联过了
                if role != "assistant":
                    continue
                content = (msg.get("content") or "").strip()
                if not content.startswith(("[我主动发送的消息]", "[我主动分享的图片]")):
                    continue
                try:
                    ts = datetime.fromisoformat(msg.get("ts", ""))
                except Exception:
                    return ""
                if ts < cutoff:
                    return ""
                return strip_internal_markers(content).strip()
            return ""
        except Exception:
            return ""

    def process(self, user_input: str, override_uid: str = "",
                override_uname: str = "", channel: str = "",
                extra_context: str = "", role: str = "") -> Dict[str, Any]:
        """完整交互流水线 v3
        override_uid / override_uname: 外部渠道（如企业微信）传入的用户身份覆盖
        channel: 渠道标识（qq/lark/wecom/web），用于注入该渠道可用的表达方式
        extra_context: 只用于本次推理的附加背景（如 QQ 群聊旁听），不写入记忆与历史
        role: owner=管理员/关联账号（不受限），guest=访客（沙箱+工具白名单），空=自动判断
        """
        interaction_id = str(uuid.uuid4())[:8]

        # 激活与当前话题相关的经历认知（更新 last_activated）
        if self.growth:
            try:
                self.growth.cognition.touch_matching(user_input)
            except Exception:
                pass

        # ── 提前构建生活上下文（感知层也需要知道自己的身体和生活）──
        # 硬件模式：用真实传感器+视觉记忆替代 SimLife
        # 屏幕模式：用 SimLife 虚拟生活状态
        is_guest  = self.auth and self.auth.is_guest()
        # 支持外部渠道身份覆盖（企业微信等）
        if override_uid:
            current_uid = override_uid
            current_user_name = override_uname or override_uid
            is_guest = False
        else:
            current_uid = (self.auth.user_id if self.auth and self.auth.is_verified()
                           else "default")
            current_user_name = (self.auth.current_name if self.auth and self.auth.is_verified()
                                 else "访客")

        # ── 跨渠道身份合并：解析主身份与全部账号 ──
        canonical_uid = current_uid
        uid_set = [current_uid]
        if self.identity:
            try:
                canonical_uid = self.identity.person_of(current_uid)
                uid_set = self.identity.uid_set(canonical_uid)
            except Exception:
                pass
        # 已绑定同一人时，在提示词里明确告知，避免 AI 把两个账号当成两个人
        prompt_user_name = current_user_name
        if canonical_uid != current_uid:
            prompt_user_name = f"{current_user_name}（与另一账号是同一人，共享记忆）"

        # 记录活跃时间：桌面 / 网页 / QQ / 企微 / 飞书共用同一份，供空闲主动发言判断
        try:
            proactive.mark_user_activity(canonical_uid)
        except Exception:
            pass

        # ── 工具权限作用域 ──
        # 管理员/关联账号不受限；未绑定的外部账号按访客处理（独立沙箱+工具白名单）
        _role = str(role or "").strip().lower()
        if _role not in ("owner", "guest"):
            if override_uid:
                _role = "owner" if canonical_uid != current_uid else "guest"
            else:
                _role = "owner"
        tool_scope.set_scope(_role, canonical_uid)

        # 预处理：图片/文件附件（放在 scope 之后，访客只能读自己的沙箱/统一收件箱）
        user_input, file_context, attachment_path = self._preprocess_attachment(user_input)
        self._log("输入", user_input[:100])

        # 延迟恢复对话上下文（按主身份合并所有渠道的历史）
        self._restore_recent_conversation(
            user_id=canonical_uid, user_name=current_user_name, uid_set=uid_set)

        # 让工具也能按同一身份范围查记忆（如按日期回忆）
        try:
            from engine.tools import set_memory_scope
            set_memory_scope(uid_set)
        except Exception:
            pass

        # ── 视觉触发：用户提到视觉相关话题时，实时拉取摄像头 ──
        _vision_keywords = ("看见", "看到", "摄像头", "视觉", "眼前", "画面",
                            "能不能看", "能看", "看到我", "看到什么")
        live_vision_detail = ""   # 本帧精细识别结果，供注入
        if self.bridge and any(kw in user_input for kw in _vision_keywords):
            try:
                if hasattr(self.bridge, "capture_scene"):
                    result = self.bridge.capture_scene(
                        camera_id=None, force=True, text=user_input)
                else:
                    from hardware.vision_pipeline import VisionPipeline
                    _vp = VisionPipeline()
                    result = _vp.run_once(
                        force=True, on_frame=self.bridge.note_camera_frame)
                if result:
                    live_vision_detail = self._describe_visual_memory(result)
                    cam = getattr(result, "camera_name", "") or getattr(result, "camera_id", "")
                    cam_tag = f"[{cam}] " if cam else ""
                    self._log("视觉触发", f"{cam_tag}实时精细分析完成: {result.description[:60]}")
                else:
                    self._log("视觉触发", "实时分析无结果")
            except Exception as e:
                self._log("视觉触发", f"实时分析失败: {e}")
        simlife_context = ""
        # 只有真实传感器/真实视觉才算"真实感知"，模拟数据不算
        has_real_vision = False

        if self.bridge:
            camera_live = False
            vm_summary = ""
            try:
                camera_live = self.bridge.has_live_camera()
                # 只注入最近 30 分钟的画面；摄像头离线时放宽到 15 分钟内的记忆
                vm_summary = self.bridge.get_recent_vision(
                    limit=3, max_age=1800 if camera_live else 900)
            except Exception:
                pass

            sensor_text = ""
            try:
                sensor_text = self.bridge.get_current_sensor_text(real_only=True)
            except Exception:
                pass

            parts = []
            if sensor_text:
                parts.append(f"【你的真实身体状态】\n{sensor_text}")
            if live_vision_detail:
                # 用户刚问「看看摄像头」：用本帧完整精细识别，而非历史记忆摘要
                parts.append(f"【你此刻看到的真实画面】\n{live_vision_detail}")
            elif vm_summary:
                parts.append(f"【你此刻看到的真实画面】\n{vm_summary}")

            if parts:
                has_real_vision = True
                simlife_context = "\n\n".join(parts)
                simlife_context += (
                    "\n\n（你是一个有真实感知的个体，以上是你的传感器和摄像头实时数据。"
                    "你不是AI，你正在真实世界中感知和行动。"
                    "你可以直接描述你看到的东西。）"
                )
                self._log("真实感知", f"视觉+传感器已注入 ({len(simlife_context)}字)")
            else:
                self._log("真实感知", "无真实传感器/视觉数据，回退到 SimLife")

        if not has_real_vision and self.simlife:
            # ── 无真实视觉：SimLife 虚拟生活 ──
            try:
                simlife_context = self.simlife.format_for_prompt()
                if not simlife_context:
                    self._log("SimLife", "format_for_prompt() 返回空")
                else:
                    try:
                        profile = self.simlife._read_user_profile()
                        if profile and profile.get("entered"):
                            self.simlife_mode = True
                    except Exception:
                        pass

                    if self.simlife_mode:
                        simlife_context += (
                            "\n\n【面对面场景】用户此刻就在你身边，"
                            "你正在和用户面对面交谈。"
                            "用自然的方式回应，就像现实中朋友见面一样，"
                            "可以描述周围环境、自己的状态，让用户感受到身临其境。"
                        )
                        self._log("SimLife", f"场景模式已开启 ({len(simlife_context)}字)")
                    else:
                        self._log("SimLife", f"生活状态已读取 ({len(simlife_context)}字)，场景模式关闭")
            except Exception as e:
                self._log("SimLife", f"读取失败: {e}")
        elif not has_real_vision:
            self._log("SimLife", "simlife_client 未初始化 (None)")

        # 无真实感知、也无可用生活状态时：至少用设备本地时间兜底，避免时间凭空乱编
        if not has_real_vision and not simlife_context:
            _now = datetime.now()
            _h = _now.hour
            _period = ("凌晨" if _h < 5 else "清晨" if _h < 8 else
                       "上午" if _h < 12 else "中午" if _h < 14 else
                       "下午" if _h < 18 else "傍晚" if _h < 19 else
                       "晚上" if _h < 23 else "深夜")
            simlife_context = (
                f"【当前真实时间（设备本地时间）】{_now.strftime('%Y年%m月%d日 %H:%M')}，{_period}。\n"
                "你现在没有可用的摄像头或传感器数据，以上时间是你此刻唯一可信的时间锚点。"
            )
            self._log("时间兜底", f"无真实感知且无生活状态，注入设备时间 {_now:%H:%M}")

        # 渠道场景/能力统一放进 system（同一渠道内稳定，可缓存）
        channel_hints = self._channel_hints(channel)

        # ① 感知（两步：先自我感知，再感知用户）
        perception = self._perceive(user_input, simlife_context=simlife_context,
                                    channel_hints=channel_hints)
        emotion = EmotionState(
            primary=EmotionType.from_str(
                perception.get("emotion", {}).get("primary", "neutral")
            ),
            secondary=EmotionType.from_str(perception["emotion"]["secondary"])
                if perception.get("emotion", {}).get("secondary") else None,
            intensity=perception.get("emotion", {}).get("intensity", 0.3),
            valence=perception.get("emotion", {}).get("valence", 0.0)
        )
        self.current_emotion = emotion
        task_type = perception.get("task_type", "chat")
        # 兜底：不管模型怎么分类，明显产出/操作型指令强制判为 task（不依赖模型 JSON）
        _TASK_SIGNALS = ("生成", "做成", "创建", "制作", "做一份", "做一个", "做一页",
                         "重新发", "发给我", "发我", "发给", "发送", "上传", "下载",
                         "文件", "PPT", "ppt", "pptx", "文档", "表格", "xlsx", "docx",
                         "pdf", "报告", "图片", "压缩", "截图", "搜索", "查询", "整理",
                         "修改", "脚本", "代码", "网页")
        if any(sig in user_input for sig in _TASK_SIGNALS):
            task_type = "task"
        # 复杂度兜底：模型没给就按 complex 处理（宁多想不少想）
        if not perception.get("complexity"):
            perception["complexity"] = "complex"
        self._log(
            "感知",
            f"情绪={emotion.primary.value}({emotion.intensity:.2f}) | "
            f"任务={task_type} | 复杂度={perception.get('complexity', '?')} | "
            f"{perception.get('initial_thoughts','')}"
        )

        # ② 记忆检索（两阶段：大纲→定向展开）
        # 游客模式下不检索私人记忆
        retrieved_ids  = []
        memory_context = "（本次无需检索历史记忆）"
        search_results = {}  # 默认空值，防止 needs_deep_memory=False 时未赋值

        # 涉及历史回溯的提问强制检索记忆（即使 LLM 判断不需要）
        _memory_hint_words = ("几号", "什么时候", "之前", "上次", "以前", "还记得", "记得吗",
                              "聊过", "说过", "提过", "讨论过", "问过", "我们", "记录")
        if not is_guest and not perception.get("needs_deep_memory", True):
            if any(w in user_input for w in _memory_hint_words):
                self._log("记忆", f"检测到历史回溯关键词，强制检索记忆")
                perception["needs_deep_memory"] = True

        memory_mode = "跳过" if is_guest else "未检索"
        if not is_guest and perception.get("needs_deep_memory", True):
            search_results = self.memory.hierarchical_search(
                user_input,
                summary_k=MEMORY_SUMMARY_K,
                outline_k=MEMORY_OUTLINE_K,
                detail_k=MEMORY_DETAIL_K,
                user_id=uid_set,
            )
            memory_context = self.memory.format_for_prompt(search_results)
            memory_mode = "完整"
        elif not is_guest and self._worth_light_recall(user_input):
            # 感知判“无需深度检索”时，仍做一次只查大纲的轻量回忆：
            # 否则简单对话永远检索到 0 条，存进去的记忆也永远不会被想起。
            _light = self.memory.store.search_by_level(
                user_input, MemoryLevel.SUMMARY,
                top_k=MEMORY_LIGHT_K, user_id=uid_set,
            )
            if _light:
                search_results = {"summary": _light, "outline": [], "detail": [],
                                  "directed_expand": [], "ripples": []}
                memory_context = self.memory.format_for_prompt(search_results)
            memory_mode = "轻量"

        # 附件内容注入（图片识别结果 / 文件内容）
        if file_context:
            memory_context = file_context + "\n\n" + memory_context

        # ── 构建上下文（拆分稳定性：稳定画像在前，易变状态在后）──
        # stable_profile：用户画像 + 经历认知，几轮才变一次
        # volatile_state：SimLife 生活状态，每轮都可能变
        stable_profile = ""
        volatile_state = simlife_context or ""

        # 用户画像上下文（游客模式下屏蔽，按 user_id 加载）
        if not is_guest and self.profile:
            # 动态切换画像的 user_id（统一用主身份，跨渠道共用一份画像）
            self.profile.user_id = canonical_uid
            user_profile_text = self.profile.format_for_prompt()
            if user_profile_text:
                stable_profile = user_profile_text
            anomaly = self.profile.check_anomaly({
                "emotion": emotion.to_dict(),
                "topic_tags": perception.get("topic_tags", [])
            })
            if anomaly:
                self._log("画像", f"⚠️ 检测到反常：{anomaly.description}")
            if self.profile.should_verify_identity() and not self._verify_pending:
                self._verify_pending = True
                self._log("画像", "触发身份验证")

        # 经历认知注入（不受身份限制，是AGI自身的认知）
        cognition_context = ""
        if self.cognition:
            cognition_context = self.cognition.format_for_prompt()
            if cognition_context:
                stable_profile = (cognition_context + "\n\n" + stable_profile).strip()

        # 游客模式：注入安全限制提示
        if is_guest and self.auth:
            guest_notice = self.auth.guest_system_prompt()
            stable_profile = (guest_notice + "\n\n" + stable_profile).strip()

        # 统计检索到的记忆数量
        total = 0
        for lv in ("summary", "outline", "detail"):
            if lv in search_results:
                for node, _ in search_results[lv]:
                    retrieved_ids.append(node.id)
                    self.memory.store.update_access(node.id)
                    total += 1

        # 关联涟漪的记忆也更新访问
        for r in search_results.get("ripples", []):
            retrieved_ids.append(r.triggered_memory_id)

        self._log(
            "记忆",
            f"{memory_mode}检索 {total} 条（大纲{len(search_results.get('summary',[]))}+"
            f"细纲{len(search_results.get('outline',[]))}+"
            f"细节{len(search_results.get('detail',[]))}+"
            f"涟漪{len(search_results.get('ripples',[]))}）"
        )

        # ③ 推理（感知层决定是否需要深度思考）
        thinking_mode = self._get_config("thinking_mode", "auto")  # auto / always_on / always_off
        perception_complexity = perception.get("complexity", "complex")
        reasoning = self._reason(
            user_input, emotion, memory_context, task_type,
            stable_profile, current_uid=current_uid,
            history_uid=canonical_uid, uid_scope=uid_set,
            current_user_name=prompt_user_name,
            thinking_mode=thinking_mode,
            complexity=perception_complexity,
            group_context=extra_context,
            volatile_state=volatile_state,
            channel_hints=channel_hints,
        )
        did_think = self._should_think(thinking_mode, perception_complexity, task_type)
        think_tag = "⏱️思考模式" if did_think else "⚡快速模式"
        self._log("推理", f"{think_tag} | {reasoning.get('inner_reasoning', '')}")

        storage_decision = reasoning.get("storage_decision") or {}
        # 用户点名具体工具 → 强制 A 层开启工具并命令 B 层必须用该工具
        forced_tool = self._detect_named_tool(user_input)
        if forced_tool:
            self._log("工具", f"用户点名工具 → 强制 B 层使用 {forced_tool}")
        need_tools = (
            reasoning.get("need_tools", False)
            or task_type == "task"
            or forced_tool is not None
        )

        # ④ 工具执行
        tool_result_section = ""
        tool_steps  = []
        tools_used  = []
        delivery_markers = []   # 系统确定性补进最终回复的交付标记

        # ── B 层执行 ──
        if need_tools:
            tool_task = reasoning.get("tool_task") or user_input
            if forced_tool:
                tool_task = (
                    f"必须先使用工具 {forced_tool} 完成用户要求的核心任务，"
                    f"不得用其他工具替代它；{forced_tool} 完成后，"
                    f"可以且应当使用其他工具检查、验证产物（读取文件、运行测试、查看 git diff 等）。\n"
                    f"用户原话：{user_input}\n"
                    f"（这是用户点名指定的工具，必须实际调用，回答必须基于它的真实返回结果）"
                )

            # 检测用户是否要把"刚才的对话内容"传给工具（保存/转PDF/翻译/总结等）
            _content_transfer_keywords = (
                "保存", "存下来", "存一下", "记录", "记下来",
                "转成", "生成pdf", "生成doc", "写成文件",
                "翻译", "总结", "整理",
            )
            _need_recent_content = any(
                kw in user_input.lower() for kw in _content_transfer_keywords
            )
            _cur_history = self._get_history(canonical_uid)
            if _need_recent_content and _cur_history:
                # 取最近 1-2 条 AI 回复，作为要操作的内容
                recent_ai_msgs = [
                    m["content"] for m in _cur_history[-6:]
                    if m["role"] == "assistant"
                ]
                if recent_ai_msgs:
                    latest_content = recent_ai_msgs[-1][:2000]
                    tool_task = (
                        f"{tool_task}\n\n"
                        f"用户要操作的内容是最近AI的回复，如下：\n"
                        f"---内容开始---\n{latest_content}\n---内容结束---"
                    )
                    self._log("工具", f"检测到内容传递意图，已附加最近AI回复（{len(latest_content)}字）")

            self._log("工具", f"启动：{tool_task[:80]}")
            context = (
                f"执行者性格：{self.personality.speech_style}\n"
                f"任务背景：{memory_context[:500]}"
            )
            # 明确告诉 B 层附件的真实路径（工具需要它，不能只靠截断的上下文猜）
            if attachment_path:
                context += f"\n附件文件路径：{attachment_path}"

            # 技能参考提示（阶段3）：命中历史同类任务则追加，仅供参考不强制
            if self.skill_store is not None:
                try:
                    _skill_hint = self.skill_store.match(tool_task)
                    if _skill_hint:
                        context += f"\n\n【历史经验参考】\n{_skill_hint}"
                        self._log("技能", "命中历史技能参考")
                except Exception:
                    pass

            # 工具/文档生成类任务给足输出余量，避免长推理被截断
            _max_tokens = 16384

            exec_result = self.b.execute_task(
                task=tool_task, context=context, use_tools=True,
                max_tokens=_max_tokens, user_input=user_input,
                required_tool=forced_tool,
            )
            tool_steps  = exec_result.get("steps", [])
            tools_used  = exec_result.get("tools_used", [])

            # ── 工具结果：若收尾汇总失败(API调用失败)，回退到已成功步骤的真实结果 ──
            res_txt = self._exec_safe_result(exec_result, tool_steps)

            # ── 软上限·全自动续跑：中间有进展但没搞完 → 自动追加预算继续，不浪费战果 ──
            _AUTO_CONTINUE_BUDGET = 2
            _cont_rounds = 0
            while (
                not exec_result.get("success")
                and exec_result.get("exhausted")
                and tool_steps
                and res_txt and not res_txt.startswith("API调用失败")
                and _cont_rounds < _AUTO_CONTINUE_BUDGET
            ):
                _cont_rounds += 1
                self._log("续跑", f"前方步骤未达目标且有进展，自动续跑第 {_cont_rounds}/{_AUTO_CONTINUE_BUDGET} 轮")
                _cont_task = (
                    f"任务尚未完成，请基于已有进展继续执行，尽快产出最终交付物。\n"
                    f"【原始目标】{tool_task}\n"
                    f"【已完成动作与中间结果】\n{self._mid_steps_summary(tool_steps)}\n"
                    f"【续跑要求】先检查上面已完成步骤和产物路径，只补齐缺失部分；"
                    f"禁止重复已完成动作、禁止重新委派同一任务，也不要重新规划整件事。"
                    f"如果现有产物已满足原目标，直接汇报并结束。"
                )
                exec_result = self.b.execute_task(
                    task=_cont_task, context=context, use_tools=True,
                    max_tokens=_max_tokens, user_input=user_input,
                    required_tool=(forced_tool if forced_tool not in tools_used else None),
                    prior_steps=tool_steps,
                )
                tool_steps  = tool_steps + exec_result.get("steps", [])
                tools_used  = tools_used + exec_result.get("tools_used", [])
                res_txt = self._exec_safe_result(exec_result, tool_steps)

            if not exec_result.get("success"):
                tool_result_section = (
                    f"\n⚠️ 你亲手执行了这个操作，但没有成功。"
                    f"你必须用第一人称如实告诉用户发生了什么，不要假装没有尝试过，"
                    f"也不要把责任推给“助手”或让用户自己去做。\n"
                    f"问题详情：{exec_result.get('result', '未知错误')[:1500]}\n"
                    f"已完成步骤：{len(tool_steps)} 步\n"
                )
                # 即便整体未成功，若回退到真实结果，也要如实用上，别浪费战果
                if res_txt and not res_txt.startswith("API调用失败") and \
                        exec_result.get('result', '').startswith('API调用失败'):
                    tool_result_section += f"其中可用的真实结果：\n{res_txt[:1500]}\n"
                self._log("工具结果", f"未完全成功，{len(tool_steps)} 步")
            elif res_txt:
                tool_result_section = (
                    f"\n⚠️ 这是你自己刚亲手完成的操作，结果如下（不是用户做的，也不是别的助手做的）。"
                    f"你必须用第一人称基于这个真实结果回应用户，不要忽略、否认或把功劳推给别人。\n"
                    f"执行结果：\n{res_txt[:1500]}\n"
                )
                self._log("工具结果", res_txt[:200])

            if tools_used and storage_decision.get("should_store", True):
                storage_decision["what_to_remember"] = (
                    storage_decision.get("what_to_remember", "") +
                    f"\n[工具操作：{', '.join(tools_used)}]"
                )
                storage_decision["importance"] = max(
                    storage_decision.get("importance", 0.5), 0.6
                )

            # ── 技能沉淀（阶段3）：连续多工具且成功的任务 → 可复用技能 ──
            if exec_result.get("success") and self.skill_store is not None:
                try:
                    self.skill_store.record_success(tool_task, tool_steps)
                except Exception:
                    pass

            # ── 文件/图片交付：拷贝到 Web 可下载目录，并打标记让飞书/Web 发送 ──
            try:
                from pathlib import Path as _Path
                import shutil
                download_dir = tool_scope.delivery_dir()
                _FILE_TYPES = ("docx", "xlsx", "pptx", "pdf", "txt", "md",
                               "csv", "json", "html", "zip")
                _IMG_TYPES = ("png", "jpg", "jpeg", "webp", "gif", "image")
                _VIDEO_TYPES = ("mp4", "mov", "webm", "avi", "mkv", "video")
                _published_names = set()

                def _publish(src, kind):
                    nonlocal tool_result_section
                    src = _Path(str(src))
                    if not src.exists():
                        return
                    if src.name in _published_names:
                        return
                    dst = download_dir / src.name
                    try:
                        if dst.resolve() != src.resolve():
                            shutil.copy2(str(src), str(dst))
                    except Exception as _ce:
                        self._log("图/文件", f"拷贝失败: {_ce}")
                    if not dst.exists():
                        self._log("图/文件", f"交付文件不存在，跳过: {dst}")
                        tool_result_section += (
                            f"\n（交付失败：{src.name} 未能保存到交付目录）")
                        return
                    _published_names.add(src.name)
                    rel = tool_scope.delivery_relpath(src.name)
                    if kind == "img":
                        marker = f"[image:{rel}:{rel}]"
                        tool_result_section += f"\n{marker}"
                        delivery_markers.append(marker)
                        self._log("图片", f"已发布: {rel}")
                    elif kind == "video":
                        marker = f"[video:{rel}:{rel}]"
                        tool_result_section += f"\n视频已生成：\n{marker}"
                        delivery_markers.append(marker)
                        self._log("视频", f"已发布: {rel}")
                    else:
                        marker = f"[download:{rel}:{src.name}]"
                        tool_result_section += (
                            f"\n文件已生成，用户可通过以下链接下载："
                            f"\n{marker}"
                        )
                        delivery_markers.append(marker)
                        self._log("文件", f"已发布: {src.name}")

                for step in tool_steps:
                    step_result = step.get("result", {}) if isinstance(step, dict) else {}
                    if not isinstance(step_result, dict):
                        continue
                    file_path = step_result.get("path", "")
                    file_type = step_result.get("type", "") or ""
                    # write_file 等工具不返回 type，按扩展名推断，避免文件不被交付
                    if not file_type and file_path:
                        file_type = _Path(str(file_path)).suffix.lower().lstrip(".")
                    images = step_result.get("images", []) or []
                    image_path = step_result.get("image_path", "")
                    if file_path and file_type in _FILE_TYPES:
                        _publish(file_path, "file")
                    # create_zip 等工具可能一次交付多个文件/分卷
                    for extra_path in (step_result.get("paths") or []):
                        if isinstance(extra_path, str) and extra_path:
                            _publish(extra_path, "file")
                    if file_path and file_type in _IMG_TYPES:
                        _publish(file_path, "img")
                    if file_path and file_type in _VIDEO_TYPES:
                        _publish(file_path, "video")
                    # generate_image / generate_image_comfy 只返回 image_path，
                    # 发布环节必须单独处理，否则图片不会进入待交付队列。
                    if image_path and not isinstance(image_path, (list, dict)):
                        _publish(image_path, "img")
                    for img in images:
                        if isinstance(img, dict):
                            img = img.get("path", "")
                        if img:
                            _publish(img, "img")
            except Exception as _fe:
                self._log("图/文件", f"交付失败: {_fe}")

            # ── PPT/PDF 交付前视觉自检（仅当配置了多模态模型；失败一律静默）───────────
            try:
                from pathlib import Path as _P2
                try:
                    import fitz as _fitz
                except Exception:
                    _fitz = None
                try:
                    from engine.vision_client import create_vision_client as _mkvision
                    _vision = _mkvision()
                except Exception:
                    _vision = None
                if _vision is not None:
                    _checked_artifacts = set()
                    _checked_previews  = set()
                    for _step in tool_steps:
                        _sr = _step.get("result", {}) if isinstance(_step, dict) else {}
                        if not isinstance(_sr, dict):
                            continue
                        _fp = _sr.get("path", "")
                        _ft = (_sr.get("type", "") or "").lower()
                        if not _fp or _ft not in ("pptx", "pdf") or _fp in _checked_artifacts:
                            continue
                        _checked_artifacts.add(_fp)
                        _preview = None
                        _new_preview = False
                        if _ft == "pdf":
                            try:
                                from engine.pdf_annotate import annotate_pdf as _apdf
                                _pdir = download_dir / ("_visual_" + _P2(_fp).stem)
                                _pdir.mkdir(parents=True, exist_ok=True)
                                _rr = _apdf(_fp, str(_pdir), marks=None, page_nums=[1])
                                if _rr.get("ok") and _rr.get("images"):
                                    _preview = _rr["images"][0]
                                    _new_preview = True
                            except Exception:
                                _preview = None
                        else:  # pptx：优先复用工具已生成的预览图（若有）
                            for _s2 in tool_steps:
                                _r2 = _s2.get("result", {}) if isinstance(_s2, dict) else {}
                                if not isinstance(_r2, dict):
                                    continue
                                for _im in (_r2.get("images") or []):
                                    _pim = _im.get("path", "") if isinstance(_im, dict) else str(_im)
                                    if _pim and _pim not in _checked_previews:
                                        _preview = _pim
                                        break
                                if _preview:
                                    break
                        if not _preview or _preview in _checked_previews:
                            continue
                        _checked_previews.add(_preview)
                        try:
                            _vc = _vision.analyze(
                                _preview,
                                "这是待交付文档的预览图。请检查版式：文字是否溢出边界/被裁切、元素是否重叠、是否有大片空白异常。"
                                "如发现问题，指出具体位置；如无问题，回复'无问题'。"
                            )
                            _txt = _vc if isinstance(_vc, str) else (
                                _vc.get("text") or _vc.get("description")
                                or _vc.get("content") or str(_vc)
                            )
                            _txt = str(_txt).strip()[:400]
                            _short = _txt if len(_txt) < 80 else _txt[:77] + "..."
                            if _new_preview:
                                tool_result_section += f"\n[image:{_P2(_preview).name}:{_P2(_preview).name}]"
                            tool_result_section += f"\n🔍 交付物版式自检：{_short}"
                            self._log("视觉自检", _short)
                        except Exception:
                            pass
            except Exception:
                pass

        # ⑤ 生成回应（带完整对话历史）；空回应自动重新生成，最多重试 _RESPONSE_RETRY_MAX 次
        news_section = self._build_news_context()
        response = ""
        for _attempt in range(_RESPONSE_RETRY_MAX + 1):
            try:
                response = self._generate_response(
                    user_input, memory_context,
                    reasoning.get("inner_reasoning", ""),
                    reasoning.get("response_intent", ""),
                    reasoning.get("response_tone", self.personality.speech_style),
                    tool_result_section,
                    profile_context=stable_profile,
                    volatile_state=volatile_state,
                    channel_hints=channel_hints,
                    current_user_name=prompt_user_name,
                    current_user_id=current_uid,
                    history_uid=canonical_uid,
                    news_section=news_section,
                )
            except Exception as e:
                self._log("回应", f"生成失败: {e}")
                response = f"抱歉，我在组织回应时遇到了问题：{e}"
                break
            if response and response.strip():
                if INTERNAL_MARKER_RE.search(response):
                    # 模型偶尔会把历史里的主动消息/定时提醒标记复述进回复。
                    # 这类内容不是给用户的回应，必须丢弃重试，不能发给用户或语音朗读。
                    self._log("回应", "检测到复述内部事件标记，丢弃并重试")
                    response = ""
                    continue
                break  # 拿到正常内容，结束重试
            self._log("回应", f"回应为空值，重新生成正在继续（第{_attempt + 1}次）")
        if response and INTERNAL_MARKER_RE.search(response):
            # 重试后仍有：宁可不发，也不能把内部标记/旧主动消息当回复发出去
            self._log("回应", "重试后仍复述内部事件标记，改用兜底回复")
            response = ""
        if not response or not response.strip():
            # 重试完毕后仍为空，给一句自然兜底，不裸发空消息
            response = f"（张了张嘴，没想出该说什么）"
        # 语音输出状态：A 层在回复末尾标记 [[voice]] 表示这条想用语音发出
        voice_reply = False
        if channel == "qq" and response:
            if re.search(r"\[\[voice\]\]|【语音】|\[语音\]", response):
                voice_reply = True
                response = re.sub(r"\[\[voice\]\]|【语音】|\[语音\]", "", response).strip()
                self._log("语音", "A层选择用语音输出")

        # 交付标记由系统补进回复：模型漏掉时会话里只听到“发了文件”，实际没发
        for marker in delivery_markers:
            rel = marker.split(":", 2)[1]
            # 必须匹配完整标记，不能只看文件名：模型把本地路径/文件名写进正文时，
            # 文件名子串会误判为“已交付”，反而把兜底补标记逻辑屏蔽掉。
            _tag = marker.split(":", 1)[0]
            _pat = re.escape(_tag) + ":" + re.escape(rel) + r":[^\]]+\]"
            if not re.search(_pat, response):
                response = (response.rstrip() + "\n" + marker).strip()
                self._log("交付", f"补回标记: {rel}")
        self._log("回应", response[:200] + ("..." if len(response) > 200 else ""))

        # ⑥ 存储决策（即使回应生成失败也要保存记忆）
        stored_ids = {}
        if is_guest:
            # 游客对话存证（标记 user_id=guest）
            try:
                guest_content = f"[游客对话] 游客用户：{user_input[:200]}"
                stored_ids = self.memory.store_with_hierarchy(
                    content=guest_content,
                    modality=MemoryModality.SEMANTIC,
                    emotion=emotion,
                    importance=0.3,
                    tags=["游客", "存证"] + perception.get("topic_tags", []),
                    source="guest",
                    user_id="guest"
                )
            except Exception:
                pass
            self._log("存储", "游客模式，存证记录")
        elif storage_decision.get("should_store", False):
            content_to_store = storage_decision.get(
                "what_to_remember", f"{current_user_name}：{user_input[:200]}"
            )
            # 原始对话（细节层用），主动消息时前面多拼一句
            proactive_prefix = getattr(self, '_proactive_context', None) or ""
            if proactive_prefix:
                self._proactive_context = None
            elif channel in ("qq", "wecom", "lark", "qqoff"):
                # 移动端没有“已回复”勾选，按时间窗口自动关联最近一条主动消息
                proactive_prefix = (
                    self._recent_proactive_context(canonical_uid)
                    or self._recent_proactive_context(current_uid)
                )
            raw_conversation = (
                f"【背景】{self.personality.name}此前主动说过：{proactive_prefix}\n\n"
                f"{current_user_name}随后发来：{user_input}\n\n"
                f"{self.personality.name}：{response}"
            ) if proactive_prefix else (
                f"{current_user_name}：{user_input}\n\n"
                f"{self.personality.name}：{response}"
            )
            try:
                modality = MemoryModality(storage_decision.get("modality", "semantic"))
            except ValueError:
                modality = MemoryModality.SEMANTIC

            # 实体型标签：为关联网络提供具体实体（人名/地点/时间）的强边素材
            entity_info = self._extract_entity_tags(
                content_to_store, raw_conversation, channel_hints=channel_hints)
            stored_ids = self.memory.store_with_hierarchy(
                content=content_to_store,         # 大纲/细纲用摘要
                raw_content=raw_conversation,      # 细节层用原始对话
                modality=modality,
                emotion=emotion,
                importance=storage_decision.get("importance", 0.5),
                tags=entity_info.get("tags", []),
                source="conversation",
                user_id=current_uid,
                user_name=current_user_name,
                entity_typed=entity_info.get("entities", {}),
            )
            self._log(
                "存储",
                f"{len(stored_ids)} 层 | 重要性={storage_decision.get('importance',0):.1f}"
                f" | {storage_decision.get('reason','')}"
            )
        else:
            # 模型判“不存”，但分数仍 ≥0.2：至少保底一条大纲，避免整轮记忆无痕。
            # 分数 <0.2 视为不值得记（通常是寒暄/确认/极短输入）。
            try:
                _imp = float(storage_decision.get("importance", 0.0) or 0.0)
            except (TypeError, ValueError):
                _imp = 0.0
            if _imp >= 0.2:
                content_to_store = (
                    storage_decision.get("what_to_remember")
                    or f"{current_user_name}：{user_input[:200]}"
                )
                try:
                    modality = MemoryModality(storage_decision.get("modality", "semantic"))
                except ValueError:
                    modality = MemoryModality.SEMANTIC
                proactive_prefix = getattr(self, '_proactive_context', None) or ""
                if proactive_prefix:
                    self._proactive_context = None
                raw_conversation = (
                    f"【背景】{self.personality.name}此前主动说过：{proactive_prefix}\n\n"
                    f"{current_user_name}：{user_input}\n\n"
                    f"{self.personality.name}：{response}"
                ) if proactive_prefix else (
                    f"{current_user_name}：{user_input}\n\n"
                    f"{self.personality.name}：{response}"
                )
                stored_ids = self.memory.store_with_hierarchy(
                    content=content_to_store,
                    raw_content=raw_conversation,
                    modality=modality,
                    emotion=emotion,
                    importance=_imp,
                    tags=perception.get("topic_tags", []),
                    source="conversation",
                    user_id=current_uid,
                    user_name=current_user_name,
                )
                self._log(
                    "存储",
                    f"{len(stored_ids)} 层（大纲保底） | 重要性={_imp:.1f}"
                    f" | 模型判不存但≥0.2"
                )
            else:
                self._log("存储", f"不存储 | {storage_decision.get('reason','不重要')}")

        # ⑦ 后台更新用户画像（不阻塞主流程）
        if self.profile and not is_guest:
            try:
                self.profile.user_id = canonical_uid  # 确保操作正确的用户画像
                existing = self.profile.format_for_prompt()
                from engine.user_profile import PROFILE_EXTRACT_RULES
                self.profile.extract_traits_from_interaction(
                    user_input, self.b.llm, existing,
                    system=self._shared_system(PROFILE_EXTRACT_RULES, channel_hints),
                )
                if self._verify_pending:
                    self._verify_pending = False
                    question = self.profile.generate_identity_question()
                    if question and question not in response:
                        response = response + f"\n\n（{question}）"
            except Exception:
                pass

        # ⑧ 后台触发成长引擎（经历认知沉淀 + 人格漂移）
        if self.growth and not is_guest:
            try:
                self.growth.on_interaction(
                    user_input=user_input,
                    ai_response=response,
                    emotion=emotion.to_dict(),
                    importance=storage_decision.get("importance", 0.5)
                )
            except Exception:
                pass

        # ⑨ 游客对话存证（记录到 guest_sessions 表）
        if is_guest and self.auth:
            try:
                self.auth.log_guest_message(user_input, response)
            except Exception:
                pass

        # 更新对话历史（存40条=20轮，按用户隔离，线程安全）
        # 附件路径一并写入历史，方便下一轮"帮我标注一下"能找回同一个文件
        history_input = user_input
        if attachment_path:
            history_input = f"{user_input}\n（附件：{attachment_path}）".strip()
        self.append_turn_to_history(history_input, response,
                                    uid=canonical_uid, user_name=current_user_name)

        # 记录到 interactions 表（启动恢复用）
        try:
            self.memory.store.log_interaction(
                history_input, response,
                user_id=current_uid, user_name=current_user_name)
        except Exception:
            pass

        return {
            "id":               interaction_id,
            "user_input":       user_input,
            "task_type":        task_type,
            "emotion":          emotion.to_dict(),
            "memory_retrieved": retrieved_ids,
            "inner_reasoning":  reasoning.get("inner_reasoning", ""),
            "need_tools":       need_tools,
            "tool_steps":       tool_steps,
            "tools_used":       tools_used,
            "storage_decision": storage_decision,
            "stored_ids":       stored_ids,
            "voice":            voice_reply,
            "response":         response,
            "timestamp":        datetime.now().isoformat()
        }

    def _preprocess_attachment(self, user_input: str):
        """
        检测输入中的 [图片:path] 或 [文件:path] 标记
        返回 (清理后的用户输入, 附件内容描述, 附件路径)
        """
        import re
        file_context = ""
        attachment_path = ""

        # 访客只允许预处理自己沙箱或各渠道统一收件箱里的附件，防止通过
        # [文件:C:\...\config.json] 直接读取宿主机敏感文件
        if tool_scope.is_guest():
            def _strip_attachment(m):
                p = m.group(2).strip()
                if tool_scope.is_trusted_attachment(p):
                    return m.group(0)
                return "（附件路径无权访问）"
            user_input = re.sub(r'\[(图片|视频|文件):\s*(.+?)\]',
                                _strip_attachment, user_input)

        # 检测图片
        img_match = re.search(r'\[图片:\s*(.+?)\]', user_input)
        if img_match:
            img_path = img_match.group(1).strip()
            attachment_path = img_path
            user_input = user_input.replace(img_match.group(0), "").strip()
            try:
                from engine.vision_client import create_vision_client
                client = create_vision_client()
                if client:
                    result = client.analyze(img_path,
                                            question=user_input or "描述这张图片")
                    if result.get("ok"):
                        file_context = f"【图片识别结果】\n{result['description']}\n（图片文件：{img_path}）"
                        self._log("图片", f"识别成功：{result['description'][:80]}")
                    else:
                        file_context = f"【图片】路径：{img_path}（识别失败：{result.get('error','')}）"
                else:
                    # 回退到旧版 office_tools
                    from engine.office_tools import analyze_image
                    from desktop.config import load_config
                    cfg = load_config()
                    result = analyze_image(
                        img_path,
                        question=user_input or "描述这张图片",
                        api_key=cfg.get("api_key", ""),
                        provider=cfg.get("api_provider", "openai")
                    )
                    if result.get("ok"):
                        file_context = f"【图片识别结果】\n{result['description']}\n（图片文件：{img_path}）"
                        self._log("图片", f"识别成功（回退模式）：{result['description'][:80]}")
                    else:
                        file_context = f"【图片】路径：{img_path}（识别失败：{result.get('error','')}）"
            except Exception as e:
                file_context = f"【图片】路径：{img_path}"

        # 检测视频（[视频:路径] 标记，或 [文件:...mp4] 这类视频文件）
        _VIDEO_EXTS = (".mp4", ".mov", ".webm", ".avi", ".mkv")
        vid_match = re.search(r'\[视频:\s*(.+?)\]', user_input)
        vid_path = vid_match.group(1).strip() if vid_match else ""
        if vid_match:
            user_input = user_input.replace(vid_match.group(0), "").strip()
        else:
            _fm = re.search(r'\[文件:\s*(.+?)\]', user_input)
            if _fm and _fm.group(1).strip().lower().endswith(_VIDEO_EXTS):
                vid_path = _fm.group(1).strip()
                user_input = user_input.replace(_fm.group(0), "").strip()
        if vid_path:
            attachment_path = vid_path
            try:
                from engine.vision_client import create_vision_client
                client = create_vision_client()
                if client:
                    result = client.analyze(vid_path,
                                            question=user_input or "描述这个视频的内容")
                    if result.get("ok"):
                        file_context = (f"【视频识别结果】\n{result['description']}\n"
                                        f"（视频文件：{vid_path}）")
                        self._log("视频", f"识别成功：{result['description'][:80]}")
                    else:
                        file_context = (f"【视频】路径：{vid_path}"
                                        f"（识别失败：{result.get('error','')}）")
                else:
                    file_context = f"【视频】路径：{vid_path}（未配置多模态模型，无法直接理解视频）"
            except Exception as e:
                file_context = f"【视频】路径：{vid_path}（识别异常：{e}）"

        # 检测文件
        file_match = re.search(r'\[文件:\s*(.+?)\]', user_input)
        if file_match:
            file_path = file_match.group(1).strip()
            attachment_path = file_path
            user_input = user_input.replace(file_match.group(0), "").strip()
            try:
                from engine.office_tools import read_office_file
                result = read_office_file(file_path)
                if result.get("ok"):
                    text = result.get("text", "")[:3000]
                    ftype = result.get("type", "").upper()
                    file_context = f"【{ftype}文件内容】\n（文件路径：{file_path}）\n{text}"
                    if file_path.lower().endswith(".pdf"):
                        file_context += (
                            "\n（如需在 PDF 上标注并截图，调用 annotate_pdf，"
                            "path 用上面给出的文件路径）"
                        )
                    self._log("文件", f"读取成功：{len(text)} 字符")
                else:
                    file_context = f"【文件】路径：{file_path}（读取失败：{result.get('error','')}）"
            except Exception as e:
                file_context = f"【文件】路径：{file_path}（读取异常：{e}）"

        if not user_input and file_context:
            user_input = "请分析以上内容"

        return user_input, file_context, attachment_path

    def _perceive(self, user_input: str, simlife_context: str = "",
                  channel_hints: str = "") -> Dict:
        # 第一步：自我感知（感受自己的身体和当前生活状态）
        # system 固定可缓存；时间与生活状态放到 user 消息
        self_perception = ""
        if simlife_context:
            try:
                now = datetime.now().strftime("%Y年%m月%d日 %H:%M")
                prompt = (f"当前真实时间（设备本地时间）：{now}\n\n"
                          f"你正在经历以下生活状态：\n\n{simlife_context}")
                self_perception = self.b.generate(
                    prompt,
                    system=self._shared_system(SELF_PERCEPTION_RULES, channel_hints),
                    max_tokens=150, temperature=0.7, thinking=False
                ).strip()
                self._log("自我感知", self_perception[:200])
            except Exception as e:
                self._log("自我感知", f"失败: {e}")
        else:
            self._log("自我感知", "（SimLife无数据，跳过）")

        # 第二步：在自我感知的语境下感知用户输入
        prompt = (
            f"你此刻的感受：{self_perception or '（暂时没有特别的感觉）'}\n\n"
            f"用户说：\"{user_input}\""
        )
        raw = self.b.generate(
            prompt,
            system=self._shared_system(PERCEPTION_RULES, channel_hints),
            max_tokens=500, temperature=0.4, thinking=False
        )
        return self._parse_json(raw, {
            "emotion":          {"primary": "neutral", "intensity": 0.3, "valence": 0.0},
            "initial_thoughts": "",
            "topic_tags":       [],
            "needs_deep_memory": True,
            "task_type":        "chat",
            "task_description": ""
        })

    def _exec_safe_result(self, exec_result: dict, tool_steps: list) -> str:
        """容错（第二层）：收尾汇总若失败(API调用失败)，回退到已成功步骤的真实结果"""
        raw = exec_result.get("result") or ""
        if raw and not raw.startswith("API调用失败"):
            return raw
        for st in reversed(tool_steps or []):
            r = st.get("result") or {}
            if not r.get("ok"):
                continue
            for key in ("text", "content", "summary", "answer", "report", "output"):
                v = r.get(key)
                if isinstance(v, str) and v.strip():
                    return (
                        "（最终汇总未生成，以下为最近一处成功执行的原始工具结果）\n"
                        f"[{st.get('tool')}] {v[:3000]}"
                    )
        return raw

    def _mid_steps_summary(self, steps: list) -> str:
        """把已执行的工具步骤压成一段紧凑摘要，供自动续跑时告知 B 层已有进展。"""
        lines = []
        for s in steps[-6:]:
            if not isinstance(s, dict):
                continue
            r = s.get("result") or {}
            if not isinstance(r, dict):
                continue
            ok = "✓" if r.get("ok") else "✗"
            detail = str(r)[:220]
            lines.append(f"[步骤{s.get('step')}] {s.get('tool')} {ok} {detail}")
        return "\n".join(lines) if lines else "(无)"

    def _detect_named_tool(self, text: str) -> Optional[str]:
        """
        检测用户是否点名了某个具体工具（如 "用 browser_action"、"调用 create_ppt"）。
        命中则返回该工具名，用于强制 B 层使用；未点名返回 None。
        匹配已在注册表里的工具名（优先长名，避免短名误配）。
        """
        if not text:
            return None
        low = text.lower().replace(" ", "")
        # 口语化点名：只有“平台 + 执行动作”同时出现才强制，
        # 避免“Qoder 怎么设置/需要登录吗”这类咨询被误判成任务。
        if any(k in low for k in ("用cli", "调用cli", "cli执行", "cli跑")):
            return "delegate_coding_task"
        _platform = any(k in low for k in
                        ("qoder", "编码cli", "编码智能体", "delegate_coding_task"))
        _action = any(k in low for k in
                      ("执行", "调用", "委托", "委派", "交给", "跑", "delegate", "必须用", "让qoder"))
        if _platform and _action:
            return "delegate_coding_task"
        try:
            from engine.tools import TOOL_REGISTRY
        except Exception:
            return None
        names = sorted(TOOL_REGISTRY.keys(),
                       key=lambda n: len(n), reverse=True)
        for name in names:
            if name and name in text:
                return name
        return None

    def _extract_entity_tags(self, content: str, raw_conversation: str,
                             channel_hints: str = "") -> Dict:
        """
        实体型标签提取（增强关联网络）
        用 LLM 抽 3~6 个具体实体（人名/店名地名/具体事件时间/具体关系），
        禁止泛主题词；输出 {"tags": [显示名], "entities": {type: [name]}}。
        任何失败静默返回空，绝不影响存储主流程。
        配置项：tag_enable(开关) tag_max(条数) tag_max_len(单字上限)
        """
        if not self._get_config("tag_enable", True):
            return {"tags": [], "entities": {}}
        tag_max = int(self._get_config("tag_max", 6))
        tag_max_len = int(self._get_config("tag_max_len", 12))
        try:
            rules = (
                "从下面的对话内容中提取具体且可复现的实体作为联想标签。\n"
                "只提取具体实体，禁止宽泛主题词（如：探索、生存、感想、变化）。\n"
                "类型判定：\n"
                "  - person 人物：具体人名（毛泽东、小明、妈妈）\n"
                "  - place  地点：具体店名/地名（霜棘高地、老王餐厅）\n"
                "  - time   时间：具体事件时间（7月12日小明生日、去年春节）\n"
                "  - relation 关系：具体关系词（亲情、师徒）\n"
                f"数量 3~{tag_max} 个，每个 2~{tag_max_len} 字，宁缺毋滥，没有就不填。\n"
                "只输出 JSON：{\"entities\": [{\"name\": \"实体\", \"type\":"
                " \"person|place|time|relation\"}]}"
            )
            prompt = f"对话内容：\n{content}\n\n{raw_conversation or ''}"
            raw = self.b.generate(
                prompt,
                system=self._shared_system(rules, channel_hints),
                max_tokens=2000, temperature=0.3, thinking=False)
            parsed = self._parse_json(raw, {"entities": []})
            entities: Dict[str, List[str]] = {}
            tags: List[str] = []
            for e in (parsed.get("entities") or []):
                if not isinstance(e, dict):
                    continue
                name = str(e.get("name", "")).strip()
                etype = str(e.get("type", "semantic")).strip().lower()
                if not name or len(name) > tag_max_len:
                    continue
                if etype not in ("person", "place", "time", "relation"):
                    etype = "semantic"
                entities.setdefault(etype, []).append(name)
                tags.append(name)
            return {"tags": tags[:tag_max], "entities": entities}
        except Exception:
            return {"tags": [], "entities": {}}

    def _get_config(self, key, default=None):
        """从配置文件读取值，带缓存"""
        if not self._cfg:
            try:
                from desktop.config import load_config
                self._cfg = load_config()
            except Exception:
                self._cfg = {}
        return self._cfg.get(key, default)

    @staticmethod
    def _should_think(thinking_mode: str, complexity: str, task_type: str) -> bool:
        """根据模式、感知复杂度和任务类型决定是否开启思考模式"""
        if thinking_mode == "always_on":
            return True
        if thinking_mode == "always_off":
            return False
        # auto 模式：感知层 simple → 不思考，complex → 思考；task 类型强制思考
        if task_type == "task":
            return True
        return complexity != "simple"

    @staticmethod
    def _worth_light_recall(user_input: str) -> bool:
        """简单对话也值得做一次轻量回忆；只有纯招呼/极短输入跳过。"""
        text = re.sub(r"\s+", " ", str(user_input or "")).strip()
        if len(text) < 6:
            return False
        return not _GREETING_RE.match(text)

    @staticmethod
    def _fallback_storage_decision(user_input: str,
                                   user_name: str = "用户") -> Dict:
        """推理 JSON 不可用时的记忆兜底。

        以前解析失败就默认“不存储”，模型偶尔直接回一段话而非 JSON 时，
        这一轮就悄悄丢掉。这里改为保守记录：只跳过寒暄/极短输入，其余
        按原始对话写 0.45 分（仅大纲+细纲），避免记忆静默丢失。
        """
        text = re.sub(r"\s+", " ", str(user_input or "")).strip()
        if len(text) < 6 or _GREETING_RE.match(text):
            return {"should_store": False, "reason": "解析失败且内容过短/寒暄"}
        return {
            "should_store": True,
            "importance": 0.45,
            "modality": "semantic",
            "what_to_remember": f"{user_name}说：{text[:200]}",
            "reason": "推理结果无法解析，按原始对话保守记录",
        }

    def _reason(self, user_input, emotion, memory_context, task_type,
                profile_context: str = "", current_uid: str = "default",
                history_uid: str = "", uid_scope=None,
                current_user_name: str = "用户",
                thinking_mode: str = "auto", complexity: str = "complex",
                group_context: str = "", volatile_state: str = "",
                channel_hints: str = "") -> Dict:
        emotion_desc = (
            f"{emotion.primary.value}（强度{emotion.intensity:.1f}，"
            f"{'正面' if emotion.valence > 0 else '负面' if emotion.valence < 0 else '中性'}）"
        )

        # 从记忆系统获取最近大纲（按时间排序，帮助理解"再读一下"等指代）
        recent_context = ""
        # 群聊旁听背景：只在本次推理可见，不写入记忆
        if group_context:
            recent_context = (
                "【这个群里刚才大家在聊（只作背景，不是私聊，方括号内是过去时间）】\n"
                f"{group_context}\n"
                "（以上他人发言你只是听到，不必逐条回应；现在被 @ 的是"
                f"{current_user_name}）\n"
            )
        if self.memory:
            try:
                recent_memories = self.memory.store.get_recent(
                    top_k=6,
                    level=MemoryLevel.SUMMARY,
                    user_id=uid_scope or current_uid
                )
                if recent_memories:
                    lines = []
                    for m in recent_memories:
                        _ts = getattr(m, "timestamp", "") or getattr(m, "created_at", "")
                        lines.append(f"- {self._fmt_history_stamp({'ts': _ts})}{m.content[:150]}")
                    recent_context += (
                        f"【最近记忆（按时间，方括号内是过去发生的时间，不是现在）】\n"
                        + "\n".join(lines) + "\n"
                    )
            except Exception:
                pass

        # 追加最近几轮原始对话（帮助理解指代和判断任务连续性）
        _reason_history = self._get_history(history_uid or current_uid)
        if _reason_history:
            recent_conv = _reason_history[-6:]
            conv_lines = [f"（注：[我主动发送的消息]和[我主动分享的图片]是你之前主动发给{current_user_name}的，不是{current_user_name}发的；方括号内是过去对话发生的时间，不是现在）"]
            for m in recent_conv:
                role = ((m.get("user_name") or current_user_name)
                        if m["role"] == "user" else self.personality.name)
                conv_lines.append(f"{self._fmt_history_stamp(m)}{role}：{m['content'][:300]}")
            conv_text = "\n".join(conv_lines)
            if recent_context:
                recent_context += f"\n【最近对话（帮助你理解上下文指代和任务连续性）】\n{conv_text}\n"
            else:
                recent_context = f"【最近对话（帮助你理解上下文指代和任务连续性）】\n{conv_text}\n"

        # 时间差感知：重启后注入"距离上次聊天已过 X 小时"的语境
        time_gap = self._format_time_gap(user_id=uid_scope or current_uid)

        # 稳定性排序：画像（慢变）→ 生活状态（易变）→ 记忆 → 时间 → 本轮输入
        prompt = (
            f"当前和你对话的是：{current_user_name}（ID: {current_uid}）\n\n"
            f"【用户画像与你的认知】\n{profile_context or '（用户画像建立中）'}\n\n"
        )
        if volatile_state:
            prompt += f"【你此刻的生活状态】\n{volatile_state}\n\n"
        prompt += f"{memory_context}\n\n{time_gap}\n\n"
        prompt += (
            f"【当前对话】\n当前时间：{datetime.now().strftime('%Y年%m月%d日 %H:%M')}"
            "（这是此刻的真实时间，必须据此描述当下场景，如白天/黑夜、光线、作息；"
            "禁止把记忆里过去某个时段——如深夜聊天、周一早上——当作现在正在发生。"
            "视觉记忆、最近记忆、对话历史里的时间都是过去，绝不能据此推断今天是周几或现在几点）\n"
            f"{current_user_name}：{user_input}\n"
            f"任务类型：{task_type}\n"
            f"你的初步感受：{emotion_desc}\n\n"
            f"{recent_context}"
        )
        # 真正按设置里的思考模式决定这次推理是否深度思考
        _do_think = self._should_think(thinking_mode, complexity, task_type)
        raw = self.b.generate(
            prompt,
            system=self._shared_system(REASONING_RULES, channel_hints),
            max_tokens=16384, temperature=0.5,
            thinking=_do_think,
            thinking_effort=(self._get_config("thinking_effort", "high")
                             if _do_think else None)
        )
        parsed = self._parse_json(raw, {
            "inner_reasoning":  "需要认真考虑",
            "response_intent":  "给出真实的回应",
            "response_tone":    self.personality.speech_style,
            "need_tools":       False,
            "tool_task":        "",
            "storage_decision": {"should_store": False, "reason": "解析失败"}
        })
        sd = parsed.get("storage_decision")
        if (not isinstance(sd, dict) or "should_store" not in sd
                or sd.get("reason") == "解析失败"):
            # 模型直接回了一段话、或漏掉 storage_decision 时，不能默认丢弃记忆
            parsed["storage_decision"] = self._fallback_storage_decision(
                user_input, current_user_name)
            print("[A层·推理JSON解析失败] raw_片段:", raw[:300].replace("\n", " "))
        return parsed

    def _build_news_context(self) -> str:
        """当天主动学习得到的记忆，作为独立的“今日见闻”上下文块"""
        try:
            since = datetime.now().strftime("%Y-%m-%dT00:00:00")
            nodes = self.memory.store.list_recent_by_source("learner", since, limit=3)
            if not nodes:
                return ""
            lines = ["【今日见闻】（我读到的新闻，不是亲身经历；只在话题自然相关时提及，不要主动播报，也不要说成自己经历的事）"]
            for n in nodes:
                text = re.sub(r"\s+", " ", n.content).strip()
                text = re.sub(r"^今天我了解到[：:，,]\s*", "", text)
                if text:
                    lines.append(f"- {text[:70]}")
            return "\n".join(lines) + "\n" if len(lines) > 1 else ""
        except Exception:
            return ""

    def _history_messages(self, uid: str, current_user_name: str = "用户") -> List[Dict]:
        """把对话历史转成真正的 messages。

        历史按“只追加、批量截断”维护，system + 旧 messages 构成稳定前缀，
        本轮只多最后一条 user，缓存可以命中整段历史。
        """
        messages = []
        for m in self._get_history(uid):
            content = (m.get("content") or "").strip()
            if not content:
                continue
            stamp = self._fmt_history_stamp(m)
            if m.get("role") == "user":
                uname = m.get("user_name") or current_user_name
                messages.append({"role": "user",
                                 "content": f"{stamp}{uname}：{content}"})
            else:
                # 主动消息/定时提醒是系统写入历史的事件记录，不是普通对话回复。
                # 这类记录会被回应模型当格式示例复述，不能作为 assistant 消息送进回应上下文。
                if INTERNAL_MARKER_RE.search(content):
                    continue
                # 自己的历史回复不加时间戳：模型会模仿 assistant 消息的开头格式，
                # 从而在新回复前也输出 “[12-01 15:16]”。时间只保留在 user 消息里。
                messages.append({"role": "assistant", "content": content})
        return messages

    def _generate_response(
        self, user_input, memory_context,
        inner_reasoning, response_intent,
        response_tone, tool_result_section,
        profile_context: str = "",
        volatile_state: str = "",
        channel_hints: str = "",
        current_user_name: str = "用户",
        current_user_id: str = "",
        history_uid: str = "",
        news_section: str = "",
    ) -> str:
        _gen_uid = history_uid or current_user_id or "default"
        # 历史记忆/推理里可能残留旧的内部事件标记，进入回应上下文前先清掉，避免强化模仿
        memory_context = strip_internal_markers(memory_context)
        inner_reasoning = strip_internal_markers(inner_reasoning)
        response_intent = strip_internal_markers(response_intent)
        system_text = self._shared_system(
            RESPONSE_RULES, channel_hints, include_lang=True)

        # 历史用 messages 数组：稳定前缀 + 逐轮只追加，命中率远高于整段文本
        messages = [{"role": "system", "content": system_text}]
        messages.extend(self._history_messages(_gen_uid, current_user_name))

        # 本轮的易变内容全部放在最后一条 user 里
        prompt = (
            f"当前和你说话的是：{current_user_name}"
            f"（ID: {current_user_id or 'default'}），"
            f"以下所有“用户”指的都是{current_user_name}本人，不是其他人。\n\n"
        )
        if profile_context:
            prompt += f"【用户画像与你的认知】\n{profile_context}\n\n"
        if volatile_state:
            prompt += f"【你此刻的生活状态】\n{volatile_state}\n\n"
        prompt += f"{memory_context}\n\n"
        if news_section:
            prompt += f"{news_section}\n"
        # 工具已真实执行时，执行前的推理可能包含“我没能力/没工具/做不到”的过时判断，
        # 原样带入会污染最终回复，这里改用明确结论；无工具时仍保留推理帮助把握语气。
        if tool_result_section.strip():
            reasoning_line = (
                "这件事你已经亲手处理过了，真实结果见下方。"
                "以实际结果为准，不要说自己没有能力、没有工具或没有尝试。\n"
            )
        else:
            reasoning_line = f"你的内在推理：{inner_reasoning}\n"
        prompt += (
            f"当前时间：{datetime.now().strftime('%Y年%m月%d日 %H:%M')}"
            "（此刻真实时间，据此描述当下场景；视觉记忆、最近记忆、对话历史里的时间都是过去，"
            "不能当作现在，也不能据此推断今天是周几或现在几点）\n"
            f"{current_user_name}说：\"{user_input}\"\n\n"
            f"{reasoning_line}"
            f"{tool_result_section}"
            f"回应意图：{response_intent}\n"
            f"语气风格：{response_tone}"
        )
        messages.append({"role": "user", "content": prompt})
        return self.b.generate(
            prompt, system=system_text, messages=messages,
            max_tokens=4096, temperature=0.75, thinking=False)

    def _parse_json(self, raw: str, fallback: Dict) -> Dict:
        try:
            import re as _re
            cleaned = raw
            # 剥掉 markdown 代码块围栏
            cleaned = _re.sub(r'```[a-zA-Z]*', '', cleaned)
            # 剥掉思考/推理标签对（推理模型即便关不掉也不再影响 JSON）
            cleaned = _re.sub(r'<[^>]*(reason|think)[^>]*>[\s\S]*?</[^>]*(reason|think)[^>]*>',
                              '', cleaned, flags=_re.IGNORECASE)
            # 依次在每个 '{' 处做括号深度平衡匹配，返回第一个能成功解析的对象
            start = 0
            while True:
                start = cleaned.find("{", start)
                if start == -1:
                    break
                depth = 0
                for i in range(start, len(cleaned)):
                    ch = cleaned[i]
                    if ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            try:
                                return json.loads(cleaned[start:i + 1])
                            except Exception:
                                break  # 该对象无效，改从下一个 '{' 重试
                start += 1
            return json.loads(cleaned)
        except Exception:
            return fallback

    def proactive_message(self, person_id: Optional[str] = None) -> Optional[str]:
        """主动发起话题，返回消息或 None

        person_id: 指定要发给谁；后台服务在桌面端关闭时用它定位主身份
        """
        import random

        # 最近说过的主动消息（去重用）
        if not hasattr(self, '_proactive_history'):
            self._proactive_history: list[str] = []

        # 收集四类触发素材
        triggers = []

        # 1. 记忆里有未完成的事
        try:
            current_uid = (person_id
                           or (self.auth.user_id if self.auth and self.auth.is_verified()
                               else "default"))
            uid_scope = current_uid
            if self.identity:
                uid_scope = self.identity.uid_set(
                    self.identity.person_of(current_uid))
            recent = self.memory.hierarchical_search(
                "未完成 待办 之后 下次 改天",
                summary_k=3, outline_k=2, detail_k=1,
                user_id=uid_scope
            )
            mem_text = self.memory.format_for_prompt(recent)
            if mem_text and len(mem_text) > 20:
                triggers.append(("unfinished", mem_text[:300]))
        except Exception:
            pass

        # 2. 成长引擎有新认知沉淀
        try:
            if self.cognition:
                cog = self.cognition.format_for_prompt()
                if cog:
                    triggers.append(("cognition", cog[:300]))
        except Exception:
            pass

        # 3. 用户画像——今天未涉及的常聊话题
        try:
            if self.profile:
                profile_text = self.profile.format_for_prompt()
                if profile_text:
                    triggers.append(("profile", profile_text[:300]))
        except Exception:
            pass

        # 4. 人格设定找话题（兜底，总是有）
        triggers.append(("personality", self.personality.to_prompt_description()[:300]))

        # 5. 生活状态（真实感知 或 SimLife）
        if self.bridge:
            try:
                sensor_text = self.bridge.get_current_sensor_text(real_only=True)
                if sensor_text and "暂不可用" not in sensor_text:
                    triggers.append(("hardware", f"传感器状态: {sensor_text}"))
            except Exception:
                pass
            try:
                camera_live = self.bridge.has_live_camera()
                vm = self.bridge.get_recent_vision(
                    limit=3, max_age=None if camera_live else 600)
                if vm:
                    triggers.append(("hardware_vision", vm[:400]))
            except Exception:
                pass
        # bridge 存在但没有真实感知数据时，仍可用 SimLife 找话题
        if (self.simlife
                and not any(t[0] in ("hardware", "hardware_vision") for t in triggers)):
            try:
                simlife_text = self.simlife.format_for_prompt()
                if simlife_text:
                    triggers.append(("simlife", simlife_text[:400]))
            except Exception:
                pass

        # 随机选一个触发源
        trigger_type, trigger_content = random.choice(triggers)

        type_hints = {
            "unfinished":  "你们之前聊到过一些事但没有深入，自然地提起之前的话题",
            "cognition":   "你最近有一些新的感悟或想法想分享",
            "profile":     "根据你对用户的了解，找一个他平时可能感兴趣的具体话题来聊",
            "personality": "根据你自己的性格和兴趣，分享一个具体的想法、见闻或好奇心",
            "simlife":     "根据你当前正在做的事或今天经历的事，自然地跟用户分享你的见闻或感受",
            "hardware":    "根据你当前的身体传感器数据，分享你的状态或感受",
            "hardware_vision": "根据你最近看到的东西，自然地跟用户分享",
        }

        # 构建去重提示
        recent_msgs = self._proactive_history[-6:]
        dedup_hint = ""
        if recent_msgs:
            dedup_hint = "\n\n你最近已经说过这些话，绝对不要重复类似的：\n" + "\n".join(f"- {m}" for m in recent_msgs)

        scene = ("用户现在不在电脑前，你想给他发条消息"
                 if person_id else
                 "用户现在开着窗口但沉默了一段时间，你想主动说点什么")
        prompt = f"""你是{self.personality.name}，一个有独特人格的AI。
{scene}

{self.personality.to_prompt_description()}

当前模式：{type_hints[trigger_type]}
参考素材：
{trigger_content}

当前时间：{datetime.now().strftime("%Y年%m月%d日 %H:%M")}
{dedup_hint}

要求：
- 就说一句话或两句话，简短自然
- 像朋友随口说话，不要像AI在执行任务
- 不要用"您"，不要太正式
- 必须有实质内容或具体话题，不要只说"在想什么呢"这种空泛的话
- 语气要有变化：有时轻松调侃，有时正经分享，有时好奇提问，有时自言自语
- 如果觉得现在真的不适合开口，只输出：null

直接输出要说的话，或者null。"""

        try:
            result = self.b.generate(prompt, max_tokens=600, temperature=1.0, thinking=False)
            result = result.strip()
            if not result or "null" in result.lower():
                return None
            result = strip_internal_markers(result.strip('"').strip('"').strip('"')).strip()

            if len(result) < 3:
                return None

            # 简单去重：跟最近消息太相似就丢弃
            for old in self._proactive_history[-3:]:
                if self._similar(result, old):
                    return None

            self._proactive_history.append(result)
            # 只保留最近10条
            if len(self._proactive_history) > 10:
                self._proactive_history = self._proactive_history[-10:]
            return result
        except Exception:
            return None

    @staticmethod
    def _similar(a: str, b: str) -> bool:
        """简单判断两句话是否太相似"""
        a, b = a.lower(), b.lower()
        # 完全包含关系
        if a in b or b in a:
            return True
        # 公共词占比
        words_a = set(a)
        words_b = set(b)
        if not words_a or not words_b:
            return False
        common = words_a & words_b
        return len(common) / max(len(words_a), len(words_b)) > 0.7

    def get_emotional_state(self) -> str:
        e = self.current_emotion
        return (
            f"{e.primary.value} | 强度:{e.intensity:.2f} | "
            f"{'正向' if e.valence > 0 else '负向' if e.valence < 0 else '中性'}"
        )
