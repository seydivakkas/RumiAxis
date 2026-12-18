from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Protocol

RiskLevel = Literal["read_only", "workspace_write", "destructive", "exec_or_external"]
NodeKind = Literal["system", "user", "assistant", "tool", "audit", "branch_summary"]


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolResult:
    ok: bool
    output: str = ""
    error: str = ""
    error_type: str = ""
    latency_s: float = 0.0

    def to_message_content(self) -> str:
        if self.ok:
            return self.output
        tag = self.error_type or "error"
        return f"HATA[{tag}]: {self.error}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "output": self.output,
            "error": self.error,
            "error_type": self.error_type,
            "latency_s": round(self.latency_s, 4),
        }


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    fn: Callable[..., Any]
    risk: RiskLevel = "read_only"


@dataclass
class LLMResponse:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_s: float = 0.0
    load_duration_ns: int = 0
    prompt_eval_duration_ns: int = 0
    eval_duration_ns: int = 0
    generation_tps: float = 0.0
    role: Literal["agent", "auditor"] = "agent"


class LLMClient(Protocol):
    def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> LLMResponse: ...


@dataclass
class SessionNode:
    node_id: str
    parent_id: str | None
    kind: NodeKind
    payload: dict[str, Any]
    ts: float
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunContext:
    run_id: str
    goal: str
    workdir: Path
    step: int = 0
    status: str = "running"  # running | done | max_steps | escalated
    prompt_tokens: int = 0
    completion_tokens: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


class Hook(Protocol):
    name: str

    def before_llm(
        self, ctx: RunContext, messages: list[dict[str, Any]]
    ) -> list[dict[str, Any]]: ...

    def after_llm(self, ctx: RunContext, response: LLMResponse) -> None: ...

    def before_tool(self, ctx: RunContext, call: ToolCall) -> ToolCall | ToolResult: ...

    def after_tool(
        self, ctx: RunContext, call: ToolCall, result: ToolResult
    ) -> ToolResult: ...


class BaseHook:
    """Varsayılan no-op uygulama; alt sınıflar yalnızca ilgili metodu ezer."""

    name: str = "base_hook"

    def before_llm(
        self, ctx: RunContext, messages: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        return messages

    def after_llm(self, ctx: RunContext, response: LLMResponse) -> None:
        return None

    def before_tool(self, ctx: RunContext, call: ToolCall) -> ToolCall | ToolResult:
        return call

    def after_tool(
        self, ctx: RunContext, call: ToolCall, result: ToolResult
    ) -> ToolResult:
        return result

    def on_run_start(self, ctx: RunContext, max_steps: int = 15) -> None:
        return None

    def on_run_end(self, ctx: RunContext, stopped_by: str, wall_s: float = 0.0) -> None:
        return None


class Extension(Protocol):
    name: str
    summary: str
    always_active: bool

    def tools(self, ctx: RunContext) -> list[ToolSpec]: ...

    def hooks(self, ctx: RunContext) -> list[Hook]: ...

    def prompt_fragment(self) -> str: ...


class UIBridge(Protocol):
    def on_event(self, node: SessionNode) -> None: ...

    def confirm_action(self, call: ToolCall, risk: RiskLevel) -> bool: ...

    def escalate(self, summary: str) -> tuple[Literal["continue", "abort"], str]: ...
