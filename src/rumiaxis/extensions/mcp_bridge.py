from __future__ import annotations

import json
import subprocess
from typing import Any

from rumiaxis.core.interfaces import Hook, RunContext, ToolSpec


class StdioMcpClient:
    """Ek bağımlılık gerektirmeyen yalın MCP JSON-RPC 2.0 (stdio) istemcisi."""

    def __init__(self, command: list[str], cwd: str | None = None) -> None:
        self.command = command
        self.cwd = cwd
        self._proc: subprocess.Popen[str] | None = None
        self._req_id = 0

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._proc = subprocess.Popen(
            self.command,
            cwd=self.cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "rumiaxis", "version": "0.1.0"},
            },
        )

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise RuntimeError("MCP sunucusu başlatılmadı")
        self._req_id += 1
        req = {
            "jsonrpc": "2.0",
            "id": self._req_id,
            "method": method,
            "params": params or {},
        }
        self._proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

        line = self._proc.stdout.readline()
        if not line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"MCP sunucusu yanıt vermedi: {err.strip()}")
        resp = json.loads(line)
        if "error" in resp and resp["error"] is not None:
            raise RuntimeError(f"MCP hatası: {resp['error']}")
        return resp.get("result", {})

    def list_tools(self) -> list[dict[str, Any]]:
        self.start()
        return list(self._rpc("tools/list").get("tools", []))

    def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        self.start()
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        content = result.get("content", [])
        if isinstance(content, list):
            parts = [
                str(item.get("text", item)) if isinstance(item, dict) else str(item)
                for item in content
            ]
            return "\n".join(parts)
        return json.dumps(result, ensure_ascii=False)

    def close(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                self._proc.kill()
            self._proc = None


class McpBridgeExtension:
    """Goose tarzı MCP sunucusu köprüsü — sunucudaki araçları dinamik ToolSpec olarak açar."""

    always_active = False

    def __init__(
        self,
        name: str,
        command: list[str],
        summary: str = "Harici MCP sunucusu araçlarını bağlar.",
        always_active: bool = False,
    ) -> None:
        self.name = name
        self.summary = summary
        self.always_active = always_active
        self.client = StdioMcpClient(command)

    def tools(self, ctx: RunContext) -> list[ToolSpec]:
        specs: list[ToolSpec] = []
        for item in self.client.list_tools():
            tname = item["name"]
            desc = item.get("description", f"MCP aracı: {tname}")
            schema = item.get("inputSchema") or {"properties": {}, "required": []}
            params = {
                "properties": schema.get("properties", {}),
                "required": schema.get("required", []),
            }

            def _make_fn(tool_name: str):
                def _call(**kwargs: Any) -> str:
                    return self.client.call_tool(tool_name, kwargs)

                return _call

            specs.append(
                ToolSpec(
                    name=f"{self.name}__{tname}",
                    description=desc,
                    parameters=params,
                    fn=_make_fn(tname),
                    risk="exec_or_external",
                )
            )
        return specs

    def hooks(self, ctx: RunContext) -> list[Hook]:
        return []

    def prompt_fragment(self) -> str:
        return f"'{self.name}' MCP sunucusu bağlı; araçlar '{self.name}__<araç>' ön ekiyle çağrılır."

    def close(self) -> None:
        self.client.close()
