from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

from rumiaxis.core.interfaces import RunContext
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.extensions.fs_core import FsCoreExtension


class StdioMcpServer:
    """RumiAxis ToolRegistry'yi standart MCP JSON-RPC 2.0 (stdio) sunucusu olarak dışarı açar."""

    def __init__(
        self,
        registry: ToolRegistry,
        server_name: str = "rumiaxis-mcp",
        version: str = "0.1.0",
    ) -> None:
        self.registry = registry
        self.server_name = server_name
        self.version = version

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        rid = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": self.server_name, "version": self.version},
                },
            }

        if method == "tools/list":
            tools = []
            for spec in self.registry._tools.values():
                tools.append(
                    {
                        "name": spec.name,
                        "description": spec.description,
                        "inputSchema": {"type": "object", **spec.parameters},
                    }
                )
            return {"jsonrpc": "2.0", "id": rid, "result": {"tools": tools}}

        if method == "tools/call":
            name = params.get("name", "")
            args = params.get("arguments") or {}
            res = self.registry.call(name, args)
            text = res.output if res.ok else f"HATA[{res.error_type}]: {res.error}"
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "isError": not res.ok,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": rid,
            "error": {"code": -32601, "message": f"Desteklenmeyen metot: {method}"},
        }

    def serve(self, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> None:
        for line in stdin:
            if not line.strip():
                continue
            try:
                req = json.loads(line)
                resp = self.handle_request(req)
            except Exception as exc:
                resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": str(exc)},
                }
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()


def main() -> None:
    workdir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("workspace")
    ctx = RunContext(run_id="mcp_server", goal="mcp", workdir=workdir)
    reg = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx):
        reg.add(spec)
    StdioMcpServer(reg).serve()


if __name__ == "__main__":
    main()
