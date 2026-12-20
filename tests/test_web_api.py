from __future__ import annotations

import time
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from rumiaxis.core.interfaces import LLMResponse, ToolCall
from rumiaxis.web.server import create_app


class FakeLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    def chat(self, messages, tools=None) -> LLMResponse:
        if not self._responses:
            return LLMResponse("Tamam.", [], 10, 5, 0.01)
        return self._responses.pop(0)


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
            "max_transient_retries": 1,
            "max_schema_retries": 1,
            "max_logic_retries": 1,
            "max_replans": 1,
            "backoff_base_s": 0.0,
        },
        "auditor": {
            "enabled": True,
            "max_steps": 2,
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
        },
        "mcp_servers": [],
    }
    cfg_path = cfg_dir / "full.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return cfg_path


def _poll_until(client: TestClient, session_id: str, predicate, timeout_s: float = 10.0) -> dict:
    deadline = time.time() + timeout_s
    last = {}
    while time.time() < deadline:
        r = client.get(f"/api/sessions/{session_id}")
        assert r.status_code == 200
        last = r.json()
        if predicate(last):
            return last
        time.sleep(0.05)
    raise AssertionError(f"Beklenen durum zaman aşımına uğradı; son snapshot: {last.get('session')}")


def test_web_message_write_file_flow(tmp_path: Path):
    cfg = _make_config(tmp_path)
    fake = FakeLLM(
        [
            LLMResponse("", [ToolCall("write_file", {"path": "notes.txt", "content": "120"})], 50, 12, 0.05),
            LLMResponse("Tamam", [], 60, 8, 0.03),
        ]
    )
    app = create_app(cfg, llm_factory=lambda _m: fake)
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        sess = client.post("/api/sessions", json={"model": "qwen3.5:4b", "perm": "smart"}).json()
        sid = sess["session"]["id"]

        r = client.post(
            f"/api/sessions/{sid}/messages",
            json={"text": "notes.txt dosyasına 120 yaz", "attachments": [], "model": "qwen3.5:4b", "perm": "smart"},
        )
        assert r.status_code == 200

        snap = _poll_until(client, sid, lambda s: s["session"]["status"] == "tamam" and not s["session"]["running"])
        types = [item["type"] for item in snap["feed"]]
        assert "user" in types
        assert "assistant" in types
        tool_cards = [item for item in snap["feed"] if item["type"] == "tool" and item["name"] == "write_file"]
        assert tool_cards and tool_cards[0]["status"] == "ok"
        assert (tmp_path / "workspace" / "notes.txt").read_text(encoding="utf-8") == "120"
        assert len(snap["nodes"]) >= 3


def test_web_approval_deny_flow(tmp_path: Path):
    cfg = _make_config(tmp_path)
    fake = FakeLLM(
        [
            LLMResponse("", [ToolCall("run_shell", {"command": "echo hi"})], 40, 10, 0.02),
            LLMResponse("Komut reddedildiği için durdum.", [], 55, 10, 0.02),
        ]
    )
    app = create_app(cfg, llm_factory=lambda _m: fake)
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        sess = client.post("/api/sessions", json={"model": "qwen3.5:4b", "perm": "smart"}).json()
        sid = sess["session"]["id"]

        r_ext = client.post(f"/api/sessions/{sid}/extensions/shell_sandbox", json={"active": True})
        assert r_ext.status_code == 200

        r_msg = client.post(
            f"/api/sessions/{sid}/messages",
            json={"text": "echo hi çalıştır", "attachments": [], "model": "qwen3.5:4b", "perm": "smart"},
        )
        assert r_msg.status_code == 200

        pending_snap = _poll_until(client, sid, lambda s: s["pending_approval"] is not None)
        rid = pending_snap["pending_approval"]["request_id"]
        assert "run_shell" in pending_snap["pending_approval"]["text"]

        r_deny = client.post(f"/api/sessions/{sid}/approvals/{rid}", json={"decision": "deny"})
        assert r_deny.status_code == 200

        done_snap = _poll_until(client, sid, lambda s: s["session"]["status"] == "tamam" and not s["session"]["running"])
        denied_cards = [
            item
            for item in done_snap["feed"]
            if item["type"] == "tool" and item["status"] == "warn" and "permission_denied" in item["summary"]
        ]
        assert denied_cards


def test_web_tui_commands(tmp_path: Path):
    cfg = _make_config(tmp_path)
    app = create_app(cfg, llm_factory=lambda _m: FakeLLM([]))
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        sess = client.post("/api/sessions", json={"model": "qwen3.5:4b", "perm": "smart"}).json()
        sid = sess["session"]["id"]
        base_len = len(sess["tui"])

        r1 = client.post("/api/tui", json={"session_id": sid, "command": "/plan"})
        assert r1.status_code == 200
        assert len(r1.json()["tui"]) == base_len + 1

        r2 = client.post("/api/tui", json={"session_id": sid, "command": "/ext"})
        assert r2.status_code == 200
        assert len(r2.json()["tui"]) == base_len + 2


def test_web_htn_toggle(tmp_path: Path):
    cfg = _make_config(tmp_path)
    fake = FakeLLM(
        [
            LLMResponse("", [ToolCall("set_plan", {"subtasks": ["Adım A", "Adım B"]})], 30, 10, 0.02),
            LLMResponse("Plan oluşturuldu.", [], 40, 8, 0.02),
        ]
    )
    app = create_app(cfg, llm_factory=lambda _m: fake)
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        sess = client.post("/api/sessions", json={"model": "qwen3.5:4b", "perm": "smart"}).json()
        sid = sess["session"]["id"]

        client.post(
            f"/api/sessions/{sid}/messages",
            json={"text": "Plan yap", "attachments": [], "model": "qwen3.5:4b", "perm": "smart"},
        )
        snap = _poll_until(client, sid, lambda s: s["session"]["status"] == "tamam" and not s["session"]["running"])
        leaf = next(t for t in snap["htn"] if t["parent"] is not None)
        assert leaf["status"] == "open"

        toggled = client.post(f"/api/sessions/{sid}/htn/{leaf['id']}/toggle")
        assert toggled.status_code == 200
        updated = next(t for t in toggled.json()["htn"] if t["id"] == leaf["id"])
        assert updated["status"] == "done"


def test_web_file_upload_and_listing(tmp_path: Path):
    cfg = _make_config(tmp_path)
    app = create_app(cfg, llm_factory=lambda _m: FakeLLM([]))
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        r = client.post(
            "/api/files/upload",
            files=[("files", ("sample.csv", b"col1,col2\n1,2\n", "text/csv"))],
        )
        assert r.status_code == 200
        body = r.json()
        assert "sample.csv" in body["uploaded"]
        assert "sample.csv" in body["files"]
        assert (tmp_path / "workspace" / "sample.csv").read_text(encoding="utf-8") == "col1,col2\n1,2\n"


def test_web_dynamic_ablation_condition(tmp_path: Path):
    cfg = _make_config(tmp_path)
    app = create_app(cfg, llm_factory=lambda _m: FakeLLM([]))
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        sess = client.post("/api/sessions", json={"model": "qwen3.5:4b", "perm": "smart"}).json()
        sid = sess["session"]["id"]
        assert sess["ablation"]["condition"] == "full"

        r_base = client.post(f"/api/sessions/{sid}/condition", json={"condition": "baseline"})
        assert r_base.status_code == 200
        snap = r_base.json()
        assert snap["session"]["condition"] == "baseline"
        assert snap["ablation"]["condition"] == "baseline"
        mem_ext = next(e for e in snap["extensions"] if e["id"] == "memory_fts")
        assert mem_ext["active"] is False
        aud_comp = next(c for c in snap["ablation"]["components"] if "AuditorHook" in c["name"])
        assert aud_comp["active"] is False

        r_full = client.post(f"/api/sessions/{sid}/condition", json={"condition": "full"})
        assert r_full.status_code == 200
        snap_full = r_full.json()
        assert snap_full["ablation"]["condition"] == "full"
        mem_ext2 = next(e for e in snap_full["extensions"] if e["id"] == "memory_fts")
        assert mem_ext2["active"] is True

