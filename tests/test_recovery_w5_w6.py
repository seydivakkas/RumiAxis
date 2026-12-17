from pathlib import Path

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall, ToolResult, ToolSpec
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.memory_fts import MemoryExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.auditor import Auditor, AuditorHook
from rumiaxis.hooks.loop_guard import LoopGuardHook
from rumiaxis.hooks.recovery import RecoveryHook
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.hooks.working_memory import WorkingMemoryHook
from rumiaxis.memory.persistent import PersistentMemory
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.recovery.classifier import ErrorType, classify_tool_result
from rumiaxis.recovery.strategies import Action, Policy, decide
from rumiaxis.state.schema import TaskState


class FakeLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    def chat(self, messages, tools=None) -> LLMResponse:
        return self._responses.pop(0)


def test_classify_and_decide_chain():
    assert classify_tool_result(ToolResult(False, error_type="schema_error")) == ErrorType.SCHEMA
    assert (
        classify_tool_result(ToolResult(False, error_type="tool_runtime_error", error="TimeoutError()"))
        == ErrorType.TRANSIENT
    )
    assert (
        classify_tool_result(ToolResult(False, error_type="tool_runtime_error", error="FileNotFoundError"))
        == ErrorType.TOOL_LOGIC
    )
    assert classify_tool_result(ToolResult(False, error_type="planning_loop")) == ErrorType.PLANNING
    assert classify_tool_result(ToolResult(False, error_type="silent_wrong")) == ErrorType.SILENT_WRONG

    p = Policy(max_transient_retries=2, max_replans=1)
    assert decide(ErrorType.TRANSIENT, 0, 0, p) == Action.RETRY_SAME
    assert decide(ErrorType.TRANSIENT, 2, 0, p) == Action.REPLAN
    assert decide(ErrorType.PLANNING, 0, 1, p) == Action.ESCALATE


def test_auditor_parse_and_programmatic_rejection(tmp_path: Path):
    assert Auditor._parse('önce {"pass": false, "reason": "dosya boş"}').passed is False
    assert Auditor._parse("anlamsız").conclusive is False

    state = TaskState(task_id="a1", goal="dosya yaz")
    wm = WorkingMemory(state)
    pm = PersistentMemory(tmp_path / "m.db")
    ctx = RunContext(run_id="a1", goal=state.goal, workdir=tmp_path / "ws")
    reg = ToolRegistry()
    mgr = ExtensionManager(ctx, reg)
    mgr.register(FsCoreExtension())
    mgr.register(MemoryExtension(wm, pm))

    # Programatik doğrulayıcı total.txt dosyasının "42" olmasını bekliyor (yok -> reddetmeli)
    auditor = Auditor(
        llm=FakeLLM([]),
        readonly_registry=reg.subset({"read_file", "list_files"}),
        programmatic={1: lambda: ((ctx.workdir / "total.txt").exists(), "total.txt bulunamadı")},
    )
    tracer = TracerHook(out_dir=tmp_path / "traces", run_id="a1")
    ui = HeadlessBridge()
    llm = FakeLLM(
        [
            LLMResponse("", [ToolCall("set_plan", {"subtasks": ["total.txt yaz"]})]),
            LLMResponse("", [ToolCall("complete_subtask", {"subtask_id": 1, "result": "yazdım"})]),
            LLMResponse("Eksik dosyayı fark ettim, duruyorum.", []),
        ]
    )
    loop = AgentLoop(
        llm,
        reg,
        SessionTree(),
        ui,
        hooks=[
            AuditorHook(auditor, wm, tracer=tracer),
            RecoveryHook(reg, wm, ui, policy=Policy(backoff_base_s=0.0), tracer=tracer),
            WorkingMemoryHook(wm),
            tracer,
        ],
        ext_manager=mgr,
    )
    res = loop.run(ctx)
    assert res.stopped_by == "done"
    # Auditor alt görevi tekrar open durumuna çekmiş olmalı
    assert state.plan[0].status == "open"
    trace_text = tracer.path.read_text(encoding="utf-8")
    assert '"event": "audit"' in trace_text
    assert '"passed": false' in trace_text
    assert '"action": "replan"' in trace_text
    pm.close()


def test_loop_guard_triggers_escalation(tmp_path: Path):
    state = TaskState(task_id="lg1", goal="döngü testi")
    wm = WorkingMemory(state)
    ctx = RunContext(run_id="lg1", goal=state.goal, workdir=tmp_path / "ws")
    reg = ToolRegistry()
    mgr = ExtensionManager(ctx, reg)
    mgr.register(FsCoreExtension())

    # Aynı read_file çağrısı üst üste geliyor -> max_repeat=1 + max_replans=1 sonrası eskalasyon
    llm = FakeLLM(
        [
            LLMResponse("", [ToolCall("list_files", {})]),
            LLMResponse("", [ToolCall("list_files", {})]),
            LLMResponse("", [ToolCall("list_files", {})]),
        ]
    )
    ui = HeadlessBridge()
    loop = AgentLoop(
        llm,
        reg,
        SessionTree(),
        ui,
        hooks=[
            LoopGuardHook(max_repeat=1),
            RecoveryHook(reg, wm, ui, policy=Policy(max_replans=1, backoff_base_s=0.0)),
            WorkingMemoryHook(wm),
        ],
        ext_manager=mgr,
    )
    res = loop.run(ctx)
    assert res.stopped_by == "escalated"


def test_retry_same_succeeds_and_updates_working_memory(tmp_path: Path):
    state = TaskState(task_id="rt1", goal="geçici hata testi")
    wm = WorkingMemory(state)
    ctx = RunContext(run_id="rt1", goal=state.goal, workdir=tmp_path / "ws")
    reg = ToolRegistry()
    calls = {"n": 0}

    def flaky() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("geçici zaman aşımı")
        return "kurtarıldı: 99"

    reg.add(ToolSpec("flaky_tool", "test", {"properties": {}, "required": []}, flaky))
    llm = FakeLLM(
        [
            LLMResponse("", [ToolCall("flaky_tool", {})]),
            LLMResponse("Tamamlandı.", []),
        ]
    )
    ui = HeadlessBridge()
    loop = AgentLoop(
        llm,
        reg,
        SessionTree(),
        ui,
        hooks=[
            RecoveryHook(reg, wm, ui, policy=Policy(backoff_base_s=0.0)),
            WorkingMemoryHook(wm),
        ],
    )
    res = loop.run(ctx)
    assert res.stopped_by == "done"
    assert calls["n"] == 2
    # WorkingMemoryHook kurtarma sonrası başarılı çıktıyı kaydetmiş olmalı
    assert any("kurtarıldı: 99" in r for r in state.recent_results)
