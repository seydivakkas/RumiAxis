from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import yaml
from fastapi.testclient import TestClient

from rumiaxis.core.interfaces import LLMResponse, ToolCall
from rumiaxis.frontends.server import create_app


class _ScriptedLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        role: str = "agent",
    ) -> LLMResponse:
        if self._responses:
            return self._responses.pop(0)
        return LLMResponse(content="Tamamlandı.", tool_calls=[], prompt_tokens=30, completion_tokens=10)


def _make_config(tmp_path: Path) -> Path:
    cfg = {
        "model": {"name": "mock-model", "host": "http://127.0.0.1:11434", "num_ctx": 8192},
        "loop": {"max_steps": 6},
        "auditor": {"deterministic_only": True, "max_audits_per_run": 1},
        "storage": {
            "db_path": str(tmp_path / "rumiaxis.db"),
            "traces_dir": str(tmp_path / "traces"),
        },
        "web": {
            "workspace_dir": str(tmp_path / "ws_default"),
            "state_dir": str(tmp_path / "web_state"),
            "approval_timeout_s": 10.0,
            "trigger_poll_interval_s": 0,
        },
    }
    cfg_dir = tmp_path / "configs"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "test.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return cfg_path


def _wait_for(predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_runtime_split_into_modular_services() -> None:
    web_dir = Path(__file__).resolve().parent.parent / "src" / "rumiaxis" / "web"
    expected_modules = [
        "runtime.py",
        "sessions.py",
        "runner.py",
        "recipes_service.py",
        "experiments_service.py",
        "workspace_security.py",
    ]
    for mod in expected_modules:
        assert (web_dir / mod).is_file(), f"Eksik modül: {mod}"
    runtime_lines = (web_dir / "runtime.py").read_text(encoding="utf-8").splitlines()
    assert len(runtime_lines) < 600, f"runtime.py hâlâ çok büyük: {len(runtime_lines)} satır"


def test_parallel_sessions_do_not_block_each_other_while_awaiting_approval(tmp_path: Path) -> None:
    cfg_path = _make_config(tmp_path)
    ws_default = tmp_path / "ws_default"
    ws_default.mkdir(parents=True, exist_ok=True)
    (ws_default / "temp_a.txt").write_text("silinecek", encoding="utf-8")

    # Model adına göre iki ayrı LLM senaryosu:
    # - model-a: delete_file çağırıp insan onayında bekler
    # - model-b: hemen cevap dönüp biter
    def factory(model_name: str):
        if model_name == "model-a":
            return _ScriptedLLM(
                [
                    LLMResponse(
                        content="temp_a.txt dosyasını siliyorum.",
                        tool_calls=[
                            ToolCall(name="delete_file", arguments={"path": "temp_a.txt"})
                        ],
                        prompt_tokens=40,
                        completion_tokens=15,
                    ),
                    LLMResponse(
                        content="İzin reddedildiği için dosya silinmedi.",
                        tool_calls=[],
                        prompt_tokens=50,
                        completion_tokens=12,
                    ),
                ]
            )
        return _ScriptedLLM(
            [
                LLMResponse(
                    content="B oturumu paralel olarak tamamlandı.",
                    tool_calls=[],
                    prompt_tokens=35,
                    completion_tokens=12,
                )
            ]
        )

    app = create_app(config_path=cfg_path, llm_factory=factory)
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        sa = client.post("/api/sessions", json={"model": "model-a", "perm": "smart"}).json()["session"]["id"]
        sb = client.post("/api/sessions", json={"model": "model-b", "perm": "smart"}).json()["session"]["id"]

        # 1) A oturumunu başlat -> delete_file insan onayı beklerken duraklasın
        r_a = client.post(f"/api/sessions/{sa}/messages", json={"text": "temp_a.txt sil"})
        assert r_a.status_code == 200

        got_approval = _wait_for(
            lambda: client.get(f"/api/sessions/{sa}").json().get("pending_approval") is not None
        )
        assert got_approval, "A oturumu onay bekleme durumuna geçmedi"
        req_id = client.get(f"/api/sessions/{sa}").json()["pending_approval"]["request_id"]

        # 2) Aynı oturuma (A) ikinci eşzamanlı mesaj -> 409 dönmeli
        r_a_dup = client.post(f"/api/sessions/{sa}/messages", json={"text": "ikinci mesaj"})
        assert r_a_dup.status_code == 409

        # 3) Farklı oturuma (B) mesaj -> A onay beklerken BLOKE OLMADAN çalışıp bitmeli!
        r_b = client.post(f"/api/sessions/{sb}/messages", json={"text": "B görevi"})
        assert r_b.status_code == 200, f"B oturumu A tarafından bloklandı: {r_b.text}"

        b_done = _wait_for(
            lambda: not client.get(f"/api/sessions/{sb}").json()["session"]["running"]
        )
        assert b_done, "B oturumu paralel olarak tamamlanamadı"
        snap_b = client.get(f"/api/sessions/{sb}").json()
        assert snap_b["session"]["status"] == "tamam"

        # 4) A oturumunun onayını reddet -> A da temizce tamamlanmalı
        r_deny = client.post(
            f"/api/sessions/{sa}/approvals/{req_id}",
            json={"decision": "deny"},
        )
        assert r_deny.status_code == 200
        a_done = _wait_for(
            lambda: not client.get(f"/api/sessions/{sa}").json()["session"]["running"]
        )
        assert a_done, "A oturumu red sonrası kapanmadı"
        assert (ws_default / "temp_a.txt").exists(), "Reddedilen dosya silinmemeli"


def test_per_session_workspace_isolation(tmp_path: Path) -> None:
    cfg_path = _make_config(tmp_path)
    dir_a = tmp_path / "proj_alpha"
    dir_b = tmp_path / "proj_beta"
    dir_a.mkdir(parents=True, exist_ok=True)
    dir_b.mkdir(parents=True, exist_ok=True)
    (dir_a / "alpha_only.txt").write_text("ALPHA_SECRET_VALUE", encoding="utf-8")
    (dir_b / "beta_only.txt").write_text("BETA_SECRET_VALUE", encoding="utf-8")

    def factory(_model: str):
        return _ScriptedLLM(
            [
                LLMResponse(
                    content="Klasörü listeliyorum.",
                    tool_calls=[ToolCall(name="list_files", arguments={})],
                    prompt_tokens=30,
                    completion_tokens=10,
                ),
                LLMResponse(
                    content="Listeleme bitti.",
                    tool_calls=[],
                    prompt_tokens=40,
                    completion_tokens=10,
                ),
            ]
        )

    app = create_app(config_path=cfg_path, llm_factory=factory)
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        sa = client.post("/api/sessions", json={"model": "m1", "perm": "smart"}).json()["session"]["id"]
        sb = client.post("/api/sessions", json={"model": "m1", "perm": "smart"}).json()["session"]["id"]

        res_a = client.post(
            "/api/workspace/select",
            json={"path": str(dir_a), "session_id": sa},
        )
        assert res_a.status_code == 200
        res_b = client.post(
            "/api/workspace/select",
            json={"path": str(dir_b), "session_id": sb},
        )
        assert res_b.status_code == 200

        # A ve B kendi klasörlerini görmeli, birbirini ezmemeli
        ws_a = client.get(f"/api/workspace?session_id={sa}").json()
        ws_b = client.get(f"/api/workspace?session_id={sb}").json()
        assert Path(ws_a["path"]).resolve() == dir_a.resolve()
        assert Path(ws_b["path"]).resolve() == dir_b.resolve()

        files_a = client.get(f"/api/files?session_id={sa}").json()["files"]
        files_b = client.get(f"/api/files?session_id={sb}").json()["files"]
        assert files_a == ["alpha_only.txt"]
        assert files_b == ["beta_only.txt"]

        # Ajan her iki oturumda da kendi workspace'indeki dosyayı listelemeli
        assert client.post(f"/api/sessions/{sa}/messages", json={"text": "listele"}).status_code == 200
        assert client.post(f"/api/sessions/{sb}/messages", json={"text": "listele"}).status_code == 200
        assert _wait_for(lambda: not client.get(f"/api/sessions/{sa}").json()["session"]["running"])
        assert _wait_for(lambda: not client.get(f"/api/sessions/{sb}").json()["session"]["running"])

        feed_a = client.get(f"/api/sessions/{sa}").json()["feed"]
        feed_b = client.get(f"/api/sessions/{sb}").json()["feed"]
        tool_a = [f for f in feed_a if f.get("type") == "tool" and f.get("name") == "list_files"]
        tool_b = [f for f in feed_b if f.get("type") == "tool" and f.get("name") == "list_files"]
        assert tool_a and "alpha_only.txt" in tool_a[0]["output"]
        assert "beta_only.txt" not in tool_a[0]["output"]
        assert tool_b and "beta_only.txt" in tool_b[0]["output"]
        assert "alpha_only.txt" not in tool_b[0]["output"]
