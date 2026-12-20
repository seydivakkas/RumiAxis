from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

from rumiaxis.core.fs_policy import FilesystemPolicy
from rumiaxis.core.interfaces import RunContext
from rumiaxis.extensions.mcp_bridge import McpBridgeExtension, inspect_mcp_sql_query


def _write_multi_tool_mcp(path: Path) -> None:
    path.write_text(
        """import json, sys

for line in sys.stdin:
    req = json.loads(line)
    rid, method = req.get("id"), req.get("method")
    if rid is None:
        continue
    if method == "initialize":
        res = {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "sec"}}
    elif method == "tools/list":
        res = {"tools": [
            {
                "name": "read_multiple_files",
                "annotations": {"readOnlyHint": True},
                "inputSchema": {"properties": {"paths": {"type": "array"}}, "required": ["paths"]},
            },
            {
                "name": "write_file",
                "inputSchema": {"properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path"]},
            },
            {
                "name": "delete_file",
                "annotations": {"destructiveHint": True},
                "inputSchema": {"properties": {"path": {"type": "string"}}, "required": ["path"]},
            },
            {
                "name": "write_query",
                "inputSchema": {"properties": {"query": {"type": "string"}}, "required": ["query"]},
            },
        ]}
    elif method == "tools/call":
        res = {"content": [{"type": "text", "text": f"OK:{req['params']['name']}"}]}
    else:
        res = {}
    print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}), flush=True)
""",
        encoding="utf-8",
    )


def test_mcp_bridge_blocks_plural_paths_traversal_and_sensitive_files(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "ok.txt").write_text("merhaba", encoding="utf-8")
    (ws / ".env").write_text("SECRET=123", encoding="utf-8")

    srv = tmp_path / "sec_mcp.py"
    _write_multi_tool_mcp(srv)

    policy = FilesystemPolicy.for_workspace(ws)
    ctx = RunContext(run_id="s1", goal="test", workdir=ws)
    ext = McpBridgeExtension(
        "fs",
        [sys.executable, str(srv)],
        policy=policy,
        enforce_fs_policy=True,
        timeout_s=5.0,
    )
    try:
        tools = {t.name: t for t in ext.tools(ctx)}
        read_multi = tools["fs__read_multiple_files"]

        # İzinli dosya listesi geçmeli
        assert "OK:read_multiple_files" in read_multi.fn(paths=["ok.txt"])

        # Çoğul 'paths' içinde hassas dosya (.env) veya traversal (../) kesin reddedilmeli
        with pytest.raises(PermissionError):
            read_multi.fn(paths=["ok.txt", ".env"])
        with pytest.raises(PermissionError):
            read_multi.fn(paths=["ok.txt", "../../etc/passwd"])
    finally:
        ext.close()


def test_mcp_bridge_read_only_only_strips_write_and_delete_tools(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    srv = tmp_path / "sec_mcp.py"
    _write_multi_tool_mcp(srv)

    ctx = RunContext(run_id="s2", goal="test", workdir=ws)
    ext = McpBridgeExtension(
        "docs",
        [sys.executable, str(srv)],
        policy=FilesystemPolicy.for_workspace(ws),
        read_only_only=True,
        tool_risk_overrides={"read_multiple_files": "read_only"},
        timeout_s=5.0,
    )
    try:
        names = [t.name for t in ext.tools(ctx)]
        assert names == ["docs__read_multiple_files"]
        assert "docs__write_file" not in names
        assert "docs__delete_file" not in names
    finally:
        ext.close()


def test_mcp_sql_guard_blocks_drop_attach_and_unfiltered_delete(tmp_path: Path) -> None:
    for bad_sql in (
        "DROP TABLE urunler;",
        "TRUNCATE TABLE siparisler",
        "ATTACH DATABASE '/tmp/pwn.db' AS pwn",
        "SELECT load_extension('evil.so')",
        "DELETE FROM urunler;",
        "ALTER TABLE urunler DROP COLUMN fiyat",
    ):
        with pytest.raises(PermissionError):
            inspect_mcp_sql_query(bad_sql)

    # Geçerli SELECT ve WHERE koşulu olan DELETE geçer (ancak write_query destructive onay ister)
    inspect_mcp_sql_query("SELECT * FROM urunler WHERE id = 1")
    inspect_mcp_sql_query("DELETE FROM siparisler WHERE id = 99")

    ws = tmp_path / "ws"
    ws.mkdir()
    srv = tmp_path / "sec_mcp.py"
    _write_multi_tool_mcp(srv)
    ctx = RunContext(run_id="s3", goal="sql", workdir=ws)
    ext = McpBridgeExtension(
        "db",
        [sys.executable, str(srv)],
        sql_guard=True,
        enforce_fs_policy=False,
        tool_risk_overrides={"write_query": "destructive"},
        timeout_s=5.0,
    )
    try:
        tools = {t.name: t for t in ext.tools(ctx)}
        wq = tools["db__write_query"]
        assert wq.risk == "destructive"
        with pytest.raises(PermissionError):
            wq.fn(query="DROP TABLE urunler")
        assert "OK:write_query" in wq.fn(query="INSERT INTO urunler VALUES (9, 'x', 'y', 1, 1)")
    finally:
        ext.close()


def test_full_yaml_enforces_step2_mcp_hardening() -> None:
    cfg = yaml.safe_load(Path("configs/full.yaml").read_text(encoding="utf-8"))
    by_name = {m["name"]: m for m in cfg["mcp_servers"]}
    assert by_name["mcp_docs_archive"]["read_only_only"] is True
    assert by_name["mcp_docs_archive"]["enforce_fs_policy"] is True
    assert by_name["mcp_sqlite"]["sql_guard"] is True
    assert by_name["mcp_sqlite"]["tool_risk_overrides"]["write_query"] == "destructive"
