from __future__ import annotations

import hashlib
import json
from collections import Counter

from rumiaxis.core.interfaces import BaseHook, RunContext, ToolCall, ToolResult


class LoopGuardHook(BaseHook):
    """Aynı araç + argüman çağrısının tekrarını before_tool aşamasında kısa devre yapar."""

    name = "loop_guard"

    def __init__(self, max_repeat: int = 3) -> None:
        self.max_repeat = max_repeat
        self.counts: Counter[str] = Counter()

    def seen_too_often(self, name: str, arguments: dict) -> bool:
        raw = f"{name}:{json.dumps(arguments, sort_keys=True, ensure_ascii=False)}"
        key = hashlib.md5(raw.encode("utf-8")).hexdigest()
        self.counts[key] += 1
        return self.counts[key] > self.max_repeat

    def before_tool(self, ctx: RunContext, call: ToolCall) -> ToolCall | ToolResult:
        if self.seen_too_often(call.name, call.arguments):
            return ToolResult(
                ok=False,
                error_type="planning_loop",
                error=f"'{call.name}' aynı argümanlarla {self.max_repeat} kezden fazla tekrarlandı",
            )
        return call
