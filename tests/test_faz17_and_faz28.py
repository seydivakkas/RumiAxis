import os
import sys
from pathlib import Path

import httpx

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.mcp_bridge import McpBridgeExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.code_auditor import CodeVerifierHook
from rumiaxis.hooks.loop_guard import LoopGuardHook
from rumiaxis.hooks.recovery import RecoveryHook
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.hooks.working_memory import WorkingMemoryHook
from rumiaxis.llm.ollama_client import OllamaClient
from rumiaxis.llm.react_parser import parse_react_tool_calls
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.recovery.strategies import Policy
from rumiaxis.state.schema import TaskState


class FakeLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    def chat(self, messages, tools=None) -> LLMResponse:
        return self._responses.pop(0)


def test_react_text_fallback_in_ollama_client():
    text = 'Thought: Hesaplamam gerek.\nAction: calculator\nAction Input: {"expression": "6*7"}'
    calls = parse_react_tool_calls(text)
    assert len(calls) == 1 and calls[0].name == "calculator" and calls[0].arguments == {"expression": "6*7"}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"message": {"content": text}, "prompt_eval_count": 10, "eval_count": 8},
        )

    client = OllamaClient(
        react_fallback=True,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    resp = client.chat(
        [{"role": "user", "content": "6*7"}],
        tools=[{"type": "function", "function": {"name": "calculator"}}],
    )
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].name == "calculator"


def test_rumiaxis_mcp_server_roundtrip_with_mcp_bridge(tmp_path: Path):
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    cmd = [
        sys.executable,
        "-c",
        f"import sys; sys.path.insert(0, {src_dir!r}); "
        "from rumiaxis.frontends.mcp_server import main; main()",
        str(tmp_path),
    ]
    ctx = RunContext(run_id="srv1", goal="mcp roundtrip", workdir=tmp_path)
    reg = ToolRegistry()
    mgr = ExtensionManager(ctx, reg)
    bridge = McpBridgeExtension("rumi_srv", cmd, always_active=True)
    mgr.register(bridge)

    try:
        res = reg.call("rumi_srv__calculator", {"expression": "9*9"})
        assert res.ok and res.output == "81"
        wres = reg.call("rumi_srv__write_file", {"path": "mcp_ok.txt", "content": "81"})
        assert wres.ok and (tmp_path / "mcp_ok.txt").read_text(encoding="utf-8") == "81"
    finally:
        bridge.close()


def test_code_verifier_catches_syntax_error_and_self_heals(tmp_path: Path):
    state = TaskState(task_id="cv1", goal="app.py yaz")
    wm = WorkingMemory(state)
    ctx = RunContext(run_id="cv1", goal=state.goal, workdir=tmp_path)
    reg = ToolRegistry()
    mgr = ExtensionManager(ctx, reg)
    mgr.register(FsCoreExtension())
    tracer = TracerHook(out_dir=tmp_path / "traces", run_id="cv1")
    ui = HeadlessBridge()

    llm = FakeLLM(
        [
            LLMResponse("", [ToolCall("write_file", {"path": "app.py", "content": "def broken(:\n    pass\n"})]),
            LLMResponse("", [ToolCall("write_file", {"path": "app.py", "content": "def ok():\n    return 42\n"})]),
            LLMResponse("Düzeltildi ve doğrulandı.", []),
        ]
    )
    sess = SessionTree()
    loop = AgentLoop(
        llm,
        reg,
        sess,
        ui,
        hooks=[
            CodeVerifierHook(run_pytest=False, tracer=tracer),
            RecoveryHook(reg, wm, ui, policy=Policy(backoff_base_s=0.0), tracer=tracer, session=sess),
            WorkingMemoryHook(wm),
            tracer,
        ],
        ext_manager=mgr,
    )
    res = loop.run(ctx)
    assert res.stopped_by == "done"
    assert "return 42" in (tmp_path / "app.py").read_text(encoding="utf-8")
    trace_text = tracer.path.read_text(encoding="utf-8")
    assert '"event": "code_audit"' in trace_text
    assert '"passed": false' in trace_text
    assert '"passed": true' in trace_text


def test_branching_recovery_rewinds_session_tree_on_replan(tmp_path: Path):
    state = TaskState(task_id="br1", goal="dallanmalı kurtarma")
    wm = WorkingMemory(state)
    ctx = RunContext(run_id="br1", goal=state.goal, workdir=tmp_path)
    reg = ToolRegistry()
    mgr = ExtensionManager(ctx, reg)
    mgr.register(FsCoreExtension())
    sess = SessionTree(path=tmp_path / "sess.jsonl")
    tracer = TracerHook(out_dir=tmp_path / "traces", run_id="br1")
    ui = HeadlessBridge()

    llm = FakeLLM(
        [
            LLMResponse("", [ToolCall("write_file", {"path": "good.txt", "content": "ok"})]),
            LLMResponse("", [ToolCall("list_files", {})]),
            LLMResponse("", [ToolCall("list_files", {})]),
            LLMResponse("Yeni daldan devam edilip bitirildi.", []),
        ]
    )
    loop = AgentLoop(
        llm,
        reg,
        sess,
        ui,
        hooks=[
            LoopGuardHook(max_repeat=1),
            RecoveryHook(
                reg,
                wm,
                ui,
                policy=Policy(max_replans=2, backoff_base_s=0.0),
                tracer=tracer,
                session=sess,
                branch_on_replan=True,
            ),
            WorkingMemoryHook(wm),
            tracer,
        ],
        ext_manager=mgr,
    )
    res = loop.run(ctx)
    assert res.stopped_by == "done"
    kinds = [n.kind for n in sess.active_path()]
    assert "branch_summary" in kinds
    assert len(sess.nodes) > len(sess.active_path())
    assert '"event": "branch_recovery"' in tracer.path.read_text(encoding="utf-8")
