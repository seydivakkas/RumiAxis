from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.budget_guard import BudgetGuardHook
from rumiaxis.hooks.loop_guard import LoopGuardHook, normalized_call_signature
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.hooks.working_memory import WorkingMemoryHook
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.schema import TaskState


class _SeqLLM:
    def __init__(self, responses: list[LLMResponse], delay_s: float = 0.0) -> None:
        self._responses = list(responses)
        self.delay_s = delay_s
        self.calls = 0

    def chat(self, messages, tools=None) -> LLMResponse:
        self.calls += 1
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        if not self._responses:
            return LLMResponse("son", [], 20, 10, 0.01)
        return self._responses.pop(0)


def test_token_budget_stops_with_honest_handoff_and_telemetry(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "sales.csv").write_text("id,amount\n1,100\n2,200\n", encoding="utf-8")

    state = TaskState(task_id="c14_tok", goal="satışları analiz et")
    wm = WorkingMemory(state)
    wm.set_plan(["sales.csv oku", "özeti yaz"])
    wm.complete(1, "okundu", ok=True)

    ctx = RunContext(run_id="c14_tok", goal=state.goal, workdir=ws)
    reg = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx):
        reg.add(spec)

    tracer = TracerHook(out_dir=tmp_path / "traces", run_id="c14_tok")
    budget = BudgetGuardHook(max_tokens=150, wm=wm, tracer=tracer)
    wm_hook = WorkingMemoryHook(wm)

    llm = _SeqLLM(
        [
            # Adım 1: 80+20 = 100 token (< 150 -> devam)
            LLMResponse("", [ToolCall("read_file", {"path": "sales.csv"})], 80, 20, 0.01),
            # Adım 2: +60+20 = 180 token (>= 150 -> budget_exhausted, sonraki araç çalışmamalı)
            LLMResponse("", [ToolCall("write_file", {"path": "out.txt", "content": "x"})], 60, 20, 0.01),
        ]
    )
    loop = AgentLoop(
        llm=llm,
        registry=reg,
        session=SessionTree(tmp_path / "session.jsonl"),
        ui=HeadlessBridge(),
        hooks=[wm_hook, budget, tracer],
    )
    res = loop.run(ctx, max_steps=10)
    assert res.stopped_by == "budget_exhausted"
    assert not (ws / "out.txt").exists()  # Bütçe dolduğu için yazma çalıştırılmadı
    assert "BÜTÇE DOLDU" in res.final
    assert "art_001" in res.final  # Korunan artifact ID yarım bulgulara eklendi
    assert "sales.csv oku" in res.final

    events = [json.loads(ln) for ln in tracer.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    b_evs = [e for e in events if e.get("event") == "budget.exhausted"]
    assert len(b_evs) == 1
    assert b_evs[0]["limit_type"] == "max_tokens"
    assert b_evs[0]["used_tokens"] == 180


def test_wall_time_budget_trips_cleanly(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    ctx = RunContext(run_id="c14_wall", goal="süre testi", workdir=ws)
    reg = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx):
        reg.add(spec)

    budget = BudgetGuardHook(max_wall_s=0.05)
    llm = _SeqLLM(
        [
            LLMResponse("", [ToolCall("list_files", {})], 10, 5, 0.01),
            LLMResponse("bitiş", [], 10, 5, 0.01),
        ],
        delay_s=0.08,
    )
    loop = AgentLoop(
        llm=llm,
        registry=reg,
        session=SessionTree(tmp_path / "session.jsonl"),
        ui=HeadlessBridge(),
        hooks=[budget],
    )
    res = loop.run(ctx, max_steps=5)
    assert res.stopped_by == "budget_exhausted"
    assert budget.tripped_reason == "max_wall_s"


def test_similar_argument_loop_and_consecutive_error_circuit_breakers(tmp_path: Path):
    # Normalleştirilmiş imza küçük boşluk/./büyük-küçük harf farklarını aynı kabul etmeli
    s1 = normalized_call_signature("read_file", {"path": "a.txt"})
    s2 = normalized_call_signature("read_file", {"path": "./a.txt "})
    s3 = normalized_call_signature("read_file", {"path": "  A.TXT"})
    assert s1 == s2 == s3

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "a.txt").write_text("icerik", encoding="utf-8")

    # 1) Benzer argümanlı tekrar -> önce planning_loop, 2. ihlalde loop_escalated
    ctx = RunContext(run_id="c14_sim", goal="tekrar testi", workdir=ws)
    reg = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx):
        reg.add(spec)
    tracer = TracerHook(out_dir=tmp_path / "traces", run_id="c14_sim")
    guard = LoopGuardHook(max_repeat=2, max_loop_breaks=2, tracer=tracer)

    llm = _SeqLLM(
        [
            LLMResponse("", [ToolCall("read_file", {"path": "a.txt"})], 15, 5, 0.01),
            LLMResponse("", [ToolCall("read_file", {"path": "./a.txt"})], 15, 5, 0.01),
            LLMResponse("", [ToolCall("read_file", {"path": "  a.txt  "})], 15, 5, 0.01),  # 1. strike (planning_loop)
            LLMResponse("", [ToolCall("read_file", {"path": "./A.TXT"})], 15, 5, 0.01),  # 2. strike (loop_escalated!)
            LLMResponse("buraya gelmemeli", [], 15, 5, 0.01),
        ]
    )
    loop = AgentLoop(
        llm=llm,
        registry=reg,
        session=SessionTree(tmp_path / "s_sim.jsonl"),
        ui=HeadlessBridge(),
        hooks=[guard, tracer],
    )
    res = loop.run(ctx, max_steps=10)
    assert res.stopped_by == "loop_escalated"
    assert llm.calls == 4
    assert "DÖNGÜ DEVRE KESİCİ" in res.final

    # 2) Aynı araç üst üste aynı hatada takılırsa (farklı eksik dosyalar bile olsa) devre kesici açılmalı
    ctx2 = RunContext(run_id="c14_err", goal="hata serisi", workdir=ws)
    tracer2 = TracerHook(out_dir=tmp_path / "traces", run_id="c14_err")
    guard2 = LoopGuardHook(max_repeat=5, max_same_error=3, tracer=tracer2)
    llm2 = _SeqLLM(
        [
            LLMResponse("", [ToolCall("read_file", {"path": "yok1.txt"})], 10, 5, 0.01),
            LLMResponse("", [ToolCall("read_file", {"path": "yok2.txt"})], 10, 5, 0.01),
            LLMResponse("", [ToolCall("read_file", {"path": "yok3.txt"})], 10, 5, 0.01),
            LLMResponse("buraya gelmemeli", [], 10, 5, 0.01),
        ]
    )
    loop2 = AgentLoop(
        llm=llm2,
        registry=reg,
        session=SessionTree(tmp_path / "s_err.jsonl"),
        ui=HeadlessBridge(),
        hooks=[guard2, tracer2],
    )
    res2 = loop2.run(ctx2, max_steps=10)
    assert res2.stopped_by == "loop_escalated"
    assert llm2.calls == 3

    events2 = [json.loads(ln) for ln in tracer2.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    cb = [e for e in events2 if e.get("event") == "loop.circuit_break"]
    assert len(cb) == 1
    assert cb[0]["reason"] == "consecutive_same_error"


def test_live_panel_handles_budget_and_loop_circuit_break_without_sticking():
    js_path = Path(__file__).resolve().parents[1] / "src/rumiaxis/web/static/live-run-panel.js"
    node_script = f"""
const assert = require('assert');
const {{ LiveRunPanelStore }} = require({json.dumps(str(js_path))});
const s1 = new LiveRunPanelStore('a');
s1.ingestTelemetry({{ event: 'run.started', run_id: 'a', seq: 1, step: 0, ts: 10 }});
s1.ingestTelemetry({{ event: 'budget.exhausted', run_id: 'a', seq: 2, step: 3, limit_type: 'max_tokens', used_tokens: 32000 }});
assert.strictEqual(s1.running, false);
assert.strictEqual(s1.stoppedBy, 'budget_exhausted');
assert.strictEqual(s1.status, 'bütçe doldu');

const s2 = new LiveRunPanelStore('b');
s2.ingestTelemetry({{ event: 'run.started', run_id: 'b', seq: 1, step: 0, ts: 10 }});
s2.ingestTelemetry({{ event: 'loop.circuit_break', run_id: 'b', seq: 2, step: 4, tool: 'read_file', reason: 'consecutive_same_error' }});
assert.strictEqual(s2.running, false);
assert.strictEqual(s2.stoppedBy, 'loop_escalated');
assert.strictEqual(s2.status, 'döngü kesildi');
console.log('NODE_C14_OK');
"""
    proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True)
    assert "NODE_C14_OK" in proc.stdout
