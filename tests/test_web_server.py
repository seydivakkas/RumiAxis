from __future__ import annotations

import threading
import time
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from rumiaxis.core.interfaces import LLMResponse, SessionNode, ToolCall
from rumiaxis.frontends.server import create_app
from rumiaxis.frontends.web_bridge import WebSocketBridge
from rumiaxis.memory.episodic import EpisodicMemory
from rumiaxis.memory.persistent import PersistentMemory


class MockLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    def chat(self, messages, tools=None) -> LLMResponse:
        if not self._responses:
            return LLMResponse("Tamamlandı.", [], 12, 6, 0.01)
        return self._responses.pop(0)


def _make_config(tmp_path: Path) -> Path:
    cfg_dir = tmp_path / "configs"
    recipes_dir = cfg_dir / "recipes"
    recipes_dir.mkdir(parents=True, exist_ok=True)
    (recipes_dir / "sample.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "r_test",
                "icon": "file-code",
                "name": "Test Tarifi",
                "prompt": "test.txt dosyasına merhaba yaz.",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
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
            "allow_host_shell": True,
        },
        "mcp_servers": [],
    }
    cfg_path = cfg_dir / "full.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return cfg_path


def _poll_until(client: TestClient, sid: str, predicate, timeout_s: float = 10.0) -> dict:
    deadline = time.time() + timeout_s
    last = {}
    while time.time() < deadline:
        r = client.get(f"/api/sessions/{sid}")
        assert r.status_code == 200
        last = r.json()
        if predicate(last):
            return last
        time.sleep(0.04)
    raise AssertionError(f"Zaman aşımı; son durum: {last.get('session')}")


# --- WebSocketBridge Birim Testleri ---


def test_ws_bridge_on_event_publishes_json():
    published: list[dict] = []
    bridge = WebSocketBridge(publish_fn=published.append)
    node = SessionNode(
        node_id="n1",
        parent_id=None,
        kind="user",
        payload={"role": "user", "content": "merhaba"},
        ts=123.0,
        meta={"display": "merhaba"},
    )
    bridge.on_event(node)
    assert len(published) == 1
    assert published[0]["type"] == "event"
    assert published[0]["node"]["node_id"] == "n1"
    assert published[0]["node"]["payload"]["content"] == "merhaba"


def test_ws_bridge_confirm_action_approve_once_session_and_deny():
    published: list[dict] = []
    bridge = WebSocketBridge(publish_fn=published.append, approval_timeout_s=2.0)

    # read_only otomatik onaylanır
    assert bridge.confirm_action(ToolCall("read_file", {"path": "a.txt"}), "read_only") is True

    # deny
    result_deny: list[bool] = []
    t1 = threading.Thread(
        target=lambda: result_deny.append(
            bridge.confirm_action(ToolCall("run_shell", {"command": "ls"}), "exec_or_external")
        )
    )
    t1.start()
    while bridge.pending_approval is None:
        time.sleep(0.01)
    assert bridge.resolve_approval(bridge.pending_approval["request_id"], "deny") is True
    t1.join(timeout=2.0)
    assert result_deny == [False]

    # approve_once
    result_once: list[bool] = []
    t2 = threading.Thread(
        target=lambda: result_once.append(
            bridge.confirm_action(ToolCall("run_shell", {"command": "echo 1"}), "exec_or_external")
        )
    )
    t2.start()
    while bridge.pending_approval is None:
        time.sleep(0.01)
    assert bridge.resolve_approval(bridge.pending_approval["request_id"], "approve_once") is True
    t2.join(timeout=2.0)
    assert result_once == [True]
    assert "run_shell" not in bridge.always_allowed

    # approve_session -> sonraki çağrıda beklemeden onaylar
    result_sess: list[bool] = []
    t3 = threading.Thread(
        target=lambda: result_sess.append(
            bridge.confirm_action(ToolCall("run_shell", {"command": "echo 2"}), "exec_or_external")
        )
    )
    t3.start()
    while bridge.pending_approval is None:
        time.sleep(0.01)
    assert bridge.resolve_approval(bridge.pending_approval["request_id"], "approve_session") is True
    t3.join(timeout=2.0)
    assert result_sess == [True]
    assert bridge.confirm_action(ToolCall("run_shell", {"command": "echo 3"}), "exec_or_external") is True


def test_ws_bridge_confirm_timeout_denies():
    bridge = WebSocketBridge(publish_fn=lambda _m: None, approval_timeout_s=0.05)
    assert bridge.confirm_action(ToolCall("run_shell", {"command": "sleep 1"}), "exec_or_external") is False


def test_ws_bridge_escalate_continue_and_abort():
    published: list[dict] = []
    bridge = WebSocketBridge(publish_fn=published.append, approval_timeout_s=2.0)

    out1: list[tuple[str, str]] = []
    t1 = threading.Thread(target=lambda: out1.append(bridge.escalate("Döngü takıldı")))
    t1.start()
    while bridge.pending_escalation is None:
        time.sleep(0.01)
    assert bridge.resolve_escalation(bridge.pending_escalation["request_id"], "continue", "Dosyayı listele")
    t1.join(timeout=2.0)
    assert out1 == [("continue", "Dosyayı listele")]

    out2: list[tuple[str, str]] = []
    t2 = threading.Thread(target=lambda: out2.append(bridge.escalate("Tekrar başarısız")))
    t2.start()
    while bridge.pending_escalation is None:
        time.sleep(0.01)
    assert bridge.resolve_escalation(bridge.pending_escalation["request_id"], "abort", "")
    t2.join(timeout=2.0)
    assert out2 == [("abort", "")]


# --- FastAPI + WebSocket Uç Noktası Testleri ---


def test_server_sessions_recipes_extensions_and_toggle(tmp_path: Path):
    cfg = _make_config(tmp_path)
    app = create_app(cfg, llm_factory=lambda _m: MockLLM([]))
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        r_rec = client.get("/api/recipes")
        assert r_rec.status_code == 200
        assert any(r["id"] == "r_test" for r in r_rec.json()["recipes"])

        r_ext = client.get("/api/extensions")
        assert r_ext.status_code == 200
        ext_ids = {e["id"] for e in r_ext.json()["extensions"]}
        assert {"fs_core", "memory_fts", "shell_sandbox"}.issubset(ext_ids)

        created = client.post("/api/sessions", json={"model": "qwen3.5:4b", "perm": "smart"}).json()
        sid = created["session"]["id"]

        listed = client.get("/api/sessions").json()["sessions"]
        assert any(s["id"] == sid for s in listed)

        toggled = client.post(f"/api/sessions/{sid}/extensions/shell_sandbox/toggle")
        assert toggled.status_code == 200
        data = toggled.json()
        assert data["toggled"]["id"] == "shell_sandbox"
        assert data["toggled"]["active"] is True
        assert data["toggled"]["tokens"] > 0


def test_server_checkout_and_memory_tiers(tmp_path: Path):
    cfg = _make_config(tmp_path)
    fake = MockLLM(
        [
            LLMResponse("", [ToolCall("write_file", {"path": "a.txt", "content": "42"})], 20, 8, 0.01),
            LLMResponse("Yazıldı.", [], 25, 6, 0.01),
        ]
    )
    app = create_app(cfg, llm_factory=lambda _m: fake)
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        sid = client.post("/api/sessions", json={"model": "qwen3.5:4b", "perm": "smart"}).json()["session"]["id"]
        client.post(f"/api/sessions/{sid}/messages", json={"text": "a.txt yaz"})
        snap = _poll_until(client, sid, lambda s: s["session"]["status"] == "tamam" and not s["session"]["running"])

        first_node_id = snap["nodes"][0]["id"]
        chk = client.post(
            f"/api/sessions/{sid}/checkout",
            json={"node_id": first_node_id, "summary": "Alternatif deneme"},
        )
        assert chk.status_code == 200
        chk_snap = chk.json()
        assert any(n["kind"] == "branch_summary" for n in chk_snap["nodes"])

        db_path = tmp_path / "results" / "rumiaxis.db"
        pm = PersistentMemory(db_path)
        pm.add("CSV dosyaları UTF-8 olmalıdır", kind="fact", task_id=sid)
        pm.close()
        ep = EpisodicMemory(db_path)
        ep.record(sid, "CSV analizi yap", "done", 3, "Önce başlık satırını doğrula")
        ep.close()

        m_work = client.get(f"/api/memory/working?session_id={sid}")
        assert m_work.status_code == 200 and len(m_work.json()["items"]) > 0

        m_fts = client.get("/api/memory/fts?q=UTF")
        assert m_fts.status_code == 200 and len(m_fts.json()["items"]) >= 1

        m_ep = client.get("/api/memory/episodic?q=CSV")
        assert m_ep.status_code == 200 and len(m_ep.json()["items"]) >= 1


def test_server_websocket_commands_and_approval(tmp_path: Path):
    cfg = _make_config(tmp_path)
    fake = MockLLM(
        [
            LLMResponse("", [ToolCall("run_shell", {"command": "echo ws_ok"})], 30, 10, 0.02),
            LLMResponse("Kabuk komutu onaylandı ve çalıştı.", [], 40, 10, 0.02),
        ]
    )
    app = create_app(cfg, llm_factory=lambda _m: fake)
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        sid = client.post("/api/sessions", json={"model": "qwen3.5:4b", "perm": "smart"}).json()["session"]["id"]
        client.post(f"/api/sessions/{sid}/extensions/shell_sandbox/toggle")

        with client.websocket_connect(f"/ws/{sid}") as ws:
            first = ws.receive_json()
            assert first["type"] == "snapshot"

            # TUI komutu (/plan)
            ws.send_json({"type": "command", "command": "/plan"})
            got_plan = False
            for _ in range(5):
                msg = ws.receive_json()
                if msg.get("type") == "snapshot" and any(
                    "/plan" in entry["title"] for entry in msg["data"]["tui"]
                ):
                    got_plan = True
                    break
            assert got_plan

            # Mesaj gönder -> onay isteği bekle -> WS üzerinden approve_once gönder
            ws.send_json({"type": "message", "text": "echo ws_ok çalıştır"})
            req_id = None
            for _ in range(30):
                msg = ws.receive_json()
                if msg.get("type") == "approval_required":
                    req_id = msg["data"]["request_id"]
                    break
                if msg.get("type") == "snapshot" and msg["data"].get("pending_approval"):
                    req_id = msg["data"]["pending_approval"]["request_id"]
                    break
            assert req_id is not None

            ws.send_json({"type": "approval", "request_id": req_id, "decision": "approve_once"})

            done_snap = _poll_until(
                client, sid, lambda s: s["session"]["status"] == "tamam" and not s["session"]["running"]
            )
            shell_cards = [
                it for it in done_snap["feed"] if it["type"] == "tool" and it["name"] == "run_shell"
            ]
            assert shell_cards and shell_cards[0]["status"] == "ok"
