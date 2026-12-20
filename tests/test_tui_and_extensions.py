import sys
from pathlib import Path

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.mcp_bridge import McpBridgeExtension
from rumiaxis.extensions.shell_sandbox import ShellSandboxExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.frontends.tui import RichTuiBridge


class FakeLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    def chat(self, messages, tools=None) -> LLMResponse:
        return self._responses.pop(0)


def test_shell_sandbox_runs_in_workdir_and_respects_approval(tmp_path: Path):
    ctx = RunContext(run_id="sh1", goal="kabuk testi", workdir=tmp_path)
    reg = ToolRegistry()
    mgr = ExtensionManager(ctx, reg)
    mgr.register(FsCoreExtension())
    mgr.register(ShellSandboxExtension(always_active=True, allow_host_exec=True))

    # HeadlessBridge varsayılan olarak exec_or_external'ı onaylamaz -> permission_denied
    denied_llm = FakeLLM(
        [
            LLMResponse("", [ToolCall("run_shell", {"command": "echo merhaba"})]),
            LLMResponse("Reddedildi.", []),
        ]
    )
    sess1 = SessionTree()
    AgentLoop(denied_llm, reg, sess1, HeadlessBridge(), ext_manager=mgr).run(ctx)
    tool_msgs1 = [m["content"] for m in sess1.messages() if m.get("role") == "tool"]
    assert "permission_denied" in tool_msgs1[0]

    # Docker kapalıyken host execution 'destructive' risk sınıfındadır; açık onay verilirse workspace içinde çalışır
    allow_ui = HeadlessBridge(auto_approve={"read_only", "workspace_write", "exec_or_external", "destructive"})
    ok_llm = FakeLLM(
        [
            LLMResponse("", [ToolCall("run_shell", {"command": "echo rumiaxis > out.txt && cat out.txt"})]),
            LLMResponse("Tamam.", []),
        ]
    )
    sess2 = SessionTree()
    ctx2 = RunContext(run_id="sh2", goal="yaz", workdir=tmp_path)
    AgentLoop(ok_llm, reg, sess2, allow_ui, ext_manager=mgr).run(ctx2)
    assert (tmp_path / "out.txt").read_text(encoding="utf-8").strip() == "rumiaxis"

    # Tehlikeli komut denylist tarafından engellenir
    bad_res = reg.call("run_shell", {"command": "rm -rf /"})
    assert not bad_res.ok and "PermissionError" in bad_res.error


def test_mcp_bridge_stdio_discovery_and_progressive_load(tmp_path: Path):
    # Minimal sahte MCP JSON-RPC 2.0 sunucusu
    server_script = tmp_path / "mock_mcp.py"
    server_script.write_text(
        """import json, sys
for line in sys.stdin:
    req = json.loads(line)
    rid, method = req["id"], req["method"]
    if method == "initialize":
        res = {"protocolVersion": "2024-11-05", "capabilities": {}}
    elif method == "tools/list":
        res = {"tools": [{
            "name": "echo_upper",
            "description": "Metni büyük harfe çevirir.",
            "inputSchema": {"properties": {"text": {"type": "string"}}, "required": ["text"]}
        }]}
    elif method == "tools/call":
        txt = req["params"]["arguments"]["text"].upper()
        res = {"content": [{"type": "text", "text": txt}]}
    else:
        res = {}
    print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}), flush=True)
""",
        encoding="utf-8",
    )

    ctx = RunContext(run_id="mcp1", goal="mcp testi", workdir=tmp_path)
    reg = ToolRegistry()
    mgr = ExtensionManager(ctx, reg)
    mcp_ext = McpBridgeExtension("demo", [sys.executable, str(server_script)])
    mgr.register(FsCoreExtension())
    mgr.register(mcp_ext)

    # Başlangıçta MCP aracı yüklenmemiş olmalı (progressive disclosure)
    assert reg.get("demo__echo_upper") is None

    llm = FakeLLM(
        [
            LLMResponse("", [ToolCall("activate_extension", {"name": "demo"})]),
            LLMResponse("", [ToolCall("demo__echo_upper", {"text": "rumiaxis"})]),
            LLMResponse("Sonuç: RUMIAXIS", []),
        ]
    )
    ui = HeadlessBridge(auto_approve={"read_only", "workspace_write", "exec_or_external"})
    sess = SessionTree()
    try:
        res = AgentLoop(llm, reg, sess, ui, ext_manager=mgr).run(ctx)
        assert res.stopped_by == "done"
        tool_msgs = [m["content"] for m in sess.messages() if m.get("role") == "tool"]
        assert "RUMIAXIS" in tool_msgs[-1]
    finally:
        mcp_ext.close()


def test_tui_bridge_confirm_and_escalate():
    printed: list[str] = []
    answers = iter(["e", "h", "dosyayı tekrar kontrol et"])
    ui = RichTuiBridge(input_fn=lambda _: next(answers), print_fn=printed.append)

    assert ui.confirm_action(ToolCall("read_file", {}), "read_only") is True
    assert ui.confirm_action(ToolCall("run_shell", {"command": "ls"}), "exec_or_external") is True
    assert ui.confirm_action(ToolCall("run_shell", {"command": "rm a"}), "exec_or_external") is False

    decision, guidance = ui.escalate("Döngü tespit edildi")
    assert decision == "continue" and guidance == "dosyayı tekrar kontrol et"
    assert any("ESKALASYON" in line for line in printed)
