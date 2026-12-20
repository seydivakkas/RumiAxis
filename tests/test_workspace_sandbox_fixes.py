from __future__ import annotations

from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from rumiaxis.core.fs_policy import FilesystemPolicy
from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall, ToolResult
from rumiaxis.core.loop import DEFAULT_SYSTEM
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.shell_sandbox import (
    DEFAULT_DOCKER_IMAGE,
    ShellSandboxExtension,
    resolve_docker_image,
)
from rumiaxis.frontends.server import create_app
from rumiaxis.hooks.recovery import RecoveryHook
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.recovery.classifier import ErrorType, classify_tool_result
from rumiaxis.state.schema import TaskState


class _DummyUI:
    def on_event(self, node):
        pass

    def confirm_action(self, call, risk):
        return True

    def escalate(self, summary):
        return "abort", ""


class _MockLLM:
    def chat(self, messages, tools=None) -> LLMResponse:
        return LLMResponse("Tamam.", [], 10, 5, 0.01)


def _make_cfg(tmp_path: Path) -> Path:
    cfg_dir = tmp_path / "configs"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    demo_ws = tmp_path / "demo_workspace"
    demo_ws.mkdir(parents=True, exist_ok=True)
    (demo_ws / "app.py").write_text("x = 1\n", encoding="utf-8")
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
            "allow_host_shell": False,
            "shell_docker_image": None,
        },
    }
    cfg_path = cfg_dir / "full.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return cfg_path


def test_policy_denied_never_appends_schema_hint(tmp_path: Path) -> None:
    reg = ToolRegistry()
    ctx = RunContext(run_id="r1", goal="test", workdir=tmp_path)
    sbx = ShellSandboxExtension(docker_image=None, allow_host_exec=False)
    for spec in sbx.tools(ctx):
        reg.add(spec)

    # 1) PermissionError -> error_type == policy_denied
    res = reg.call("run_shell", {"command": "echo hi"})
    assert not res.ok
    assert res.error_type == "policy_denied"
    assert classify_tool_result(res) == ErrorType.POLICY_DENIED

    wm = WorkingMemory(TaskState(task_id="r1", goal="test"))
    hook = RecoveryHook(reg, wm, _DummyUI())

    after_policy = hook.after_tool(ctx, ToolCall("run_shell", {"command": "echo hi"}), res)
    assert not after_policy.ok
    assert after_policy.error_type == "policy_denied"
    assert "Doğru şema" not in after_policy.error
    assert "Düzelterek tekrar dene" not in after_policy.error

    # 2) Gerçek şema hatasında "Doğru şema" ipucu eklenir
    res_schema = reg.call("run_shell", {})
    assert res_schema.error_type == "schema_error"
    after_schema = hook.after_tool(ctx, ToolCall("run_shell", {}), res_schema)
    assert "Doğru şema" in after_schema.error
    assert "Düzelterek tekrar dene" in after_schema.error

    # 3) Mantıksal runtime hatasında (örn. FileNotFoundError) şema dökümü yapılmaz
    logic_res = ToolResult(ok=False, error_type="tool_runtime_error", error="FileNotFoundError('x.txt')")
    after_logic = hook.after_tool(ctx, ToolCall("run_shell", {"command": "x"}), logic_res)
    assert "Doğru şema" not in after_logic.error


def test_list_dir_search_files_and_docker_auto_default(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("RumiAxis demo notu\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=123\n", encoding="utf-8")

    policy = FilesystemPolicy.for_workspace(tmp_path)
    ext = FsCoreExtension(policy=policy)
    ctx = RunContext(run_id="r2", goal="explore", workdir=tmp_path)
    reg = ToolRegistry()
    for spec in ext.tools(ctx):
        reg.add(spec)

    assert "list_dir" in reg.names()
    assert "search_files" in reg.names()

    dir_res = reg.call("list_dir", {"path": "", "max_depth": 2})
    assert dir_res.ok
    assert "src/calc.py" in dir_res.output
    assert ".env" not in dir_res.output

    search_res = reg.call("search_files", {"query": "return a + b", "glob": "*.py"})
    assert search_res.ok
    assert "src/calc.py" in search_res.output
    assert "SECRET" not in search_res.output

    # System prompt ve run_shell açıklaması dosya keşfini kabuktan ayırır
    assert "list_dir" in DEFAULT_SYSTEM and "search_files" in DEFAULT_SYSTEM

    # Docker auto-default ve /workspace mount
    assert resolve_docker_image("auto", docker_available_fn=lambda: True) == DEFAULT_DOCKER_IMAGE
    assert resolve_docker_image("auto", docker_available_fn=lambda: False) is None
    assert resolve_docker_image(None, docker_available_fn=lambda: True) is None

    sbx = ShellSandboxExtension(docker_image=DEFAULT_DOCKER_IMAGE)
    argv = sbx.build_docker_argv(tmp_path, "pytest -q", container_name="test_c")
    assert f"{tmp_path.resolve()}:/workspace:rw" in argv
    assert "-w" in argv and "/workspace" in argv
    assert "list_dir" in sbx.tools(ctx)[0].description


def test_workspace_api_select_security_and_persistence(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    project_b = tmp_path / "project_b"
    project_b.mkdir()
    (project_b / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()

    app = create_app(config_path=cfg, llm_factory=lambda _m: _MockLLM())
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        info = client.get("/api/workspace").json()
        assert info["label"] == "./workspace"
        assert any(p["label"] == "./demo_workspace" for p in info["presets"])

        # Path traversal engellenir (403)
        r_trav = client.post("/api/workspace/select", json={"path": "../disari"})
        assert r_trav.status_code == 403

        # Hassas klasör (.ssh) engellenir (403)
        r_ssh = client.post("/api/workspace/select", json={"path": str(ssh_dir)})
        assert r_ssh.status_code == 403

        # Kök dizin engellenir (403)
        r_root = client.post("/api/workspace/select", json={"path": str(tmp_path.anchor)})
        assert r_root.status_code == 403

        # Geçerli klasöre geçiş çalışır ve /api/files güncellenir
        r_ok = client.post("/api/workspace/select", json={"path": "./demo_workspace"})
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["label"] == "./demo_workspace"
        assert "app.py" in body["files"]
        assert "app.py" in client.get("/api/files").json()["files"]

        # Mutlak güvenli proje klasörüne geçiş
        r_abs = client.post("/api/workspace/select", json={"path": str(project_b)})
        assert r_abs.status_code == 200
        assert "hello.py" in r_abs.json()["files"]

        # Çalışan oturum varken workspace değiştirilemez (409)
        s = client.post("/api/sessions", json={}).json()
        sid = s["session"]["id"]
        app.state.manager.get_session(sid).running = True
        r_busy = client.post("/api/workspace/select", json={"path": "./workspace"})
        assert r_busy.status_code == 409
        app.state.manager.get_session(sid).running = False


def test_demo_workspace_and_ui_workspace_picker_exist() -> None:
    root = Path(__file__).resolve().parents[1]
    demo = root / "demo_workspace"
    for fname in (
        "app.py",
        "test_app.py",
        "policy.txt",
        "sales.csv",
        "refunds_p1.csv",
        "refunds_p2.csv",
        "pilot_sample.csv",
        "README.md",
    ):
        assert (demo / fname).is_file(), f"Eksik demo dosyası: {fname}"

    static_dir = root / "src" / "rumiaxis" / "web" / "static"
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    js = "\n".join(p.read_text(encoding="utf-8") for p in sorted(static_dir.rglob("*.js")))
    assert 'id="btn-workspace-picker"' in html
    assert 'id="workspace-popover"' in html
    assert "/api/workspace/select" in js
    assert "(mevcut değil)" in js
