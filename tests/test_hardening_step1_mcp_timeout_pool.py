from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from rumiaxis.extensions.mcp_bridge import McpBridgeExtension, McpClientPool, StdioMcpClient


def _write_hanging_mcp_server(path: Path) -> None:
    path.write_text(
        """import json, sys, time

for line in sys.stdin:
    req = json.loads(line)
    rid, method = req.get("id"), req.get("method")
    if rid is None:
        continue
    if method == "initialize":
        res = {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "hang"}}
    elif method == "tools/list":
        res = {"tools": [{"name": "slow_tool", "inputSchema": {"properties": {}, "required": []}}]}
    elif method == "tools/call":
        time.sleep(15)
        res = {"content": [{"type": "text", "text": "too late"}]}
    else:
        res = {}
    print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}), flush=True)
""",
        encoding="utf-8",
    )


def _write_pid_mcp_server(path: Path) -> None:
    path.write_text(
        """import json, os, sys

for line in sys.stdin:
    req = json.loads(line)
    rid, method = req.get("id"), req.get("method")
    if rid is None:
        continue
    if method == "initialize":
        res = {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "pid"}}
    elif method == "tools/list":
        res = {"tools": [{"name": "get_pid", "inputSchema": {"properties": {}, "required": []}}]}
    elif method == "tools/call":
        res = {"content": [{"type": "text", "text": f"PID={os.getpid()}"}]}
    else:
        res = {}
    print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}), flush=True)
""",
        encoding="utf-8",
    )


def test_stdio_mcp_client_enforces_timeout_and_kills_hung_process(tmp_path: Path) -> None:
    srv = tmp_path / "hang_mcp.py"
    _write_hanging_mcp_server(srv)

    client = StdioMcpClient([sys.executable, str(srv)], timeout_s=0.4)
    try:
        tools = client.list_tools()
        assert [t["name"] for t in tools] == ["slow_tool"]
        assert client.is_alive()

        t0 = time.monotonic()
        with pytest.raises(TimeoutError):
            client.call_tool("slow_tool", {})
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, f"Timeout çok uzun sürdü: {elapsed:.2f}s"
        assert not client.is_alive(), "Zaman aşımına uğrayan MCP süreci öldürülmedi"
    finally:
        client.close()


def test_mcp_client_pool_reuses_warm_process_across_bridge_lifecycles(tmp_path: Path) -> None:
    srv = tmp_path / "pid_mcp.py"
    _write_pid_mcp_server(srv)

    pool = McpClientPool(default_timeout_s=5.0)
    cmd = [sys.executable, str(srv)]
    try:
        c1 = pool.acquire(cmd)
        ext1 = McpBridgeExtension("pid_srv", cmd, client=c1)
        out1 = c1.call_tool("get_pid", {})
        pid1 = c1.pid
        assert pid1 is not None and out1.startswith("PID=")

        # Görev sonunda ext1.close() çağrılsa bile havuzdaki sıcak süreç KAPANMAMALI
        ext1.close()
        assert c1.is_alive()

        c2 = pool.acquire(cmd)
        assert c2 is c1
        out2 = c2.call_tool("get_pid", {})
        assert out2 == out1
        assert c2.pid == pid1
    finally:
        pool.close_all()
        assert pool.size() == 0
        assert not c1.is_alive()
