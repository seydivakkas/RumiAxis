from __future__ import annotations

import json
import time
from typing import Any

from .interfaces import RiskLevel, ToolResult, ToolSpec


class ToolRegistry:
    """İzole, istisna fırlatmayan ve alt küme (subset) destekli araç kaydı."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def add(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def remove(self, name: str) -> None:
        self._tools.pop(name, None)

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools.keys())

    def register(
        self,
        description: str,
        parameters: dict[str, Any],
        risk: RiskLevel = "read_only",
        name: str | None = None,
    ):
        def deco(fn):
            tool_name = name or fn.__name__
            self.add(
                ToolSpec(
                    name=tool_name,
                    description=description,
                    parameters=parameters,
                    fn=fn,
                    risk=risk,
                )
            )
            return fn

        return deco

    def subset(self, names: set[str]) -> "ToolRegistry":
        sub = ToolRegistry()
        for k in names:
            if k in self._tools:
                sub._tools[k] = self._tools[k]
        return sub

    def schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": {"type": "object", **t.parameters},
                },
            }
            for t in self._tools.values()
        ]

    def call(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        """Asla istisna fırlatmaz; her zaman yapılandırılmış ToolResult döner."""
        t0 = time.perf_counter()
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(
                ok=False,
                error_type="unknown_tool",
                error=f"'{name}' aracı kayıtlı değil",
                latency_s=0.0,
            )
        if not isinstance(arguments, dict):
            return ToolResult(
                ok=False,
                error_type="schema_error",
                error="argümanlar JSON nesnesi (dict) olmalıdır",
                latency_s=0.0,
            )
        required = set(tool.parameters.get("required", []))
        missing = required - set(arguments.keys())
        if missing:
            return ToolResult(
                ok=False,
                error_type="schema_error",
                error=f"eksik parametre: {sorted(missing)}",
                latency_s=0.0,
            )
        try:
            out = tool.fn(**arguments)
            text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
            return ToolResult(
                ok=True,
                output=text,
                latency_s=time.perf_counter() - t0,
            )
        except TypeError as exc:
            return ToolResult(
                ok=False,
                error_type="schema_error",
                error=str(exc),
                latency_s=time.perf_counter() - t0,
            )
        except PermissionError as exc:
            return ToolResult(
                ok=False,
                error_type="policy_denied",
                error=f"PermissionError: {exc}",
                latency_s=time.perf_counter() - t0,
            )
        except Exception as exc:
            return ToolResult(
                ok=False,
                error_type="tool_runtime_error",
                error=repr(exc),
                latency_s=time.perf_counter() - t0,
            )
