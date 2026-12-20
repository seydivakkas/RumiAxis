from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from rumiaxis.core.fs_policy import FilesystemPolicy
from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.core.trash import TRASH_DIR_NAME, TrashManager
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.frontends.server import create_app
from rumiaxis.frontends.web_bridge import WebSocketBridge
from rumiaxis.hooks.tracer import TracerHook


class _SeqLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    def chat(self, messages, tools=None) -> LLMResponse:
        if not self._responses:
            return LLMResponse("tamam", [], 10, 5, 0.01)
        return self._responses.pop(0)


def test_edit_backup_soft_delete_and_undo_last_run(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "notes.txt").write_text("eski içerik", encoding="utf-8")
    (ws / "report.txt").write_text("önemli rapor", encoding="utf-8")

    ctx = RunContext(run_id="run_c7_1", goal="düzenle ve sil", workdir=ws)
    reg = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx):
        reg.add(spec)

    # Risk sınıfları 3 katmana ayrılmış olmalı
    assert reg.get("read_file").risk == "read_only"
    assert reg.get("write_file").risk == "workspace_write"
    assert reg.get("delete_file").risk == "destructive"

    # 1) Düzenleme: yazmadan önce yedek almalı
    w_res = reg.call("write_file", {"path": "notes.txt", "content": "yeni içerik"})
    assert w_res.ok
    assert (ws / "notes.txt").read_text(encoding="utf-8") == "yeni içerik"

    # 2) Yeni dosya oluşturma
    c_res = reg.call("write_file", {"path": "temp_created.txt", "content": "geçici"})
    assert c_res.ok
    assert (ws / "temp_created.txt").exists()

    # 3) Soft-delete: kalıcı silmek yerine .agent_trash/ içine taşımalı
    d_res = reg.call("delete_file", {"path": "report.txt"})
    assert d_res.ok
    assert not (ws / "report.txt").exists()
    assert (ws / TRASH_DIR_NAME / "manifest.jsonl").exists()

    # .agent_trash hem list_files'tan gizli hem doğrudan erişime kapalı olmalı
    listed = reg.call("list_files", {})
    assert listed.ok
    assert TRASH_DIR_NAME not in listed.output
    tamper = reg.call("read_file", {"path": f"{TRASH_DIR_NAME}/manifest.jsonl"})
    assert not tamper.ok
    assert "hassas" in tamper.error.lower()

    # 4) undo_last_run tüm değişiklikleri (silinen + üzerine yazılan + yeni oluşturulan) geri almalı
    u_res = reg.call("undo_last_run", {})
    assert u_res.ok
    assert (ws / "report.txt").read_text(encoding="utf-8") == "önemli rapor"
    assert (ws / "notes.txt").read_text(encoding="utf-8") == "eski içerik"
    assert not (ws / "temp_created.txt").exists()


def test_destructive_delete_requires_human_approval_even_in_auto_mode_and_emits_diff(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "invoice.txt").write_text("fatura satırı 1\nfatura satırı 2\n", encoding="utf-8")
    (ws / "big.txt").write_text(
        "\n".join(f"satır {i}" for i in range(1, 11)) + "\n", encoding="utf-8"
    )

    class _FakeSession:
        id = "sess_c7"
        perm = "auto"  # Otonom modda bile yıkıcı silme insan onayı beklemeli
        always_allowed: set[str] = set()
        status = "çalışıyor"
        pending_approval = None
        approval_event = None
        approval_decision = None
        lock = threading.RLock()

        class _State:
            step = 2

        state = _State()

    events: list[dict] = []
    tracer = TracerHook(out_dir=tmp_path / "traces", run_id="sess_c7")
    policy = FilesystemPolicy.for_workspace(ws)
    sess = _FakeSession()
    bridge = WebSocketBridge(
        publish_fn=events.append,
        approval_timeout_s=5.0,
        session=sess,
        workdir=ws,
        policy=policy,
        tracer=tracer,
    )

    # 1) Yıkıcı silme (auto modda bile duraklayıp awaiting_approval olmalı)
    result_holder: list[bool] = []
    observed_status: list[str] = []

    def _worker_del():
        result_holder.append(
            bridge.confirm_action(ToolCall("delete_file", {"path": "invoice.txt"}), "destructive")
        )

    t = threading.Thread(target=_worker_del)
    t.start()
    deadline = time.time() + 2.0
    while bridge.pending_approval is None and time.time() < deadline:
        time.sleep(0.01)

    req = bridge.pending_approval
    assert req is not None
    observed_status.append(sess.status)
    assert sess.status == "awaiting_approval"
    assert req["state"] == "awaiting_approval"
    assert req["risk"] == "destructive"
    assert req["affected_files"] == ["invoice.txt"]
    assert req["soft_delete"] is True
    assert req["allow_session_bypass"] is False
    assert "soft-delete" in req["diff"]

    assert bridge.resolve_approval(req["request_id"], "deny") is True
    t.join(timeout=2.0)
    assert result_holder == [False]
    assert (ws / "invoice.txt").exists()  # Reddedildiği için silinmedi

    # Telemetride ham dosya içeriği sızmadan approval.requested & approval.resolved olmalı
    raw_trace = tracer.path.read_text(encoding="utf-8")
    assert "approval.requested" in raw_trace
    assert "approval.resolved" in raw_trace
    assert "fatura satırı 1" not in raw_trace

    # 2) Kritik düzenleme (smart modda >%50 satır silen write_file diff önizlemesi göstermeli)
    sess.perm = "smart"
    write_holder: list[bool] = []

    def _worker_write():
        write_holder.append(
            bridge.confirm_action(
                ToolCall("write_file", {"path": "big.txt", "content": "tek satır\n"}),
                "workspace_write",
            )
        )

    t2 = threading.Thread(target=_worker_write)
    t2.start()
    deadline = time.time() + 2.0
    while bridge.pending_approval is None and time.time() < deadline:
        time.sleep(0.01)

    req2 = bridge.pending_approval
    assert req2 is not None
    assert req2["critical_write"] is True
    assert "--- a/big.txt" in req2["diff"]
    assert "+++ b/big.txt" in req2["diff"]
    assert bridge.resolve_approval(req2["request_id"], "approve_once") is True
    t2.join(timeout=2.0)
    assert write_holder == [True]


def test_headless_denies_destructive_delete_by_default(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "keep.txt").write_text("sakla", encoding="utf-8")

    ctx = RunContext(run_id="c7_headless", goal="silme denemesi", workdir=ws)
    reg = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx):
        reg.add(spec)

    llm = _SeqLLM(
        [
            LLMResponse("", [ToolCall("delete_file", {"path": "keep.txt"})], 20, 10, 0.01),
            LLMResponse("Silme reddedildi.", [], 20, 8, 0.01),
        ]
    )
    loop = AgentLoop(
        llm=llm,
        registry=reg,
        session=SessionTree(tmp_path / "session.jsonl"),
        ui=HeadlessBridge(),
    )
    res = loop.run(ctx, max_steps=4)
    assert res.stopped_by == "done"
    assert (ws / "keep.txt").exists()


def test_web_api_undo_endpoint_and_live_panel_approval_card(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "doc.txt").write_text("orijinal", encoding="utf-8")

    # TrashManager ile bir soft-delete oluştur, sonra REST /undo ile tek tıkla geri al
    tm = TrashManager(ws)
    tm.soft_delete(ws / "doc.txt", run_id="run_web_undo")
    assert not (ws / "doc.txt").exists()

    import yaml

    cfg = {
        "model": {"name": "mock", "host": "http://localhost:11434", "num_ctx": 8192},
        "loop": {"max_steps": 5},
        "web": {
            "workspace_dir": str(ws),
            "state_dir": str(tmp_path / "state"),
            "approval_timeout_s": 5,
            "allow_host_shell": False,
        },
        "auditor": {"enabled": False},
        "mcp_servers": [],
    }
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    app = create_app(config_path=cfg_path, llm_factory=lambda _m: _SeqLLM([]))
    client = TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token})

    sess = client.post("/api/sessions", json={"title": "Undo testi"}).json()
    sid = sess["session"]["id"]
    assert sess["trash"]["count"] == 1

    undo_resp = client.post(f"/api/sessions/{sid}/undo").json()
    assert undo_resp["ok"] is True
    assert "doc.txt" in undo_resp["restored_files"]
    assert (ws / "doc.txt").read_text(encoding="utf-8") == "orijinal"

    # Node.js ile LiveRunPanelStore awaiting_approval + approval olaylarını doğrula
    js_path = Path(__file__).resolve().parents[1] / "src/rumiaxis/web/static/live-run-panel.js"
    node_script = f"""
const assert = require('assert');
const {{ LiveRunPanelStore }} = require({json.dumps(str(js_path))});
const store = new LiveRunPanelStore('s1');
store.ingestTelemetry({{ event: 'run.started', run_id: 's1', seq: 1, step: 0, ts: 100 }});
store.setPendingApproval({{
  request_id: 'r1', tool: 'delete_file', risk: 'destructive',
  state: 'awaiting_approval', affected_files: ['doc.txt'], diff: '--- a/doc.txt'
}});
assert.strictEqual(store.status, 'awaiting_approval');
assert.strictEqual(store.pendingApproval.request_id, 'r1');
store.ingestTelemetry({{ event: 'approval.resolved', run_id: 's1', seq: 2, step: 1, tool: 'delete_file', allowed: false }});
store.setPendingApproval(null);
assert.strictEqual(store.status, 'çalışıyor');
console.log('NODE_C7_OK');
"""
    proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True)
    assert "NODE_C7_OK" in proc.stdout
