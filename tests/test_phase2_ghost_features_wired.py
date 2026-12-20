from __future__ import annotations

import time
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from rumiaxis.core.interfaces import LLMResponse
from rumiaxis.frontends.server import create_app
from rumiaxis.memory.working import WorkingMemory


class _SubagentScriptLLM:
    def __init__(self) -> None:
        self.calls = 0

    def chat(self, messages, tools=None, role="agent", response_format=None) -> LLMResponse:
        self.calls += 1
        return LLMResponse(f"Alt görev #{self.calls} tamamlandı.", [], 25, 10, 0.01, role=role)


def _make_cfg(tmp_path: Path, poll_interval: float = 1.0) -> Path:
    cfg_dir = tmp_path / "configs"
    recipes_dir = cfg_dir / "recipes"
    recipes_dir.mkdir(parents=True, exist_ok=True)
    (recipes_dir / "ro_sample.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "r_ro",
                "name": "Salt Okunur Tarif",
                "profile": "research-readonly",
                "risk": "read_only",
                "extensions": ["fs_core"],
                "prompt": "workspace incele",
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
        "web": {
            "workspace_dir": "workspace",
            "state_dir": "experiments/results/web",
            "approval_timeout_s": 5,
            "trigger_poll_interval_s": poll_interval,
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


def test_manager_executor_wired_into_runtime_and_dynamic_badges(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, poll_interval=1.0)
    llm = _SubagentScriptLLM()
    app = create_app(config_path=cfg, llm_factory=lambda _m: llm)
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        # 1) Arka plan tetikleyici zamanlayıcısı lifespan ile gerçekten başlar
        trig_data = client.get("/api/triggers").json()
        assert trig_data["scheduler_running"] is True
        assert trig_data["poll_interval_s"] == 1.0

        s = client.post("/api/sessions", json={}).json()
        sid = s["session"]["id"]

        # 2) Dinamik mimari rozetleri: subagents varsayılan KAPALI, Docker kapalı -> KAPALI!
        comps = {c["name"]: c for c in s["ablation"]["components"]}
        assert comps["HTN + İzole Alt-Ajanlar"]["active"] is False
        assert comps["Docker Ephemeral Sandbox"]["active"] is False

        # 3) Profil değiştirme ucu çalışır
        r_prof = client.post(
            f"/api/sessions/{sid}/profile", json={"profile": "research-readonly"}
        )
        assert r_prof.status_code == 200
        assert r_prof.json()["session"]["profile"] == "research-readonly"

        # 4) İzole Alt-Ajanları aç + HTN plan ekle -> ManagerExecutorOrchestrator gerçek koşuda çalışsın!
        r_sub = client.post(f"/api/sessions/{sid}/subagents", json={"enabled": True})
        assert r_sub.status_code == 200
        comps_on = {c["name"]: c for c in r_sub.json()["ablation"]["components"]}
        assert comps_on["HTN + İzole Alt-Ajanlar"]["active"] is True

        sess = app.state.manager.get_session(sid)
        WorkingMemory(sess.state).set_plan(["Dosyaları oku", "Özeti yaz"])
        r_msg = client.post(f"/api/sessions/{sid}/messages", json={"text": "Planı alt ajanlarla yürüt"})
        assert r_msg.status_code == 200
        snap = _wait_idle(client, sid)
        assert snap["session"]["status"] == "tamam"
        sub_events = [e for e in snap["telemetry"] if e.get("event") == "subagent.completed"]
        assert len(sub_events) == 2
        assert sub_events[0]["profile"] == "research-readonly"
        assert sub_events[1]["profile"] == "file-organizer"


def test_phase2_ui_controls_wired_in_html_and_js() -> None:
    root = Path(__file__).resolve().parents[1]
    static_dir = root / "src" / "rumiaxis" / "web" / "static"
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    js = "\n".join(p.read_text(encoding="utf-8") for p in sorted(static_dir.rglob("*.js")))

    for dom_id in (
        "btn-pause-run",
        "btn-resume-run",
        "profile-select",
        "btn-toggle-subagents",
        "checkpoints-replay-box",
        "btn-load-replay",
        "insp-panel-auto",
        "trigger-create-form",
        "btn-poll-triggers",
        "triggers-queue-list",
    ):
        assert dom_id in html, f"HTML eksik DOM id: {dom_id}"

    for endpoint in (
        "/pause",
        "/resume",
        "/checkpoints",
        "/replay",
        "/profile",
        "/subagents",
        "/api/profiles",
        "/api/triggers",
        "/api/triggers/poll",
    ):
        assert endpoint in js, f"JS eksik endpoint bağlantısı: {endpoint}"
