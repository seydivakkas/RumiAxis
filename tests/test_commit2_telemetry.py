from __future__ import annotations

import json
from pathlib import Path

import httpx

from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.memory_fts import MemoryExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.auditor import Auditor, AuditorHook
from rumiaxis.hooks.fault_injector import FaultInjectorHook
from rumiaxis.hooks.recovery import RecoveryHook
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.llm.ollama_client import OllamaClient, compute_generation_tps
from rumiaxis.memory.persistent import PersistentMemory
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.recovery.strategies import Policy
from rumiaxis.state.schema import TaskState


def test_ollama_client_extracts_timing_metrics_and_generation_tps():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "message": {"content": "Tamam.", "tool_calls": []},
                "prompt_eval_count": 1380,
                "eval_count": 48,
                "load_duration": 150_000_000,
                "prompt_eval_duration": 350_000_000,
                "eval_duration": 2_000_000_000,
            },
        )

    client = OllamaClient(http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    resp = client.chat([{"role": "user", "content": "gizli prompt"}], role="agent")
    assert resp.prompt_tokens == 1380
    assert resp.completion_tokens == 48
    assert resp.load_duration_ns == 150_000_000
    assert resp.prompt_eval_duration_ns == 350_000_000
    assert resp.eval_duration_ns == 2_000_000_000
    assert resp.generation_tps == 24.0
    assert resp.role == "agent"
    assert resp.latency_s >= 0.0

    resp_aud = client.chat([{"role": "user", "content": "denetle"}], role="auditor")
    assert resp_aud.role == "auditor"


def test_ollama_client_handles_zero_and_missing_durations():
    assert compute_generation_tps(48, 0) == 0.0
    assert compute_generation_tps(48, None) == 0.0
    assert compute_generation_tps(0, 1_000_000_000) == 0.0

    # eval_duration = 0
    c_zero = OllamaClient(
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    json={
                        "message": {"content": "ok"},
                        "prompt_eval_count": 100,
                        "eval_count": 20,
                        "eval_duration": 0,
                    },
                )
            )
        )
    )
    r_zero = c_zero.chat([{"role": "user", "content": "test"}])
    assert r_zero.generation_tps == 0.0
    assert r_zero.load_duration_ns == 0

    # Tüm timing alanları eksik
    c_missing = OllamaClient(
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, json={"message": {"content": "ok"}})
            )
        )
    )
    r_missing = c_missing.chat([{"role": "user", "content": "test"}])
    assert r_missing.prompt_tokens == 0
    assert r_missing.completion_tokens == 0
    assert r_missing.eval_duration_ns == 0
    assert r_missing.generation_tps == 0.0


class TelemetryFakeLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    def chat(self, messages, tools=None, role="agent", response_format=None) -> LLMResponse:
        resp = self._responses.pop(0)
        resp.role = role
        return resp


def test_structured_telemetry_schema_seq_ws_emit_and_no_secret_leakage(tmp_path: Path):
    secret_prompt = "COK_GIZLI_PROMPT_METNI_998877"
    secret_file_content = "COK_GIZLI_DOSYA_ICERIGI_554433"
    secret_arg_value = "gizli_dosya_adi_112233.txt"

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / secret_arg_value).write_text(secret_file_content, encoding="utf-8")

    ctx = RunContext(run_id="run_42", goal=secret_prompt, workdir=ws)
    reg = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx):
        reg.add(spec)

    state = TaskState(task_id="run_42", goal=secret_prompt)
    wm = WorkingMemory(state)
    pm = PersistentMemory(tmp_path / "m.db")
    for spec in MemoryExtension(wm, pm).tools(ctx):
        reg.add(spec)

    emitted: list[dict] = []
    tracer = TracerHook(out_dir=tmp_path / "traces", run_id="run_42", on_emit=emitted.append)
    injector = FaultInjectorHook({"read_file": {"kind": "timeout", "first_n": 1}}, seed=0, tracer=tracer)
    auditor_llm = TelemetryFakeLLM(
        [
            LLMResponse(
                '{"pass": true, "reason": "ok"}',
                [],
                prompt_tokens=200,
                completion_tokens=12,
                latency_s=0.5,
                eval_duration_ns=500_000_000,
                generation_tps=24.0,
            )
        ]
    )
    auditor = Auditor(auditor_llm, reg.subset({"read_file", "list_files"}), tracer=tracer)
    ui = HeadlessBridge()
    session = SessionTree()

    agent_llm = TelemetryFakeLLM(
        [
            LLMResponse(
                "",
                [ToolCall("set_plan", {"subtasks": ["dosyayı oku"]})],
                prompt_tokens=300,
                completion_tokens=20,
                latency_s=0.4,
                eval_duration_ns=1_000_000_000,
                generation_tps=20.0,
            ),
            LLMResponse(
                "",
                [ToolCall("read_file", {"path": secret_arg_value})],
                prompt_tokens=400,
                completion_tokens=15,
                latency_s=0.3,
                eval_duration_ns=500_000_000,
                generation_tps=30.0,
            ),
            LLMResponse(
                "",
                [ToolCall("complete_subtask", {"subtask_id": 1, "result": secret_file_content, "ok": True})],
                prompt_tokens=450,
                completion_tokens=25,
                latency_s=0.5,
                eval_duration_ns=1_000_000_000,
                generation_tps=25.0,
            ),
            LLMResponse(
                f"Sonuç: {secret_file_content}",
                [],
                prompt_tokens=500,
                completion_tokens=10,
                latency_s=0.2,
                eval_duration_ns=500_000_000,
                generation_tps=20.0,
            ),
        ]
    )

    hooks = [
        injector,
        AuditorHook(auditor, wm, tracer=tracer),
        RecoveryHook(reg, wm, ui, policy=Policy(backoff_base_s=0.0), tracer=tracer),
        tracer,
    ]
    res = AgentLoop(agent_llm, reg, session, ui, hooks=hooks).run(ctx, max_steps=10)
    pm.close()
    assert res.stopped_by == "done"

    raw_jsonl = tracer.path.read_text(encoding="utf-8")
    records = [json.loads(line) for line in raw_jsonl.splitlines() if line.strip()]

    # JSONL ve WebSocket/on_emit birebir aynı olayları almış olmalı
    assert records == emitted

    # Ortak şema ve artan seq kontrolü
    seqs = [r["seq"] for r in records]
    assert seqs == list(range(1, len(records) + 1))
    for r in records:
        assert r["run_id"] == "run_42"
        assert "step" in r and "event" in r and "ts" in r

    event_names = [r["event"] for r in records]
    assert event_names[0] == "run.started"
    assert event_names[-1] == "run.completed"
    assert "llm.completed" in event_names
    assert "tool.started" in event_names
    assert "tool.completed" in event_names
    assert "fault.injected" in event_names
    assert "recovery" in event_names
    assert "audit" in event_names

    # Ajan ve auditor rolleri ayrılmış olmalı
    llm_roles = {r["role"] for r in records if r["event"] == "llm.completed"}
    assert llm_roles == {"agent", "auditor"}

    # Gizlilik / sızıntı kontrolü: ham prompt, dosya içeriği ve araç argümanları JSONL'ye sızmamalı
    assert secret_prompt not in raw_jsonl
    assert secret_file_content not in raw_jsonl
    assert secret_arg_value not in raw_jsonl
    for r in records:
        assert "arguments" not in r
        assert "output" not in r
        assert "content" not in r
