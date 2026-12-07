"""流式 LLM 调用（OpenAI 兼容 SSE）。

优先复用主配置里的 provider / key / model；Claude、Gemini 等非 OpenAI
格式的厂商自动退回一次性 generate，保证功能不中断。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Dict, Iterator, List


def _resolve_client(cfg: Dict[str, Any]):
    from engine.llm_client import create_client

    provider = str(cfg.get("api_provider") or "deepseek")
    key = str(
        cfg.get("api_key")
        or (cfg.get("api_keys") or {}).get(provider)
        or ""
    )
    client = create_client(
        api_key=key,
        provider=provider,
        model=cfg.get("llm_model") or None,
        ollama_model=cfg.get("ollama_model") or "qwen3.8",
        ollama_url=cfg.get("ollama_url") or "http://localhost:11434",
        custom_url=cfg.get("custom_url") or "http://127.0.0.1:8080/v1",
        custom_model=cfg.get("custom_model") or "",
    )
    return provider, key, client


def _openai_base(provider: str, cfg: Dict[str, Any], client) -> str:
    if provider == "ollama":
        url = str(cfg.get("ollama_url") or "http://localhost:11434").rstrip("/")
        return url + "/v1"
    return str(getattr(client, "base_url", "") or "")


def iter_stream(
    messages: List[Dict[str, str]],
    cfg: Dict[str, Any],
    max_tokens: int = 300,
    temperature: float = 0.7,
) -> Iterator[str]:
    """逐段产出回复文本。失败抛 RuntimeError。"""
    provider, key, client = _resolve_client(cfg)
    base = _openai_base(provider, cfg, client)

    if not base:
        # Claude / Gemini / Mock：没有 OpenAI 兼容入口，退回整段生成
        text = client.generate(
            messages=messages, max_tokens=max_tokens, temperature=temperature
        )
        if text:
            yield text
        return

    model = str(getattr(client, "model", "") or cfg.get("llm_model") or "")
    base_body: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": True,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    body = dict(base_body)
    extra = {}
    # 快速语音关掉思考，降低首 token 延迟
    try:
        extra = client._build_thinking_params(False, None, None)  # type: ignore[attr-defined]
        if extra:
            body.update(extra)
            body.pop("temperature", None)
    except Exception:
        extra = {}

    headers = {"Content-Type": "application/json; charset=utf-8"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    url = f"{base.rstrip('/')}/chat/completions"

    def _run(payload_body: Dict[str, Any]) -> Iterator[str]:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload_body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            for raw in resp:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    data = json.loads(payload)
                except Exception:
                    continue
                choices = data.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                text = delta.get("content")
                if text:
                    yield str(text)

    try:
        yield from _run(body)
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        low = err.lower()
        if extra and exc.code == 400 and ("thinking" in low or "reasoning" in low):
            yield from _run(base_body)
        else:
            raise RuntimeError(f"LLM HTTP {exc.code}: {err[:300]}")
    except urllib.error.URLError as exc:
        raise RuntimeError(f"LLM 网络错误: {exc.reason}")
