from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from rumiaxis.core.interfaces import LLMResponse, ToolCall
from rumiaxis.frontends.server import create_app


class ScriptedLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    def chat(self, messages, tools=None, role="agent", response_format=None) -> LLMResponse:
        if not self._responses:
            return LLMResponse("Bitti.", [], 50, 10, 0.05, generation_tps=20.0, role=role)
        resp = self._responses.pop(0)
        resp.role = role
        return resp


class FailingLLM:
    def chat(self, messages, tools=None, role="agent", response_format=None) -> LLMResponse:
        raise RuntimeError("Ollama bağlantı hatası")


def _make_config(tmp_path: Path) -> Path:
    cfg_dir = tmp_path / "configs"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "model": {
            "provider": "ollama",
            "name": "qwen3.5:4b",
            "host": "http://127.0.0.1:11434",
            "num_ctx": 8192,
            "temperature": 0.2,
            "timeout": 30,
            "think": False,
        },
        "loop": {"max_steps": 10},
        "storage": {
            "db_path": "results/rumiaxis.db",
            "sessions_dir": "results/sessions",
            "traces_dir": "results/traces",
        },
        "memory": {"keep_last_turns": 4},
        "recovery": {
            "enabled": True,
            "max_repeat": 3,
            "max_transient_retries": 2,
            "max_schema_retries": 1,
            "max_logic_retries": 1,
            "max_replans": 1,
            "backoff_base_s": 0.0,
        },
        "auditor": {
            "enabled": True,
            "max_steps": 2,
            "fail_closed": True,
            "structured_json": True,
            "readonly_tools": ["read_file", "list_files", "calculator"],
        },
        "web": {
            "host": "127.0.0.1",
            "port": 8765,
            "workspace_dir": "workspace",
            "state_dir": "results/web",
            "approval_timeout_s": 5,
            "vram_label": "8 GB VRAM",
            "run_pytest_on_write": False,
            "allow_host_shell": False,
        },
        "mcp_servers": [],
    }
    cfg_path = cfg_dir / "full.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return cfg_path


def test_transient_fault_recovery_sequence_and_seq_match_between_ws_and_jsonl(tmp_path: Path):
    cfg = _make_config(tmp_path)
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "sample.txt").write_text("42", encoding="utf-8")

    llm = ScriptedLLM(
        [
            LLMResponse(
                "",
                [ToolCall("read_file", {"path": "sample.txt"})],
                prompt_tokens=300,
                completion_tokens=15,
                latency_s=0.1,
                eval_duration_ns=500_000_000,
                generation_tps=30.0,
            ),
            LLMResponse(
                "Dosya değeri 42.",
                [],
                prompt_tokens=420,
                completion_tokens=12,
                latency_s=0.08,
                eval_duration_ns=400_000_000,
                generation_tps=30.0,
            ),
        ]
    )
    app = create_app(cfg, llm_factory=lambda _m: llm)
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        sid = client.post("/api/sessions", json={"model": "qwen3.5:4b", "perm": "smart"}).json()["session"]["id"]
        assert client.post(f"/api/sessions/{sid}/fault", json={"profile": "transient"}).status_code == 200

        ws_telemetry: list[dict] = []
        with client.websocket_connect(f"/ws/{sid}") as ws:
            first = ws.receive_json()
            assert first["type"] == "snapshot"

            ws.send_json({"type": "message", "text": "sample.txt dosyasını oku"})
            for _ in range(60):
                msg = ws.receive_json()
                if msg.get("type") == "telemetry":
                    assert msg["session_id"] == sid
                    ws_telemetry.append(msg["data"])
                    if msg["data"].get("event") == "run.completed":
                        break

        # WS sırası: fault.injected -> recovery (retry_same) -> tool.completed (retry=True, ok=True) -> run.completed
        ev_names = [e["event"] for e in ws_telemetry]
        idx_fault = ev_names.index("fault.injected")
        idx_rec = ev_names.index("recovery")
        idx_retry_ok = next(
            i
            for i, e in enumerate(ws_telemetry)
            if e["event"] == "tool.completed" and e.get("retry") is True and e.get("ok") is True
        )
        assert idx_fault < idx_rec < idx_retry_ok
        assert ws_telemetry[idx_rec]["action"] == "retry_same"
        assert ws_telemetry[-1]["event"] == "run.completed"
        assert ws_telemetry[-1]["stopped_by"] == "done"

        # JSONL'de birebir aynı seq değerleri yer almalı
        trace_path = tmp_path / "results" / "traces" / f"trace_{sid}.jsonl"
        jsonl_records = [
            json.loads(line)
            for line in trace_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert [r["seq"] for r in jsonl_records] == [e["seq"] for e in ws_telemetry]
        assert [r["event"] for r in jsonl_records] == ev_names


def test_error_run_does_not_leave_session_running(tmp_path: Path):
    cfg = _make_config(tmp_path)
    app = create_app(cfg, llm_factory=lambda _m: FailingLLM())
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        sid = client.post("/api/sessions", json={"model": "qwen3.5:4b", "perm": "smart"}).json()["session"]["id"]
        client.post(f"/api/sessions/{sid}/messages", json={"text": "hata ver"})
        deadline = time.time() + 5.0
        snap = {}
        while time.time() < deadline:
            snap = client.get(f"/api/sessions/{sid}").json()
            if not snap["session"]["running"] and snap["session"]["status"] == "hata":
                break
            time.sleep(0.05)
        assert snap["session"]["running"] is False
        assert snap["session"]["status"] == "hata"
        run_ends = [e for e in snap["telemetry"] if e.get("event") == "run.completed"]
        assert run_ends and run_ends[-1]["stopped_by"] == "error"


def test_live_run_panel_js_dedupe_reset_totals_and_error_stop():
    panel_js = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "rumiaxis"
        / "web"
        / "static"
        / "live-run-panel.js"
    )
    script = f"""
const assert = require('assert');
const {{ LiveRunPanelStore }} = require({json.dumps(str(panel_js))});

const store = new LiveRunPanelStore('s1');
assert.strictEqual(store.running, false);

// 1. Koşu başlangıcı + 2 LLM çağrısı: tek çağrı giriş tokenı ile toplam token karışmamalı
store.ingestTelemetry({{ event: 'run.started', run_id: 's1', seq: 1, step: 0, ts: 1000.0, max_steps: 10 }}, 's1');
assert.strictEqual(store.running, true);

store.ingestTelemetry({{ event: 'llm.completed', run_id: 's1', seq: 2, step: 1, ts: 1001.0, role: 'agent', latency_ms: 800, prompt_tokens: 1000, completion_tokens: 40, generation_tps: 20.0 }}, 's1');
// Aynı seq iki kez gönderilince tekilleşmeli (tek satır kalmalı)
const dupAccepted = store.ingestTelemetry({{ event: 'llm.completed', run_id: 's1', seq: 2, step: 1, ts: 1001.0, role: 'agent', latency_ms: 800, prompt_tokens: 1000, completion_tokens: 40, generation_tps: 20.0 }}, 's1');
assert.strictEqual(dupAccepted, false);

store.ingestTelemetry({{ event: 'llm.completed', run_id: 's1', seq: 3, step: 2, ts: 1002.0, role: 'auditor', latency_ms: 500, prompt_tokens: 600, completion_tokens: 20, generation_tps: 25.0 }}, 's1');
assert.strictEqual(store.lastCall.prompt_tokens, 600);
assert.strictEqual(store.totals.prompt_tokens, 1600);
assert.strictEqual(store.totals.completion_tokens, 60);
assert.strictEqual(store.totals.agent_calls, 1);
assert.strictEqual(store.totals.auditor_calls, 1);

// 2. node_id tekilleştirme
assert.strictEqual(store.ingestNodeEvent({{ node_id: 'n1', kind: 'tool', ts: 1002.1, meta: {{ tool_name: 'read_file', ok: true, latency_s: 0.024 }} }}, 's1'), true);
assert.strictEqual(store.ingestNodeEvent({{ node_id: 'n1', kind: 'tool', ts: 1002.1, meta: {{ tool_name: 'read_file', ok: true, latency_s: 0.024 }} }}, 's1'), false);

// 3. Hata -> yeniden deneme -> başarılı sırası
store.ingestTelemetry({{ event: 'fault.injected', run_id: 's1', seq: 4, step: 2, ts: 1002.2, tool: 'read_file', kind: 'timeout' }}, 's1');
store.ingestTelemetry({{ event: 'recovery', run_id: 's1', seq: 5, step: 2, ts: 1002.3, tool: 'read_file', error_type: 'transient', action: 'retry_same', attempt: 1, replans: 0 }}, 's1');
store.ingestTelemetry({{ event: 'tool.completed', run_id: 's1', seq: 6, step: 2, ts: 1002.4, tool: 'read_file', ok: true, latency_ms: 24, retry: true }}, 's1');
assert.strictEqual(store.recoveryChains.length, 1);
assert.deepStrictEqual(store.recoveryChains[0].stages, ['Geçici hata', 'yeniden deneme', 'başarılı']);

// 4. Farklı oturumdan (eski soket) geç gelen mesaj reddedilmeli
const staleAccepted = store.ingestTelemetry({{ event: 'llm.completed', run_id: 's_old', seq: 99, step: 9, ts: 1003.0, role: 'agent', latency_ms: 100, prompt_tokens: 999, completion_tokens: 10, generation_tps: 10.0 }}, 's_old');
assert.strictEqual(staleAccepted, false);

// 5. Hata durumunda çalışıyor takılı kalmamalı
store.ingestTelemetry({{ event: 'run.completed', run_id: 's1', seq: 7, step: 2, ts: 1003.5, stopped_by: 'error', wall_ms: 3500 }}, 's1');
assert.strictEqual(store.running, false);
assert.strictEqual(store.status, 'hata');

// 6. Oturum değişiminde reset(sessionId) tüm listeyi ve sayaçları temizlemeli
store.reset('s2');
assert.strictEqual(store.sessionId, 's2');
assert.strictEqual(store.items.length, 0);
assert.strictEqual(store.totals.prompt_tokens, 0);
assert.strictEqual(store.recoveryChains.length, 0);
assert.strictEqual(store.running, false);
console.log('LIVE_PANEL_JS_OK');
"""
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"node test failed:\n{proc.stdout}\n{proc.stderr}"
    assert "LIVE_PANEL_JS_OK" in proc.stdout
