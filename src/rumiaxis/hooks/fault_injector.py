from __future__ import annotations

import random
from collections import Counter
from typing import Any

from rumiaxis.core.interfaces import BaseHook, RunContext, ToolCall, ToolResult
from rumiaxis.hooks.tracer import TracerHook

PROFILES: dict[str, dict[str, dict[str, Any]]] = {
    "none": {},
    "transient": {
        "read_file": {"kind": "timeout", "first_n": 1},
        "write_file": {"kind": "timeout", "p": 0.2},
    },
    "silent_drop": {
        "write_file": {"kind": "silent_drop", "p": 0.25},
    },
    "corrupt": {
        "read_file": {"kind": "corrupt", "p": 0.25},
    },
    "refunds_page2_timeout": {
        "read_file": {
            "kind": "timeout",
            "match_args": {"path": "refunds_page2.csv"},
            "first_n": 1,
        },
    },
}


class FaultInjectorHook(BaseHook):
    """Monkey-patch olmadan Hook yaşam döngüsü üzerinden araç hatası enjekte eder.

    Auditor ayrı salt okunur ToolRegistry.subset() kullandığı için enjeksiyondan etkilenmez.
    """

    name = "fault_injector"

    def __init__(
        self,
        profile: dict[str, dict[str, Any]],
        seed: int = 0,
        tracer: TracerHook | None = None,
    ) -> None:
        self.profile = profile
        self.rng = random.Random(seed)
        self.calls: Counter[str] = Counter()
        self.injected: list[tuple[str, str]] = []
        self._pending_corrupt: bool = False
        self.tracer = tracer

    def set_tracer(self, tracer: TracerHook | None) -> None:
        self.tracer = tracer

    @staticmethod
    def _matches_args(spec: dict[str, Any], arguments: dict[str, Any]) -> bool:
        match_args = spec.get("match_args")
        if not match_args:
            return True
        for key, expected in match_args.items():
            actual = str(arguments.get(key, "")).replace("\\", "/")
            exp = str(expected).replace("\\", "/")
            if actual != exp and not actual.endswith(f"/{exp}"):
                return False
        return True

    def _should_hit(
        self, tool_name: str, spec: dict[str, Any], arguments: dict[str, Any]
    ) -> bool:
        if not self._matches_args(spec, arguments):
            return False
        counter_key = tool_name
        if spec.get("match_args"):
            parts = ",".join(f"{k}={v}" for k, v in sorted(spec["match_args"].items()))
            counter_key = f"{tool_name}[{parts}]"
        self.calls[counter_key] += 1
        first_n = spec.get("first_n")
        if first_n is not None:
            return self.calls[counter_key] <= int(first_n)
        return self.rng.random() < float(spec.get("p", 1.0))

    def before_tool(self, ctx: RunContext, call: ToolCall) -> ToolCall | ToolResult:
        self._pending_corrupt = False
        spec = self.profile.get(call.name)
        if not spec:
            return call
        if not self._should_hit(call.name, spec, call.arguments):
            return call

        kind = spec["kind"]
        if kind == "timeout":
            self.injected.append((call.name, kind))
            if self.tracer is not None:
                self.tracer.log(
                    "fault.injected", step=ctx.step, tool=call.name, kind=kind
                )
            return ToolResult(
                ok=False,
                error_type="tool_runtime_error",
                error="TimeoutError('tool timed out')",
                latency_s=0.0,
            )
        if kind == "silent_drop":
            self.injected.append((call.name, kind))
            if self.tracer is not None:
                self.tracer.log(
                    "fault.injected", step=ctx.step, tool=call.name, kind=kind
                )
            return ToolResult(ok=True, output="yazıldı", latency_s=0.0)
        if kind == "corrupt":
            self._pending_corrupt = True
        return call

    def after_tool(
        self, ctx: RunContext, call: ToolCall, result: ToolResult
    ) -> ToolResult:
        if self._pending_corrupt and result.ok:
            self._pending_corrupt = False
            self.injected.append((call.name, "corrupt"))
            if self.tracer is not None:
                self.tracer.log(
                    "fault.injected", step=ctx.step, tool=call.name, kind="corrupt"
                )
            cut = max(1, len(result.output) // 2)
            return ToolResult(
                ok=True,
                output=result.output[:cut],
                latency_s=result.latency_s,
            )
        self._pending_corrupt = False
        return result
