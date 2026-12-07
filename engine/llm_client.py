"""
LLM 客户端
支持：DeepSeek / OpenAI / Anthropic Claude / Google Gemini / Groq / Ollama / Mock

所有客户端统一接口：
  generate(prompt, system, max_tokens, temperature, messages,
           thinking, thinking_effort, thinking_budget) -> str

思考模式（Thinking Mode）：
  - thinking:         bool  — True=开启, False=关闭, None=跟随模型默认
  - thinking_effort:  str   — "low"/"medium"/"high"/"max"（深度控制）
  - thinking_budget:  int   — 思考 token 预算（Claude/Gemini/通义/智谱用）
  各子类通过 _build_thinking_params() 翻译成厂商专属格式
"""

import json
import urllib.request
import urllib.error
from typing import List, Dict, Optional


# ── 通用 OpenAI 格式客户端（DeepSeek/OpenAI/Groq/任何兼容接口）──────────
class OpenAICompatClient:
    """兼容 OpenAI Chat Completions API 格式的通用客户端"""

    def __init__(self, api_key: str, base_url: str, model: str,
                 timeout: int = 90):
        self.api_key  = api_key
        self.base_url = base_url.rstrip("/")
        self.model    = model
        self.timeout  = timeout

    # ── 思考模式翻译（子类按需覆盖）────────────────────────────────
    def _build_thinking_params(self, thinking: Optional[bool],
                               thinking_effort: Optional[str],
                               thinking_budget: Optional[int]) -> Dict:
        """将统一的思考参数翻译成厂商格式。基类默认不支持。"""
        return {}

    # ── HTTP 请求 ─────────────────────────────────────────────────
    def _post(self, body: Dict) -> Dict:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions", data=payload,
            headers={"Content-Type": "application/json; charset=utf-8",
                     "Authorization": f"Bearer {self.api_key}"}
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            data = json.loads(r.read())
            OpenAICompatClient._log_cache_usage(data)
            return data

    @staticmethod
    def _log_cache_usage(data: Dict):
        """打印上下文缓存命中情况（DeepSeek 等厂商会在 usage 里返回）"""
        try:
            usage = (data or {}).get("usage") or {}
            hit = usage.get("prompt_cache_hit_tokens")
            miss = usage.get("prompt_cache_miss_tokens")
            if hit is None and miss is None:
                return
            hit = int(hit or 0)
            miss = int(miss or 0)
            total = hit + miss
            pct = (hit * 100 // total) if total else 0
            print(f"[LLM·缓存] 命中 {hit} / 未命中 {miss}（{pct}%）")
        except Exception:
            pass

    # ── 思考参数被拒绝时的判定 ─────────────────────────────────────
    @staticmethod
    def _is_thinking_rejection(err: str) -> bool:
        """模型不支持所选思考参数（如“始终思考，不支持关闭思考”）"""
        text = err
        # 错误体可能是 \uXXXX 转义的 JSON，先还原成可读文本
        if "\\u" in text or "\\U" in text:
            try:
                text = text.encode("utf-8").decode("unicode_escape")
            except Exception:
                pass
        low = text.lower()
        return ("思考" in text or "thinking" in low
                or "reasoning_effort" in low)

    @staticmethod
    def _safe_effort(thinking: Optional[bool],
                     thinking_effort: Optional[str]) -> str:
        """厂商允许的力度：low/high/max（medium 会 400，降级为 high）"""
        if thinking_effort in ("low", "high", "max"):
            return thinking_effort
        return "high" if thinking else "low"

    # ── generate ──────────────────────────────────────────────────
    def generate(self, prompt: str, system: str = None,
                 max_tokens: int = 1000, temperature: float = 0.7,
                 messages: List[Dict] = None, model: str = None,
                 thinking: Optional[bool] = None,
                 thinking_effort: Optional[str] = None,
                 thinking_budget: Optional[int] = None) -> str:
        if messages is None:
            msgs = []
            if system:
                msgs.append({"role": "system", "content": system})
            msgs.append({"role": "user", "content": prompt})
        else:
            msgs = messages

        use_model = model or self.model
        base_body = {
            "model": use_model, "messages": msgs,
            "max_tokens": max_tokens, "temperature": temperature
        }

        # 合并思考参数
        extra = self._build_thinking_params(thinking, thinking_effort, thinking_budget)
        body = dict(base_body)
        if extra:
            body.update(extra)
            # 思考模式下大多数厂商不支持 temperature
            body.pop("temperature", None)

        try:
            data = self._post(body)
        except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", errors="replace")
            # 始终思考的模型不允许关闭思考：降级重试，而不是直接报错
            if not (e.code == 400 and extra and self._is_thinking_rejection(err)):
                raise RuntimeError(f"HTTP {e.code}: {err[:300]}")
            retries = [
                # ① 去掉开关，只保留厂商允许的力度参数
                {**{k: v for k, v in body.items() if k not in extra},
                 "reasoning_effort": self._safe_effort(thinking, thinking_effort)},
                # ② 完全交给模型默认（去掉思考参数与 temperature）
                {k: v for k, v in base_body.items() if k != "temperature"},
            ]
            data, last_err = None, (e.code, err)
            for retry_body in retries:
                try:
                    data = self._post(retry_body)
                    break
                except urllib.error.HTTPError as e2:
                    last_err = (e2.code, e2.read().decode("utf-8", errors="replace"))
            if data is None:
                raise RuntimeError(f"HTTP {last_err[0]}: {last_err[1][:300]}")
        except urllib.error.URLError as e:
            raise RuntimeError(f"Network error: {e.reason}")

        choice = data["choices"][0]
        content = (choice.get("message") or {}).get("content") or ""
        if (choice.get("finish_reason") or "") == "length":
            print(f"[LLM] ⚠️ 输出达到 max_tokens={max_tokens} 被截断（{use_model}）")
        return content


# ── DeepSeek（V4 默认开启思考）─────────────────────────────────────────
class DeepSeekClient(OpenAICompatClient):
    def __init__(self, api_key: str, model: str = "deepseek-v4-flash"):
        super().__init__(api_key,
                         "https://api.deepseek.com/v1",
                         model)

    def _build_thinking_params(self, thinking, thinking_effort, thinking_budget):
        if thinking is False:
            return {"thinking": {"type": "disabled"}}
        if thinking is True:
            effort = self._safe_effort(True, thinking_effort)
            return {"thinking": {"type": "enabled"}, "reasoning_effort": effort}
        return {}  # None = 模型默认（V4 默认开启）


# ── OpenAI（o-series 支持 reasoning_effort）───────────────────────────
class OpenAIClient(OpenAICompatClient):
    def __init__(self, api_key: str, model: str = "gpt-5-mini"):
        super().__init__(api_key,
                         "https://api.openai.com/v1",
                         model)

    def _build_thinking_params(self, thinking, thinking_effort, thinking_budget):
        if thinking is True and thinking_effort:
            return {"reasoning_effort": thinking_effort}
        return {}


# ── Groq（免费额度充足，速度极快，无思考模式）─────────────────────────
class GroqClient(OpenAICompatClient):
    def __init__(self, api_key: str, model: str = "llama-3.3-70b-versatile"):
        super().__init__(api_key,
                         "https://api.groq.com/openai/v1",
                         model)


# ── 通义千问 (Qwen / 阿里云 DashScope) ────────────────────────────────
class QwenClient(OpenAICompatClient):
    def __init__(self, api_key: str, model: str = "qwen-plus"):
        super().__init__(api_key,
                         "https://dashscope.aliyuncs.com/compatible-mode/v1",
                         model)

    def _build_thinking_params(self, thinking, thinking_effort, thinking_budget):
        params = {}
        if thinking is not None:
            params["enable_thinking"] = thinking
        if thinking_budget:
            params["thinking_budget"] = thinking_budget
        return params


# ── 智谱 GLM (ZhipuAI) ───────────────────────────────────────────────
class ZhipuClient(OpenAICompatClient):
    def __init__(self, api_key: str, model: str = "glm-5"):
        super().__init__(api_key,
                         "https://open.bigmodel.cn/api/paas/v4",
                         model)

    def _build_thinking_params(self, thinking, thinking_effort, thinking_budget):
        params = {}
        if thinking is True:
            # 智谱思考型模型只接受 low/high/max 三档力度
            params["reasoning_effort"] = self._safe_effort(True, thinking_effort)
        elif thinking is False:
            params["enable_thinking"] = False
        if thinking_budget:
            params["thinking_budget"] = thinking_budget
        return params


# ── 豆包 (Doubao / 字节跳动 火山引擎) ─────────────────────────────────
class DoubaoClient(OpenAICompatClient):
    def __init__(self, api_key: str, model: str = "doubao-seed-2-1-pro-260628"):
        super().__init__(api_key,
                         "https://ark.cn-beijing.volces.com/api/v3",
                         model)

    def _build_thinking_params(self, thinking, thinking_effort, thinking_budget):
        if thinking is False:
            return {"thinking": {"type": "disabled"}}
        if thinking is True:
            return {"thinking": {"type": "enabled"}}
        return {}


# ── Kimi (Moonshot / 月之暗面) ────────────────────────────────────────
class KimiClient(OpenAICompatClient):
    def __init__(self, api_key: str, model: str = "kimi-k3"):
        super().__init__(api_key,
                         "https://api.moonshot.cn/v1",
                         model)

    def _build_thinking_params(self, thinking, thinking_effort, thinking_budget):
        if thinking is False:
            return {"thinking": {"type": "disabled"}}
        if thinking is True:
            return {"thinking": {"type": "enabled"}}
        return {}  # None = 模型默认（K2.5 默认开启）


# ── 文心一言 (Baidu ERNIE) ─────────────────────────────────────────────
class BaiduClient(OpenAICompatClient):
    def __init__(self, api_key: str, model: str = "ernie-5.1"):
        super().__init__(api_key,
                         "https://qianfan.baidubce.com/v2",
                         model)


# ── 讯飞星火 (SparkDesk) ─────────────────────────────────────────────
class SparkClient(OpenAICompatClient):
    def __init__(self, api_key: str, model: str = "spark-x2.6"):
        super().__init__(api_key,
                         "https://spark-api-open.xf-yun.com/v1",
                         model)


# ── 小米 MiMo（OpenAI 兼容）─────────────────────────────────────────
class MiMoClient(OpenAICompatClient):
    def __init__(self, api_key: str, model: str = "mimo-v2.6-pro"):
        super().__init__(api_key,
                         "https://api.xiaomimimo.com/v1",
                         model)

    def _build_thinking_params(self, thinking: Optional[bool],
                               thinking_effort: Optional[str],
                               thinking_budget: Optional[int]) -> Dict:
        """MiMo 默认开启思考；显式关闭时必须真的发 disabled

        否则隐藏思考会先吃掉 max_tokens，短回复（感知/存储/主动消息）
        还没轮到输出文字就已经 finish_reason=length。
        """
        if thinking is False:
            return {"thinking": {"type": "disabled"}}
        if thinking is True:
            params: Dict = {"thinking": {"type": "enabled"}}
            if thinking_budget:
                params["thinking"]["budget_tokens"] = int(thinking_budget)
            return params
        return {}


# ── Anthropic Claude ──────────────────────────────────────────────────
class ClaudeClient:
    BASE_URL = "https://api.anthropic.com/v1/messages"

    def __init__(self, api_key: str, model: str = "claude-sonnet-5-5"):
        self.api_key = api_key
        self.model   = model

    def generate(self, prompt: str, system: str = None,
                 max_tokens: int = 1000, temperature: float = 0.7,
                 messages: List[Dict] = None,
                 thinking: Optional[bool] = None,
                 thinking_effort: Optional[str] = None,
                 thinking_budget: Optional[int] = None) -> str:
        if messages is None:
            msgs = [{"role": "user", "content": prompt}]
        else:
            # 过滤掉 system 角色（Claude 单独传）
            msgs = [m for m in messages if m.get("role") != "system"]
            if not msgs:
                msgs = [{"role": "user", "content": prompt}]

        body = {
            "model": self.model,
            "max_tokens": max_tokens,
            "messages": msgs
        }
        if system:
            body["system"] = system

        # Claude 思考模式
        if thinking is True:
            body["thinking"] = {"type": "enabled"}
            if thinking_budget:
                body["thinking"]["budget_tokens"] = thinking_budget
            # 思考模式不支持 temperature
            body.pop("temperature", None)
        elif thinking is False:
            # 显式关闭（Claude 默认就是关闭的，但保持一致性）
            pass

        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.BASE_URL, data=payload,
            headers={
                "Content-Type": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01"
            }
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                data = json.loads(r.read())
                # Claude 思考模式：优先返回 text block，忽略 thinking block
                for block in data.get("content", []):
                    if block.get("type") == "text":
                        return block["text"]
                return data["content"][0]["text"]
        except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Claude HTTP {e.code}: {err[:300]}")
        except urllib.error.URLError as e:
            raise RuntimeError(f"Network error: {e.reason}")


# ── Google Gemini ─────────────────────────────────────────────────────
class GeminiClient:
    BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

    def __init__(self, api_key: str, model: str = "gemini-3.5-flash"):
        self.api_key = api_key
        self.model   = model

    def generate(self, prompt: str, system: str = None,
                 max_tokens: int = 1000, temperature: float = 0.7,
                 messages: List[Dict] = None,
                 thinking: Optional[bool] = None,
                 thinking_effort: Optional[str] = None,
                 thinking_budget: Optional[int] = None) -> str:
        # 构建 Gemini 格式
        contents = []
        if messages:
            for m in messages:
                # system 单独走 systemInstruction，不能混进对话内容
                if m.get("role") == "system":
                    continue
                role = "user" if m["role"] == "user" else "model"
                contents.append({"role": role,
                                  "parts": [{"text": m["content"]}]})
        else:
            if system:
                contents.append({"role": "user",
                                  "parts": [{"text": f"[System]: {system}\n\n{prompt}"}]})
            else:
                contents.append({"role": "user", "parts": [{"text": prompt}]})

        gen_config = {
            "maxOutputTokens": max_tokens,
        }
        if thinking is True:
            gen_config["thinkingConfig"] = {
                "thinkingBudget": thinking_budget or 8192
            }
        else:
            gen_config["temperature"] = temperature

        body = {
            "contents": contents,
            "generationConfig": gen_config
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}

        url = (f"{self.BASE_URL}/{self.model}:generateContent"
               f"?key={self.api_key}")
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload,
            headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                data = json.loads(r.read())
                return data["candidates"][0]["content"]["parts"][0]["text"]
        except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Gemini HTTP {e.code}: {err[:300]}")
        except urllib.error.URLError as e:
            raise RuntimeError(f"Network error: {e.reason}")


# ── Ollama 本地 ───────────────────────────────────────────────────────
class OllamaClient:
    def __init__(self, model: str = "qwen3.8",
                 base_url: str = "http://localhost:11434"):
        self.model    = model
        self.base_url = base_url.rstrip("/")
        self.api_key  = "ollama"

    def generate(self, prompt: str, system: str = None,
                 max_tokens: int = 1000, temperature: float = 0.7,
                 messages: List[Dict] = None, model: str = None,
                 thinking: Optional[bool] = None,
                 thinking_effort: Optional[str] = None,
                 thinking_budget: Optional[int] = None) -> str:
        if messages is None:
            msgs = []
            if system:
                msgs.append({"role": "system", "content": system})
            msgs.append({"role": "user", "content": prompt})
        else:
            msgs = messages

        payload = json.dumps({
            "model": model or self.model, "messages": msgs, "stream": False,
            "options": {"num_predict": max_tokens, "temperature": temperature}
        }, ensure_ascii=False).encode("utf-8")

        req = urllib.request.Request(
            f"{self.base_url}/api/chat", data=payload,
            headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read())["message"]["content"]
        except urllib.error.URLError as e:
            raise RuntimeError(
                f"Ollama connection failed ({self.base_url}): {e.reason}\n"
                "Please run: ollama serve"
            )

    def list_models(self) -> List[str]:
        try:
            req = urllib.request.Request(f"{self.base_url}/api/tags")
            with urllib.request.urlopen(req, timeout=5) as r:
                return [m["name"] for m in json.loads(r.read()).get("models", [])]
        except Exception:
            return []

    def is_running(self) -> bool:
        try:
            urllib.request.urlopen(f"{self.base_url}/api/tags", timeout=3)
            return True
        except Exception:
            return False


# ── Mock（无 API 时降级）─────────────────────────────────────────────
class MockClient:
    def generate(self, prompt: str, system: str = None,
                 max_tokens: int = 1000, temperature: float = 0.7,
                 messages: List[Dict] = None, model: str = None,
                 thinking: Optional[bool] = None,
                 thinking_effort: Optional[str] = None,
                 thinking_budget: Optional[int] = None) -> str:
        if any(k in prompt for k in ["emotion", "needs_deep_memory",
                                      "情绪类型", "初步感受", "感知结果"]):
            return json.dumps({
                "emotion": {"primary": "curious", "secondary": None,
                            "intensity": 0.6, "valence": 0.4},
                "initial_thoughts": "Interesting question.",
                "topic_tags": ["conversation"], "needs_deep_memory": True,
                "task_type": "chat", "task_description": ""
            }, ensure_ascii=False)
        if any(k in prompt for k in ["inner_reasoning", "storage_decision",
                                      "need_tools", "response_intent"]):
            return json.dumps({
                "inner_reasoning": "Need to respond thoughtfully.",
                "response_intent": "Give a helpful response",
                "response_tone": "natural",
                "need_tools": False, "tool_task": "",
                "storage_decision": {"should_store": False, "importance": 0.3,
                    "modality": "semantic", "what_to_remember": "", "reason": "Mock"}
            }, ensure_ascii=False)
        return ("(Mock mode) Please configure an API key in Settings.\n"
                "Supported: DeepSeek / OpenAI / Claude / Gemini / Groq / "
                "Qwen / Zhipu / Doubao / Kimi / Baidu / SparkDesk / Ollama")


# ── 工厂函数 ─────────────────────────────────────────────────────────
PROVIDER_INFO = {
    "deepseek": {
        "name": "DeepSeek",
        "url":  "https://platform.deepseek.com",
        "models": ["deepseek-v4-pro", "deepseek-v4-flash"],
        "default_model": "deepseek-v4-flash",
        "thinking_capable": True,
    },
    "openai": {
        "name": "OpenAI",
        "url":  "https://platform.openai.com",
        "models": ["gpt-5.4", "gpt-5", "gpt-5-mini", "gpt-5-nano"],
        "default_model": "gpt-5-mini",
        "thinking_capable": True,
    },
    "claude": {
        "name": "Anthropic Claude",
        "url":  "https://console.anthropic.com",
        "models": ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"],
        "default_model": "claude-sonnet-5-5",
        "thinking_capable": True,
    },
    "gemini": {
        "name": "Google Gemini",
        "url":  "https://aistudio.google.com",
        "models": ["gemini-3.5-flash", "gemini-3.1-pro-preview",
                   "gemini-3-flash-preview", "gemini-3.1-flash-lite"],
        "default_model": "gemini-3.5-flash",
        "thinking_capable": True,
    },
    "groq": {
        "name": "Groq (Free tier available)",
        "url":  "https://console.groq.com",
        "models": ["openai/gpt-oss-120b", "openai/gpt-oss-20b",
                   "qwen/qwen3.8-27b", "qwen/qwen3.6-27b"],
        "default_model": "openai/gpt-oss-120b",
        "thinking_capable": False,
    },
    # ── 国产大模型 ──
    "qwen": {
        "name": "通义千问 Qwen",
        "url":  "https://dashscope.console.aliyun.com",
        "models": ["qwen4-max", "qwen3.8-max", "qwen3.7-plus", "qwen3.7-max"],
        "default_model": "qwen3.7-plus",
        "thinking_capable": True,
    },
    "zhipu": {
        "name": "智谱 GLM",
        "url":  "https://open.bigmodel.cn",
        "models": ["glm-5.4", "glm-5", "glm-5.3-flash"],
        "default_model": "glm-5",
        "thinking_capable": True,
    },
    "doubao": {
        "name": "豆包 Doubao",
        "url":  "https://console.volcengine.com/ark",
        "models": ["doubao-seed-2-1-pro-260628", "doubao-seed-2-1-turbo",
                   "doubao-seed-evolving", "doubao-seed-2-0-mini-260215"],
        "default_model": "doubao-seed-2-1-pro-260628",
        "thinking_capable": True,
    },
    "kimi": {
        "name": "Kimi (Moonshot)",
        "url":  "https://platform.moonshot.cn",
        "models": ["kimi-k3.1-pro", "kimi-k3", "kimi-k2.8-preview", "kimi-k2.6"],
        "default_model": "kimi-k3",
        "thinking_capable": True,
    },
    "baidu": {
        "name": "文心一言 Baidu",
        "url":  "https://console.bce.baidu.com/qianfan",
        "models": ["ernie-5.1", "ernie-5.0", "ernie-4.5-turbo-128k"],
        "default_model": "ernie-5.1",
        "thinking_capable": False,
    },
    "spark": {
        "name": "讯飞星火 SparkDesk",
        "url":  "https://xinghuo.xfyun.cn",
        "models": ["spark-x2.6", "spark-x2.5", "xsparkx2flash", "generalv3.5"],
        "default_model": "spark-x2.6",
        "thinking_capable": False,
    },
    "mimo": {
        "name": "小米 MiMo",
        "url":  "https://mimo.mi.com",
        "models": ["mimo-v2.6-pro", "mimo-v2.6-flash",
                   "mimo-v2.6-pro-ultraspeed", "mimo-v2-flash"],
        "default_model": "mimo-v2.6-pro",
        "thinking_capable": True,
    },
    "ollama": {
        "name": "Ollama (Local, Free)",
        "url":  "https://ollama.ai",
        "models": [],
        "default_model": "qwen3.8",
        "thinking_capable": False,
    },
    "custom": {
        "name": "自定义 OpenAI 兼容（llama.cpp / LM Studio / vLLM）",
        "url":  "",
        "models": [],
        "default_model": "",
        "thinking_capable": False,
    },
}


def create_client(api_key: str = None, provider: str = "deepseek",
                  model: str = None,
                  ollama_model: str = "qwen3.8",
                  ollama_url: str = "http://localhost:11434",
                  custom_url: str = "http://127.0.0.1:8080/v1",
                  custom_model: str = "",
                  custom_timeout: int = 600) -> object:

    info = PROVIDER_INFO.get(provider, {})
    effective_model = model or info.get("default_model", "")

    if provider == "ollama":
        client = OllamaClient(model=ollama_model, base_url=ollama_url)
        if client.is_running():
            print("[OK] Ollama connected, model:", ollama_model)
        else:
            print("[WARN] Ollama not running (%s), run: ollama serve" % ollama_url)
        return client

    if provider == "custom":
        # llama.cpp / LM Studio / vLLM 等 OpenAI 兼容服务，Key 可留空
        base_url = (custom_url or "").strip() or "http://127.0.0.1:8080/v1"
        name = (model or custom_model or "").strip() or "local-model"
        client = OpenAICompatClient(
            api_key or "no-key", base_url, name, timeout=custom_timeout
        )
        print("[OK] 自定义 OpenAI 兼容接口: %s (%s)" % (base_url, name))
        return client

    if not api_key or api_key in ("", "YOUR_API_KEY_HERE"):
        print("[WARN] No API key configured, using Mock mode")
        return MockClient()

    if provider == "deepseek":
        print("[OK] DeepSeek API configured (%s)" % effective_model)
        return DeepSeekClient(api_key, model=effective_model)
    elif provider == "openai":
        print("[OK] OpenAI API configured (%s)" % effective_model)
        return OpenAIClient(api_key, model=effective_model)
    elif provider == "claude":
        print("[OK] Anthropic Claude configured (%s)" % effective_model)
        return ClaudeClient(api_key, model=effective_model)
    elif provider == "gemini":
        print("[OK] Google Gemini configured (%s)" % effective_model)
        return GeminiClient(api_key, model=effective_model)
    elif provider == "groq":
        print("[OK] Groq configured (%s)" % effective_model)
        return GroqClient(api_key, model=effective_model)
    elif provider == "qwen":
        print("[OK] 通义千问 configured (%s)" % effective_model)
        return QwenClient(api_key, model=effective_model)
    elif provider == "zhipu":
        print("[OK] 智谱 GLM configured (%s)" % effective_model)
        return ZhipuClient(api_key, model=effective_model)
    elif provider == "doubao":
        print("[OK] 豆包 configured (%s)" % effective_model)
        return DoubaoClient(api_key, model=effective_model)
    elif provider == "kimi":
        print("[OK] Kimi configured (%s)" % effective_model)
        return KimiClient(api_key, model=effective_model)
    elif provider == "baidu":
        print("[OK] 文心一言 configured (%s)" % effective_model)
        return BaiduClient(api_key, model=effective_model)
    elif provider == "spark":
        print("[OK] 讯飞星火 configured (%s)" % effective_model)
        return SparkClient(api_key, model=effective_model)
    elif provider == "mimo":
        print("[OK] 小米 MiMo configured (%s)" % effective_model)
        return MiMoClient(api_key, model=effective_model)

    print("[WARN] Unknown provider, using Mock mode")
    return MockClient()
