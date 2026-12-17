from __future__ import annotations

import json
import time
from typing import Any, Literal

import httpx

from rumiaxis.core.interfaces import LLMResponse, ToolCall
from rumiaxis.llm.react_parser import parse_react_tool_calls


def _parse_arguments(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError:
            return {"_raw": raw}
    return {"value": raw}


def compute_generation_tps(eval_count: int, eval_duration_ns: int | None) -> float:
    """Model üretim hızı (token/sn): eval_count / (eval_duration_ns / 1e9).

    Sıfıra bölünmeye ve eksik alanlara karşı korumalıdır; uçtan uca görev hızı
    değil, yalnızca model üretim hızıdır.
    """
    if not eval_count or not eval_duration_ns or eval_duration_ns <= 0:
        return 0.0
    return round(eval_count / (eval_duration_ns / 1e9), 2)


def _safe_int(value: Any) -> int:
    try:
        return max(0, int(value)) if value is not None else 0
    except (TypeError, ValueError):
        return 0


class OllamaClient:
    """Ollama /api/chat istemcisi (tek JSON ayrıştırma + güvenli tool_calls + ReAct fallback)."""

    def __init__(
        self,
        model: str = "qwen3.5:4b",
        host: str = "http://localhost:11434",
        num_ctx: int = 8192,
        temperature: float = 0.2,
        timeout: float = 300.0,
        react_fallback: bool = True,
        think: bool | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.model = model
        self.host = host.rstrip("/")
        self.options = {"num_ctx": num_ctx, "temperature": temperature}
        self.react_fallback = react_fallback
        self.think = think
        self.http = http_client or httpx.Client(timeout=timeout)

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        response_format: str | dict[str, Any] | None = None,
        role: Literal["agent", "auditor"] = "agent",
    ) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "options": self.options,
        }
        if tools:
            payload["tools"] = tools
        if self.think is not None:
            payload["think"] = self.think
        if response_format is not None:
            payload["format"] = response_format

        t0 = time.perf_counter()
        resp = self.http.post(f"{self.host}/api/chat", json=payload)
        resp.raise_for_status()
        data = resp.json()
        latency_s = time.perf_counter() - t0

        msg = data.get("message") or {}
        content = msg.get("content") or ""

        calls = [
            ToolCall(
                name=c["function"]["name"],
                arguments=_parse_arguments(c["function"].get("arguments")),
            )
            for c in msg.get("tool_calls") or []
            if "function" in c and "name" in c["function"]
        ]
        if not calls and self.react_fallback and tools:
            calls = parse_react_tool_calls(content)

        prompt_tokens = _safe_int(data.get("prompt_eval_count"))
        completion_tokens = _safe_int(data.get("eval_count"))
        load_duration_ns = _safe_int(data.get("load_duration"))
        prompt_eval_duration_ns = _safe_int(data.get("prompt_eval_duration"))
        eval_duration_ns = _safe_int(data.get("eval_duration"))
        gen_tps = compute_generation_tps(completion_tokens, eval_duration_ns)

        return LLMResponse(
            content=content,
            tool_calls=calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_s=latency_s,
            load_duration_ns=load_duration_ns,
            prompt_eval_duration_ns=prompt_eval_duration_ns,
            eval_duration_ns=eval_duration_ns,
            generation_tps=gen_tps,
            role=role,
        )
