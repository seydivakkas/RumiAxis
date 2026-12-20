from __future__ import annotations

import json
import shutil
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall, ToolResult
from rumiaxis.core.recipes import (
    RecipeSpec,
    run_recipe_preflight,
    run_recipe_verifications,
)
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.frontends.server import create_app
from rumiaxis.hooks.auditor import Auditor, AuditorHook
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.schema import TaskState


class _PassAuditorLLM:
    def chat(self, messages, tools=None, response_format=None, role="auditor") -> LLMResponse:
        return LLMResponse('{"pass": true, "reason": "ok"}', [], 10, 5, 0.01)


def _make_test_app(tmp_path: Path, allow_host_shell: bool = False):
    repo_root = Path(__file__).resolve().parents[1]
    (tmp_path / "configs").mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_root / "configs" / "recipes", tmp_path / "configs" / "recipes")
    ws = tmp_path / "workspace"
    ws.mkdir(exist_ok=True)

    cfg = {
        "model": {"name": "mock", "host": "http://localhost:11434", "num_ctx": 8192},
        "loop": {"max_steps": 15},
        "web": {
            "workspace_dir": str(ws),
            "state_dir": str(tmp_path / "state"),
            "approval_timeout_s": 5,
            "allow_host_shell": allow_host_shell,
            "shell_docker_image": None,
        },
        "auditor": {"enabled": False},
        "mcp_servers": [],
    }
    cfg_path = tmp_path / "configs" / "full.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return create_app(config_path=cfg_path, llm_factory=lambda _m: _PassAuditorLLM()), ws


def test_recipe_crud_and_save_session_as_recipe(tmp_path: Path):
    app, ws = _make_test_app(tmp_path)
    (ws / "a.txt").write_text("merhaba\n", encoding="utf-8")
    client = TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token})

    # 1) POST /api/recipes ile yeni özel tarif oluştur (Türkçe karakterli ad -> güvenli slug)
    created = client.post(
        "/api/recipes",
        json={
            "name": "Haftalık Özet Çıkar",
            "prompt": "a.txt dosyasını özetle",
            "profile": "research-readonly",
            "plan": ["a.txt oku", "özetle"],
        },
    )
    assert created.status_code == 200
    body = created.json()
    assert body["ok"] is True
    rid = body["recipe"]["id"]
    assert rid == "haftalik_ozet_cikar"
    assert body["recipe"]["user_created"] is True
    assert (tmp_path / "configs" / "recipes" / f"{rid}.yaml").is_file()

    # 2) Oturumu tarif olarak kaydet (apply-recipe ile plan + profil hazırla -> save-recipe)
    sess = client.post("/api/sessions", json={"perm": "smart"}).json()
    sid = sess["session"]["id"]
    client.post(
        f"/api/sessions/{sid}/apply-recipe",
        json={"recipe_id": "r6", "params": {"target_file": "a.txt", "question": "Özet?"}},
    )
    # Oturuma bir goal ata (normalde submit sırasında atanır)
    app.state.manager.get_session(sid).state.goal = "a.txt dosyasını salt okunur incele"

    saved_sess = client.post(
        f"/api/sessions/{sid}/save-recipe",
        json={"name": "Benim Özel Araştırmam"},
    )
    assert saved_sess.status_code == 200
    s_rec = saved_sess.json()["recipe"]
    assert s_rec["id"] == "benim_ozel_arastirmam"
    assert s_rec["profile"] == "research-readonly"
    assert len(s_rec["plan"]) == 2
    assert (tmp_path / "configs" / "recipes" / "benim_ozel_arastirmam.yaml").is_file()

    # 3) DELETE /api/recipes/{id} ile silme ve path traversal reddi
    del_ok = client.delete(f"/api/recipes/{rid}")
    assert del_ok.status_code == 200
    assert not (tmp_path / "configs" / "recipes" / f"{rid}.yaml").exists()

    bad_del = client.delete("/api/recipes/..evil")
    assert bad_del.status_code == 400


def test_recipe_preflight_detects_missing_files_and_sandbox_blockers(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()

    ro_recipe = RecipeSpec.from_dict(
        {
            "id": "ro_check",
            "name": "RO İnceleme",
            "profile": "research-readonly",
            "risk": "read_only",
            "parameters": [{"name": "target", "label": "Dosya", "type": "workspace_file", "default": "missing.csv"}],
            "prompt": "{{target}} incele",
        }
    )
    pf_missing = run_recipe_preflight(ro_recipe, workdir=ws)
    assert pf_missing["ok"] is False
    assert any("bulunamadı" in b.lower() for b in pf_missing["blockers"])

    (ws / "missing.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    pf_ok = run_recipe_preflight(ro_recipe, workdir=ws)
    assert pf_ok["ok"] is True

    # shell_sandbox gerektiren tarif: ne Docker ne allow_host_shell -> engel!
    sbx_recipe = RecipeSpec.from_dict(
        {
            "id": "sbx_check",
            "name": "Kod Test",
            "profile": "sandbox-coder",
            "extensions": ["fs_core", "shell_sandbox"],
            "prompt": "test koş",
        }
    )
    pf_no_sbx = run_recipe_preflight(
        sbx_recipe, workdir=ws, shell_docker_image=None, allow_host_shell=False
    )
    assert pf_no_sbx["ok"] is False
    assert any("shell_sandbox" in b for b in pf_no_sbx["blockers"])

    pf_docker_down = run_recipe_preflight(
        sbx_recipe,
        workdir=ws,
        shell_docker_image="python:3.12-slim",
        docker_available_fn=lambda: False,
    )
    assert pf_docker_down["ok"] is False
    assert any("docker" in b.lower() for b in pf_docker_down["blockers"])

    pf_docker_up = run_recipe_preflight(
        sbx_recipe,
        workdir=ws,
        shell_docker_image="python:3.12-slim",
        docker_available_fn=lambda: True,
    )
    assert pf_docker_up["ok"] is True

    # REST /api/recipes/{id}/preflight ucu da çalışmalı
    app, _ = _make_test_app(tmp_path / "web", allow_host_shell=False)
    client = TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token})
    r_pf = client.post("/api/recipes/r1/preflight", json={"params": {"target_file": "app.py"}})
    assert r_pf.status_code == 200
    assert r_pf.json()["ok"] is False  # r1 shell_sandbox istiyor ve kapalı


def test_deterministic_recipe_verify_and_auditor_hook_enforcement(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()

    # 1) Doğrudan run_recipe_verifications (file_exists, py_compile, pytest)
    (ws / "bad.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
    ok_bad, res_bad = run_recipe_verifications(
        ws,
        [
            {"kind": "file_exists", "path": "summary.txt"},
            {"kind": "py_compile", "path": "bad.py"},
        ],
    )
    assert ok_bad is False
    assert res_bad[0]["passed"] is False
    assert res_bad[1]["passed"] is False

    (ws / "summary.txt").write_text("özet hazır\n", encoding="utf-8")
    (ws / "good.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (ws / "test_good.py").write_text(
        "from good import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    ok_good, res_good = run_recipe_verifications(
        ws,
        [
            {"kind": "file_exists", "path": "summary.txt"},
            {"kind": "py_compile", "path": "good.py"},
            {"kind": "pytest", "path": "test_good.py"},
        ],
    )
    assert ok_good is True
    assert all(c["passed"] for c in res_good)

    # 2) AuditorHook: son complete_subtask çağrısında tarif verify başarısızsa silent_wrong üretmeli
    state = TaskState(task_id="c12_aud", goal="dosya üret")
    wm = WorkingMemory(state)
    wm.set_plan(["output.txt oluştur"])
    wm.complete(1, "yazıldı", ok=True)

    tracer = TracerHook(out_dir=tmp_path / "traces", run_id="c12_aud")
    ctx = RunContext(run_id="c12_aud", goal=state.goal, workdir=ws, step=3)
    hook = AuditorHook(
        Auditor(_PassAuditorLLM(), ToolRegistry()),
        wm,
        tracer=tracer,
        recipe_verify=[{"kind": "file_exists", "path": "output.txt"}],
    )

    # output.txt henüz yok -> Auditor LLM pass dese bile deterministik verify reddetmeli
    r_fail = hook.after_tool(
        ctx,
        ToolCall("complete_subtask", {"subtask_id": 1, "result": "yazıldı", "ok": True}),
        ToolResult(ok=True, output="alt görev 1 -> done"),
    )
    assert not r_fail.ok
    assert r_fail.error_type == "silent_wrong"
    assert state.plan[0].status == "open"

    # output.txt oluşturulunca tekrar doğrulama geçmeli ve recipe.verified loglanmalı
    (ws / "output.txt").write_text("tamam\n", encoding="utf-8")
    wm.complete(1, "yazıldı", ok=True)
    r_pass = hook.after_tool(
        ctx,
        ToolCall("complete_subtask", {"subtask_id": 1, "result": "yazıldı", "ok": True}),
        ToolResult(ok=True, output="alt görev 1 -> done"),
    )
    assert r_pass.ok
    trace_events = [
        json.loads(ln)
        for ln in tracer.path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    ver_events = [e for e in trace_events if e.get("event") == "recipe.verified"]
    assert len(ver_events) == 2
    assert ver_events[0]["passed"] is False
    assert ver_events[1]["passed"] is True
