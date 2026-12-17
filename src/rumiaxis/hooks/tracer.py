from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from rumiaxis.core.interfaces import BaseHook, LLMResponse, RunContext, ToolCall, ToolResult


class TracerHook(BaseHook):
    """Her LLM ve araç adımını trace_{run_id}.jsonl dosyasına yazar."""

    name = "tracer"

    def __init__(self, out_dir: Path | str = "experiments/results/traces", run_id: str = "run") -> None:
        self.run_id = run_id
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.out_dir / f"trace_{self.run_id}.jsonl"

    def log(self, event: str, step: int = 0, **data: Any) -> None:
        rec = {
            "run_id": self.run_id,
            "step": step,
            "ts": time.time(),
            "event": event,
            **data,
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def after_llm(self, ctx: RunContext, response: LLMResponse) -> None:
        self.log(
            "llm_call",
            step=ctx.step,
            content=response.content,
            tool_calls=[{"name": c.name, "arguments": c.arguments} for c in response.tool_calls],
            prompt_tokens=response.prompt_tokens,
            completion_tokens=response.completion_tokens,
            latency_s=round(response.latency_s, 3),
        )

    def after_tool(self, ctx: RunContext, call: ToolCall, result: ToolResult) -> ToolResult:
        self.log(
            "tool_call",
            step=ctx.step,
            name=call.name,
            arguments=call.arguments,
            **result.to_dict(),
        )
        return result
