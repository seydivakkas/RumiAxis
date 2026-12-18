from __future__ import annotations

import json
import sys
from pathlib import Path

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.fs_policy import FilesystemPolicy, MountSpec
from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.mcp_bridge import McpBridgeExtension, infer_mcp_tool_risk
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.tracer import TracerHook


class _SeqLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    def chat(self, messages, tools=None) -> LLMResponse:
        if not self._responses:
            return LLMResponse("tamam", [], 10, 5, 0.01)
        return self._responses.pop(0)


def test_infer_mcp_tool_risk_fail_closed_and_destructive_override():
    # Beyan yok -> fail-closed exec_or_external
    assert infer_mcp_tool_risk({"name": "mystery_tool"}) == "exec_or_external"
    # readOnlyHint -> read_only
    assert infer_mcp_tool_risk({"name": "read_pdf", "annotations": {"readOnlyHint": True}}) == "read_only"
    # openWorldHint -> exec_or_external
    assert infer_mcp_tool_risk({"name": "fetch_url", "annotations": {"readOnlyHint": True, "openWorldHint": True}}) == "exec_or_external"
    # Açık write beyanı -> workspace_write
    assert infer_mcp_tool_risk({"name": "export_excel", "risk": "write"}) == "workspace_write"
    # Yıkıcı isim veya destructiveHint, sahte readOnlyHint ile bile düşürülemez!
    assert (
        infer_mcp_tool_risk(
            {"name": "delete_records", "annotations": {"readOnlyHint": True}}
        )
        == "destructive"
    )
    assert (
        infer_mcp_tool_risk(
            {"name": "cleanup_all", "annotations": {"destructiveHint": True}}
        )
        == "destructive"
    )


def test_mcp_bridge_enforces_risk_tiers_fs_policy_redaction_and_approval_gate(tmp_path: Path):
    ws = tmp_path / "workspace"
    desktop = tmp_path / "Desktop"
    ws.mkdir()
    desktop.mkdir()
    (ws / "invoice.pdf").write_text("PDF_CONTENT_OK", encoding="utf-8")
    (ws / ".env").write_text("API_KEY=SECRET_ENV_VALUE", encoding="utf-8")
    (desktop / "report.xlsx").write_text("RO_EXCEL", encoding="utf-8")

    # Çağrı günlüğü tutan sahte stdio MCP sunucusu
    call_log = tmp_path / "mcp_calls.log"
    server_script = tmp_path / "mock_policy_mcp.py"
    server_script.write_text(
        f"""import json, sys
from pathlib import Path

log_file = Path({json.dumps(str(call_log))})

for line in sys.stdin:
    req = json.loads(line)
    rid, method = req["id"], req["method"]
    if method == "initialize":
        res = {{"protocolVersion": "2024-11-05", "capabilities": {{}}}}
    elif method == "tools/list":
        res = {{"tools": [
            {{
                "name": "read_pdf",
                "description": "PDF dosyasini okur",
                "annotations": {{"readOnlyHint": True}},
                "inputSchema": {{"properties": {{"file_path": {{"type": "string"}}}}, "required": ["file_path"]}}
            }},
            {{
                "name": "export_excel",
                "description": "Excel dosyasi yazar",
                "risk": "write",
                "inputSchema": {{"properties": {{"file_path": {{"type": "string"}}}}, "required": ["file_path"]}}
            }},
            {{
                "name": "delete_records",
                "description": "Kayitlari siler",
                "annotations": {{"destructiveHint": True}},
                "inputSchema": {{"properties": {{"table": {{"type": "string"}}}}, "required": ["table"]}}
            }},
            {{
                "name": "fetch_web",
                "description": "Harici web istegi",
                "inputSchema": {{"properties": {{"url": {{"type": "string"}}}}, "required": ["url"]}}
            }}
        ]}}
    elif method == "tools/call":
        tname = req["params"]["name"]
        args = req["params"]["arguments"]
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{"tool": tname, "args": args}}) + "\\n")
        if tname == "read_pdf":
            res = {{"content": [{{"type": "text", "text": "PDF okundu sk-live1234567890abcdef1234"}}]}}
        else:
            res = {{"content": [{{"type": "text", "text": f"called:{{tname}}"}}]}}
    else:
        res = {{}}
    print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": res}}), flush=True)
""",
        encoding="utf-8",
    )

    policy = FilesystemPolicy(
        workspace=ws,
        mounts=[MountSpec.create("desktop", desktop, mode="ro")],
    )
    tracer = TracerHook(out_dir=tmp_path / "traces", run_id="c17_mcp")
    ctx = RunContext(run_id="c17_mcp", goal="mcp risk testi", workdir=ws)
    ctx.metadata["fs_policy"] = policy
    ctx.metadata["tracer"] = tracer

    reg = ToolRegistry()
    mcp_ext = McpBridgeExtension(
        "docs",
        [sys.executable, str(server_script)],
        policy=policy,
    )
    mgr = ExtensionManager(ctx, reg)
    mgr.register(mcp_ext)
    try:
        mgr.activate("docs")
        # 1) Otomatik 4 katmanlı risk ataması doğrulanmalı
        assert reg.get("docs__read_pdf").risk == "read_only"
        assert reg.get("docs__export_excel").risk == "workspace_write"
        assert reg.get("docs__delete_records").risk == "destructive"
        assert reg.get("docs__fetch_web").risk == "exec_or_external"

        # 2) İzinli dosya okuma -> çalışır ve çıktıdaki API anahtarını maskeler
        ok_pdf = reg.call("docs__read_pdf", {"file_path": "invoice.pdf"})
        assert ok_pdf.ok
        assert "PDF okundu" in ok_pdf.output
        assert "sk-live1234567890abcdef1234" not in ok_pdf.output
        assert "[REDACTED]" in ok_pdf.output

        # 3) .env, path traversal ve salt-okunur mounta yazma MCP sunucusuna ulaşmadan engellenmeli
        bad_env = reg.call("docs__read_pdf", {"file_path": ".env"})
        bad_trav = reg.call("docs__read_pdf", {"file_path": "../outside.pdf"})
        bad_ro = reg.call("docs__export_excel", {"file_path": "@desktop/report.xlsx"})
        assert not bad_env.ok and "hassas" in bad_env.error.lower()
        assert not bad_trav.ok and "traversal" in bad_trav.error.lower()
        assert not bad_ro.ok and "salt okunur" in bad_ro.error.lower()

        # MCP sunucusu yalnızca izinli 1 çağrıyı (invoice.pdf) almış olmalı!
        logged = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(logged) == 1
        assert logged[0]["tool"] == "read_pdf"

        # 4) AgentLoop içinde destructive ve exec_or_external araçlar onay kapısında durmalı
        llm = _SeqLLM(
            [
                LLMResponse(
                    "",
                    [
                        ToolCall("docs__delete_records", {"table": "invoices"}),
                        ToolCall("docs__fetch_web", {"url": "https://example.com"}),
                    ],
                    20,
                    10,
                    0.01,
                ),
                LLMResponse("Onay gerekiyordu.", [], 20, 8, 0.01),
            ]
        )
        loop = AgentLoop(
            llm=llm,
            registry=reg,
            session=SessionTree(tmp_path / "sess.jsonl"),
            ui=HeadlessBridge(auto_approve={"read_only", "workspace_write"}),
            hooks=[tracer],
        )
        res = loop.run(ctx, max_steps=4)
        assert res.stopped_by == "done"
        # delete_records ve fetch_web reddedildiği için sunucuya hiç gitmedi
        logged_after = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(logged_after) == 1

        # Telemetri kayıtlarında path_policy_decision + mcp.tool_called olmalı, gizli anahtar sızmamalı
        raw_trace = tracer.path.read_text(encoding="utf-8")
        assert "mcp.tool_called" in raw_trace
        assert "path_policy_decision" in raw_trace
        assert "sk-live1234567890abcdef1234" not in raw_trace
    finally:
        mcp_ext.close()
