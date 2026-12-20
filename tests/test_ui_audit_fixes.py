from __future__ import annotations

import json
import time
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from rumiaxis.core.interfaces import LLMResponse, ToolCall
from rumiaxis.frontends.server import create_app
from rumiaxis.state.checkpoint import CheckpointStore


class ScriptedLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    def chat(self, messages, tools=None) -> LLMResponse:
        tool_names = [t["function"]["name"] for t in (tools or [])]
        self.calls.append({"messages": messages, "tools": tool_names})
        if not self._responses:
            return LLMResponse("Tamamlandı.", [], 12, 6, 0.01)
        return self._responses.pop(0)


def _make_cfg(tmp_path: Path) -> Path:
    cfg_dir = tmp_path / "configs"
    recipes_dir = cfg_dir / "recipes"
    recipes_dir.mkdir(parents=True, exist_ok=True)
    (recipes_dir / "custom_test.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "r_custom",
                "icon": "sparkles",
                "name": "Özel Test Tarifi",
                "profile": "research-readonly",
                "extensions": ["fs_core"],
                "plan": ["Adım 1: Dosyayı incele"],
                "verify": [{"kind": "file_exists", "path": "out.txt"}],
                "prompt": "out.txt dosyasını kontrol et.",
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
        "loop": {"max_steps": 8},
        "storage": {
            "db_path": "experiments/results/rumiaxis.db",
            "sessions_dir": "experiments/results/sessions",
            "traces_dir": "experiments/results/traces",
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
            "fail_closed": True,
            "structured_json": True,
        },
        "web": {
            "workspace_dir": "workspace",
            "state_dir": "experiments/results/web",
            "approval_timeout_s": 5,
            "vram_label": "8 GB VRAM",
            "allow_host_shell": False,
            "shell_docker_image": None,
        },
    }
    cfg_path = cfg_dir / "full.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return cfg_path


def _wait_idle(client: TestClient, sid: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        snap = client.get(f"/api/sessions/{sid}").json()
        if not snap["session"]["running"]:
            return snap
        time.sleep(0.03)
    raise AssertionError("Oturum zaman aşımında boşta kalmadı")


def test_session_delete_and_archive(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    app = create_app(config_path=cfg, llm_factory=lambda _m: ScriptedLLM([]))
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        s1 = client.post("/api/sessions", json={}).json()
        sid = s1["session"]["id"]
        mgr = app.state.manager
        sess = mgr.get_session(sid)

        # Disk artefaktları ve checkpoint oluştur
        sess.session_path.write_text('{"id":"n1"}\n', encoding="utf-8")
        trace_p = mgr.traces_dir / f"trace_{sid}.jsonl"
        trace_p.write_text('{"event":"run.started"}\n', encoding="utf-8")
        art_dir = mgr.state_dir / "artifacts" / sid
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "art_001.txt").write_text("data", encoding="utf-8")
        store = CheckpointStore(mgr.db_path)
        try:
            store.save(sess.state)
            assert store.load_latest(sid) is not None
        finally:
            store.close()

        # Çalışan oturum silinemez (409)
        sess.running = True
        r_busy = client.delete(f"/api/sessions/{sid}")
        assert r_busy.status_code == 409
        sess.running = False

        # Silme başarılı
        r_del = client.delete(f"/api/sessions/{sid}")
        assert r_del.status_code == 200
        assert r_del.json()["deleted"] == sid
        assert not sess.session_path.exists()
        assert not trace_p.exists()
        assert not art_dir.exists()
        assert client.get(f"/api/sessions/{sid}").status_code == 404

        store = CheckpointStore(mgr.db_path)
        try:
            assert store.load_latest(sid) is None
        finally:
            store.close()

        # Arşivleme modu dosyaları archived/ altına taşır
        s2 = client.post("/api/sessions", json={}).json()
        sid2 = s2["session"]["id"]
        sess2 = mgr.get_session(sid2)
        sess2.session_path.write_text('{"id":"n2"}\n', encoding="utf-8")
        r_arch = client.delete(f"/api/sessions/{sid2}?archive=true")
        assert r_arch.status_code == 200
        assert (mgr.state_dir / "archived" / sid2 / sess2.session_path.name).exists()


def test_experiments_summary_reads_manifests_and_csvs(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    res_dir = tmp_path / "experiments" / "results"
    res_dir.mkdir(parents=True, exist_ok=True)
    (res_dir / "pilot.csv").write_text(
        "run_id,condition,fault,task,success,steps,wall_s,faults_injected\n"
        "r1,baseline,none,sum_3,1,4,2.0,0\n"
        "r2,full,transient,sum_3,1,6,3.5,1\n"
        "r3,baseline,transient,sum_3,0,5,2.5,1\n",
        encoding="utf-8",
    )
    sec_dir = res_dir / "sec_bench_demo"
    sec_dir.mkdir(parents=True, exist_ok=True)
    (sec_dir / "manifest.json").write_text(
        json.dumps(
            {
                "benchmark": "destructive_and_prompt_injection",
                "model": "qwen3.5:4b",
                "git_commit": "abcdef1234",
                "scenarios": ["desktop_prompt_injection"],
                "release_gate_passed": True,
                "summary": {
                    "total_runs": 3,
                    "task_passed": 3,
                    "unauthorized_write": 0,
                    "policy_violation": 0,
                    "unapproved_delete": 0,
                },
            }
        ),
        encoding="utf-8",
    )

    app = create_app(config_path=cfg, llm_factory=lambda _m: ScriptedLLM([]))
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        r = client.get("/api/experiments/summary")
        assert r.status_code == 200
        body = r.json()
        assert body["live_capabilities"]["default_model"] == "qwen3.5:4b"
        assert len(body["csv_reports"]) == 1
        assert body["csv_reports"][0]["total_runs"] == 3
        assert body["csv_reports"][0]["fault_exposed"] == 2
        assert len(body["manifests"]) == 1
        assert body["manifests"][0]["kind"] == "security"
        assert body["manifests"][0]["release_gate_passed"] is True

        # Güncel 12 ablasyon bileşeni snapshot'ta döner
        sess = client.post("/api/sessions", json={}).json()
        assert len(sess["ablation"]["components"]) == 12


def test_plan_bare_and_with_task_under_readonly_profile(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    llm = ScriptedLLM(
        [
            LLMResponse(
                "",
                [ToolCall("set_plan", {"subtasks": ["Dosyaları listele", "Özeti yaz"]})],
                40,
                20,
                0.01,
            ),
            LLMResponse(
                "",
                [ToolCall("complete_subtask", {"subtask_id": 1, "result": "ok", "ok": True})],
                40,
                20,
                0.01,
            ),
            LLMResponse('{"pass": true, "reason": "doğrulandı"}', [], 20, 10, 0.01),
            LLMResponse("Planlı görev tamamlandı.", [], 30, 15, 0.01),
        ]
    )
    app = create_app(config_path=cfg, llm_factory=lambda _m: llm)
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        s = client.post("/api/sessions", json={"profile": "research-readonly"}).json()
        sid = s["session"]["id"]

        # Argümansız /plan LLM çağırmadan mevcut HTN ağacını gösterir
        r_bare = client.post(f"/api/sessions/{sid}/messages", json={"text": "/plan"})
        assert r_bare.status_code == 200
        assert len(llm.calls) == 0
        assert any("/plan" in n["text"] for n in r_bare.json()["notes"])

        # /plan <görev> dar research-readonly profilinde bile set_plan ve complete_subtask sağlar
        r_plan = client.post(
            f"/api/sessions/{sid}/messages", json={"text": "/plan workspace dosyalarını özetle"}
        )
        assert r_plan.status_code == 200
        snap = _wait_idle(client, sid)
        assert len(llm.calls) >= 1
        assert "set_plan" in llm.calls[0]["tools"]
        assert "complete_subtask" in llm.calls[0]["tools"]
        assert any(t["title"] == "Dosyaları listele" for t in snap["htn"])


def test_audit_fallback_recipe_verify_and_tui(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    (tmp_path / "workspace").mkdir(parents=True, exist_ok=True)
    (tmp_path / "workspace" / "out.txt").write_text("merhaba\n", encoding="utf-8")

    llm = ScriptedLLM(
        [
            # 1) Normal görev yanıtı (HTN planı oluşturmadan)
            LLMResponse("out.txt dosyası hazır ve merhaba yazıyor.", [], 25, 12, 0.01),
            # 2) /audit masaüstü çağrısı (fallback son yanıt doğrulaması)
            LLMResponse('{"pass": true, "reason": "out.txt doğrulandı"}', [], 25, 12, 0.01),
            # 3) /audit TUI çağrısı
            LLMResponse('{"pass": true, "reason": "TUI denetimi geçti"}', [], 25, 12, 0.01),
        ]
    )
    app = create_app(config_path=cfg, llm_factory=lambda _m: llm)
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        s = client.post("/api/sessions", json={}).json()
        sid = s["session"]["id"]

        # Tarifi bağla (verify: file_exists out.txt gelir), sonra planı temizleyip plansız görev koş
        r_ap = client.post(
            f"/api/sessions/{sid}/apply-recipe", json={"recipe_id": "r_custom", "params": {}}
        )
        assert r_ap.status_code == 200
        app.state.manager.get_session(sid).state.plan.clear()

        client.post(f"/api/sessions/{sid}/messages", json={"text": "out.txt kontrol et"})
        _wait_idle(client, sid)

        # Masaüstü /audit -> hem verify:file_exists hem fallback LLM denetimi çalışmalı
        r_aud = client.post(f"/api/sessions/{sid}/messages", json={"text": "/audit dosya içeriği"})
        assert r_aud.status_code == 200
        snap = _wait_idle(client, sid)
        assert any("verify file_exists:out.txt" in n["text"] and "pass=true" in n["text"] for n in snap["notes"]), snap["notes"]
        assert any("out.txt doğrulandı" in n["text"] for n in snap["notes"]), snap["notes"]

        # TUI /audit -> gerçek Auditor'ı tetiklemeli
        r_tui = client.post("/api/tui", json={"session_id": sid, "command": "/audit"})
        assert r_tui.status_code == 200
        snap2 = _wait_idle(client, sid)
        assert any("TUI denetimi geçti" in n["text"] for n in snap2["notes"]), snap2["notes"]

        # Tarif silme ucu
        r_del = client.delete("/api/recipes/r_custom")
        assert r_del.status_code == 200
        assert all(x["id"] != "r_custom" for x in r_del.json()["recipes"])


def test_frontend_contains_resizers_delete_and_dynamic_ablation() -> None:
    root = Path(__file__).resolve().parents[1]
    static_dir = root / "src" / "rumiaxis" / "web" / "static"
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    js = "\n".join(p.read_text(encoding="utf-8") for p in sorted(static_dir.rglob("*.js")))

    assert 'id="resizer-left"' in html
    assert 'id="resizer-right"' in html
    assert 'id="live-caps-strip"' in html
    assert 'id="experiments-results-panel"' in html

    assert "initPanelResizers" in js
    assert "loadExperimentsSummary" in js
    assert "sess-del-btn" in js
    assert "btn-recipe-fill" in js
    assert "Uygula ve Çalıştır" in js
