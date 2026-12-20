from __future__ import annotations

import threading
import time
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.replay import replay_run
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.frontends.server import create_app
from rumiaxis.hooks.checkpoint import CheckpointHook
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.hooks.working_memory import WorkingMemoryHook
from rumiaxis.memory.artifacts import ArtifactStore
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.checkpoint import CheckpointStore
from rumiaxis.state.schema import TaskState


class _PausingSeqLLM:
    def __init__(
        self,
        responses: list[LLMResponse],
        pause_event: threading.Event | None = None,
        pause_after_call: int | None = None,
    ) -> None:
        self._responses = list(responses)
        self.pause_event = pause_event
        self.pause_after_call = pause_after_call
        self.calls = 0

    def chat(self, messages, tools=None) -> LLMResponse:
        self.calls += 1
        resp = self._responses.pop(0) if self._responses else LLMResponse("tamam", [], 10, 5, 0.01)
        if self.pause_event is not None and self.pause_after_call == self.calls:
            self.pause_event.set()
        return resp


def test_checkpoint_pause_and_resume_preserves_artifacts_plan_and_step(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    csv_body = "id,item,price\n1,elma,10\n2,armut,25\n3,kiraz,40\n"
    (ws / "items.csv").write_text(csv_body, encoding="utf-8")

    db_path = tmp_path / "ckpt.db"
    sess_path = tmp_path / "session.jsonl"
    art_dir = tmp_path / "artifacts"
    traces_dir = tmp_path / "traces"

    # --- 1. Koşu: 1. adımda items.csv okunur, ardından pause_event tetiklenir ---
    pause_ev = threading.Event()
    state1 = TaskState(task_id="c13_run", goal="kiraz fiyatını bul")
    wm1 = WorkingMemory(state1, artifacts=ArtifactStore(persist_dir=art_dir))
    wm1.set_plan(["items.csv oku", "kiraz fiyatını raporla"])
    store1 = CheckpointStore(db_path)
    tree1 = SessionTree(sess_path)
    tracer1 = TracerHook(out_dir=traces_dir, run_id="c13_run")

    ctx1 = RunContext(run_id="c13_run", goal=state1.goal, workdir=ws)
    reg1 = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx1):
        reg1.add(spec)

    llm1 = _PausingSeqLLM(
        [
            LLMResponse("", [ToolCall("read_file", {"path": "items.csv"})], 40, 10, 0.01),
            LLMResponse("buraya gelmeden duraklamalı", [], 20, 5, 0.01),
        ],
        pause_event=pause_ev,
        pause_after_call=1,
    )
    loop1 = AgentLoop(
        llm=llm1,
        registry=reg1,
        session=tree1,
        ui=HeadlessBridge(),
        hooks=[
            WorkingMemoryHook(wm1),
            CheckpointHook(store1, state1, tree1, pause_event=pause_ev, tracer=tracer1),
            tracer1,
        ],
    )
    res1 = loop1.run(ctx1, max_steps=10)
    store1.close()

    assert res1.stopped_by == "paused"
    assert res1.steps == 1
    assert llm1.calls == 1

    # --- 2. Yeniden başlatma / Resume: sıfırdan değil 1. adımdan devam etmeli ---
    store2 = CheckpointStore(db_path)
    loaded_state = store2.load_latest("c13_run")
    assert loaded_state is not None
    assert loaded_state.status == "paused"
    assert loaded_state.step == 1
    assert "art_001" in loaded_state.artifacts
    assert len(loaded_state.tool_history) == 1
    assert loaded_state.tool_history[0]["tool"] == "read_file"

    # ArtifactStore diskten tam CSV içeriğini geri yüklemeli
    reloaded_artifacts = ArtifactStore(persist_dir=art_dir)
    art = reloaded_artifacts.get("art_001")
    assert art is not None
    assert "3,kiraz,40" in art.content

    wm2 = WorkingMemory(loaded_state, artifacts=reloaded_artifacts)
    tree2 = SessionTree(sess_path)
    if loaded_state.head_node_id:
        tree2.head_id = loaded_state.head_node_id
    tracer2 = TracerHook(out_dir=traces_dir, run_id="c13_run")
    tracer2.log("run.resumed", step=loaded_state.step, from_step=loaded_state.step)

    ctx2 = RunContext(
        run_id="c13_run",
        goal=loaded_state.goal,
        workdir=ws,
        step=loaded_state.step,
        prompt_tokens=loaded_state.prompt_tokens,
        completion_tokens=loaded_state.completion_tokens,
    )
    reg2 = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx2):
        reg2.add(spec)

    llm2 = _PausingSeqLLM(
        [
            # Doğrudan diskten geri yüklenen art_001 artifact'ini sorgula
            LLMResponse("", [ToolCall("search_in_file", {"path": "art_001", "query": "kiraz"})], 35, 10, 0.01),
            LLMResponse("Kiraz fiyatı 40.", [], 40, 12, 0.01),
        ]
    )
    loop2 = AgentLoop(
        llm=llm2,
        registry=reg2,
        session=tree2,
        ui=HeadlessBridge(),
        hooks=[
            WorkingMemoryHook(wm2),
            CheckpointHook(store2, loaded_state, tree2, tracer=tracer2),
            tracer2,
        ],
    )
    res2 = loop2.run(ctx2, max_steps=5)
    store2.close()

    assert res2.stopped_by == "done"
    assert res2.steps == 3  # Adım 1'den devam edip 2 ve 3'ü çalıştırdı
    assert "40" in res2.final

    # --- 3. Deterministik Trace Replay (0 LLM, 0 araç çağrısı!) ---
    rep_a = replay_run(tracer2.path, session_path=sess_path)
    rep_b = replay_run(tracer2.path, session_path=sess_path)
    assert rep_a["mode"] == "deterministic_replay"
    assert rep_a["live_calls_made"] == 0
    assert rep_a["deterministic_digest"] == rep_b["deterministic_digest"]
    assert rep_a["stopped_by"] == "done"
    assert rep_a["resumed_count"] == 1
    assert rep_a["totals"]["tool_calls"] == 2
    assert rep_a["totals"]["agent_calls"] == 3
    assert rep_a["session_tree"]["node_count"] >= 4

    # up_to_step=1 zaman yolculuğu dilimi
    rep_step1 = replay_run(tracer2.path, session_path=sess_path, up_to_step=1)
    assert rep_step1["max_step"] <= 1
    assert rep_step1["event_count"] < rep_a["event_count"]


def test_web_pause_resume_checkpoints_and_replay_endpoints(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "note.txt").write_text("gizli değil normal not", encoding="utf-8")

    cfg = {
        "model": {"name": "mock", "host": "http://localhost:11434", "num_ctx": 8192},
        "loop": {"max_steps": 10},
        "web": {
            "workspace_dir": str(ws),
            "state_dir": str(tmp_path / "state"),
            "approval_timeout_s": 5,
            "allow_host_shell": False,
        },
        "auditor": {"enabled": False},
        "mcp_servers": [],
    }
    (tmp_path / "configs").mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "configs" / "full.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    call_idx = {"n": 0}

    class _TwoRunLLM:
        def chat(self, messages, tools=None) -> LLMResponse:
            call_idx["n"] += 1
            if call_idx["n"] == 1:
                return LLMResponse("", [ToolCall("read_file", {"path": "note.txt"})], 25, 10, 0.01)
            return LLMResponse("Tamamlandı.", [], 30, 8, 0.01)

    app = create_app(config_path=cfg_path, llm_factory=lambda _m: _TwoRunLLM())
    client = TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token})

    sess = client.post("/api/sessions", json={"perm": "smart"}).json()
    sid = sess["session"]["id"]

    # İlk görev çalıştır -> checkpoint ve trace oluşur
    client.post(f"/api/sessions/{sid}/messages", json={"text": "note.txt oku"})
    deadline = time.time() + 5.0
    while time.time() < deadline:
        snap = client.get(f"/api/sessions/{sid}").json()
        if not snap["session"]["running"]:
            break
        time.sleep(0.05)

    # Checkpoints ucu kaydedilmiş adımları döndürmeli
    ckpts = client.get(f"/api/sessions/{sid}/checkpoints").json()
    assert len(ckpts["steps"]) >= 1
    assert ckpts["latest"] is not None

    # Pause -> Resume akışı çalışmalı
    p_res = client.post(f"/api/sessions/{sid}/pause").json()
    assert p_res["ok"] is True

    r_res = client.post(
        f"/api/sessions/{sid}/resume",
        json={"guidance": "Kaldığın yerden kısa özetle kapat"},
    )
    assert r_res.status_code == 200
    deadline = time.time() + 5.0
    while time.time() < deadline:
        snap = client.get(f"/api/sessions/{sid}").json()
        if not snap["session"]["running"]:
            break
        time.sleep(0.05)

    # Replay ucu canlı LLM çağırmadan deterministik özet döndürmeli
    calls_before_replay = call_idx["n"]
    rep = client.get(f"/api/sessions/{sid}/replay").json()
    assert call_idx["n"] == calls_before_replay
    assert rep["mode"] == "deterministic_replay"
    assert rep["live_calls_made"] == 0
    assert rep["resumed_count"] >= 1
    assert rep["event_count"] >= 4
