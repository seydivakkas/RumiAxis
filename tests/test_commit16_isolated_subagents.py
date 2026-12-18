from __future__ import annotations

import json
from pathlib import Path

from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.shell_sandbox import ShellSandboxExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.memory.htn import HTNPlanner
from rumiaxis.orchestrator.manager_executor import (
    ManagerExecutorOrchestrator,
    infer_step_profile,
)
from rumiaxis.state.schema import TaskState


class _CapturingSeqLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.seen_messages: list[list[dict]] = []
        self.seen_tool_names: list[set[str]] = []

    def chat(self, messages, tools=None) -> LLMResponse:
        self.seen_messages.append(list(messages))
        t_names = {
            t["function"]["name"]
            for t in (tools or [])
            if isinstance(t, dict) and "function" in t
        }
        self.seen_tool_names.append(t_names)
        return self._responses.pop(0)


def test_infer_step_profile_rules():
    assert infer_step_profile("sales.csv dosyasını incele ve özetle") == "research-readonly"
    assert infer_step_profile("raporu summary.txt dosyasına yaz") == "file-organizer"
    assert infer_step_profile("app.py üzerinde apply_patch ile düzeltme yap") == "file-organizer"
    assert infer_step_profile("pytest ile testleri çalıştır ve doğrula") == "sandbox-coder"
    assert infer_step_profile("herhangi bir şey", explicit_profile="research-readonly") == "research-readonly"


def test_isolated_htn_subagents_enforce_narrow_profiles_clean_context_and_artifact_handoff(
    tmp_path: Path,
):
    ws = tmp_path / "workspace"
    ws.mkdir()
    secret_tail = "TAIL_ROW_NEVER_LEAKED_TO_TRACE"
    (ws / "sales.csv").write_text(
        f"id,amount,note\n1,100,ok\n2,250,{secret_tail}\n", encoding="utf-8"
    )

    state = TaskState(task_id="c16_iso", goal="Satış verisini incele, rapor yaz ve doğrula")
    planner = HTNPlanner(state)
    s1 = planner.add_task("sales.csv dosyasını oku ve analiz et")  # -> research-readonly
    s2 = planner.add_task("özeti report.txt dosyasına yaz", depends_on=[s1.id])  # -> file-organizer
    s3 = planner.add_task("pytest testlerini doğrula", depends_on=[s2.id])  # -> sandbox-coder

    ctx = RunContext(run_id="c16_iso", goal=state.goal, workdir=ws)
    reg = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx):
        reg.add(spec)
    for spec in ShellSandboxExtension(docker_image="alpine:3.20").tools(ctx):
        reg.add(spec)

    tracer = TracerHook(out_dir=tmp_path / "traces", run_id="c16_iso")
    llm = _CapturingSeqLLM(
        [
            # Alt ajan 1 (research-readonly): sales.csv oku -> art_001 oluşur
            LLMResponse("", [ToolCall("read_file", {"path": "sales.csv"})], 30, 10, 0.01),
            LLMResponse("Toplam satış 350 olarak analiz edildi.", [], 35, 12, 0.01),
            # Alt ajan 2 (file-organizer): temiz bağlamla report.txt yaz
            LLMResponse("", [ToolCall("write_file", {"path": "report.txt", "content": "Toplam: 350"})], 30, 10, 0.01),
            LLMResponse("report.txt oluşturuldu.", [], 30, 10, 0.01),
            # Alt ajan 3 (sandbox-coder): özet doğrulama
            LLMResponse("Test adımı doğrulandı.", [], 25, 10, 0.01),
        ]
    )

    orch = ManagerExecutorOrchestrator(
        llm=llm,
        registry=reg,
        ui=HeadlessBridge(),
        tracer=tracer,
        isolate_profiles=True,
    )
    res = orch.run(state, workdir=ws)

    assert res.status == "done"
    assert res.completed_subtasks == 3
    assert len(res.subagent_outcomes) == 3

    # 1) Alt ajan 1 (research-readonly): yazma, silme ve kabuk araçları tamamen kapalı
    o1 = res.subagent_outcomes[0]
    assert o1.profile == "research-readonly"
    assert "read_file" in llm.seen_tool_names[0]
    assert "write_file" not in llm.seen_tool_names[0]
    assert "apply_patch" not in llm.seen_tool_names[0]
    assert "delete_file" not in llm.seen_tool_names[0]
    assert "run_shell" not in llm.seen_tool_names[0]
    assert "art_001" in o1.artifact_ids

    # 2) Alt ajan 2 (file-organizer): temiz bağlam (önceki ham tool mesajı yok), art_001 referansı var, run_shell kapalı
    o2 = res.subagent_outcomes[1]
    assert o2.profile == "file-organizer"
    assert "write_file" in llm.seen_tool_names[2]
    assert "apply_patch" in llm.seen_tool_names[2]
    assert "run_shell" not in llm.seen_tool_names[2]
    sub2_first_msgs = llm.seen_messages[2]
    assert not any(m.get("role") == "tool" for m in sub2_first_msgs)
    assert "art_001" in sub2_first_msgs[1]["content"]
    assert secret_tail not in sub2_first_msgs[1]["content"]  # Ham CSV içeriği ana bağlama sızmadı!

    # 3) Alt ajan 3 (sandbox-coder): run_shell açık, delete_file kapalı
    o3 = res.subagent_outcomes[2]
    assert o3.profile == "sandbox-coder"
    assert "run_shell" in llm.seen_tool_names[4]
    assert "delete_file" not in llm.seen_tool_names[4]

    # 4) Telemetride 3 subagent.completed kaydı olmalı ve ham içerik sızmamalı
    raw_trace = tracer.path.read_text(encoding="utf-8")
    assert secret_tail not in raw_trace
    sub_evs = [
        json.loads(ln)
        for ln in raw_trace.splitlines()
        if ln.strip() and json.loads(ln).get("event") == "subagent.completed"
    ]
    assert [e["profile"] for e in sub_evs] == [
        "research-readonly",
        "file-organizer",
        "sandbox-coder",
    ]
