from __future__ import annotations

from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.fs_policy import FilesystemPolicy, MountSpec
from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall
from rumiaxis.core.patcher import sha256_short
from rumiaxis.core.profiles import estimate_schema_tokens, get_profile
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.memory_fts import MemoryExtension
from rumiaxis.extensions.shell_sandbox import ShellSandboxExtension
from rumiaxis.frontends.server import create_app
from rumiaxis.hooks.working_memory import WorkingMemoryHook
from rumiaxis.memory.persistent import PersistentMemory
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.schema import TaskState


class _DummyLLM:
    def chat(self, messages, tools=None) -> LLMResponse:
        return LLMResponse("tamam", [], 10, 5, 0.01)


def test_apply_patch_edits_targeted_block_checks_hash_and_supports_undo(tmp_path: Path):
    ws = tmp_path / "workspace"
    desktop = tmp_path / "Desktop"
    ws.mkdir()
    desktop.mkdir()

    original = (
        "def greet(name: str) -> str:\n"
        "    prefix = 'Merhaba'\n"
        "    return f'{prefix}, {name}!'\n"
        "\n"
        "def footer() -> str:\n"
        "    return 'dokunulmayan-satir'\n"
    )
    (ws / "app.py").write_text(original, encoding="utf-8")
    (desktop / "readonly.txt").write_text("eski\n", encoding="utf-8")

    policy = FilesystemPolicy(
        workspace=ws,
        mounts=[MountSpec.create("desktop", desktop, mode="ro")],
    )
    state = TaskState(task_id="c9_patch", goal="yama testi")
    wm = WorkingMemory(state)
    wm_hook = WorkingMemoryHook(wm)
    ctx = RunContext(run_id="c9_patch", goal=state.goal, workdir=ws)
    wm_hook.on_run_start(ctx)

    reg = ToolRegistry()
    for spec in FsCoreExtension(policy=policy).tools(ctx):
        reg.add(spec)

    # 1) Yanlış hash ile yama reddedilmeli ve dosya bozulmamalı
    bad_hash = reg.call(
        "apply_patch",
        {
            "path": "app.py",
            "old_text": "    prefix = 'Merhaba'",
            "new_text": "    prefix = 'Selam'",
            "expected_sha256": "deadbeef1234",
        },
    )
    assert not bad_hash.ok
    assert "hash uyuşmazlığı" in bad_hash.error.lower()
    assert (ws / "app.py").read_text(encoding="utf-8") == original

    # 2) Eşleşmeyen bağlam reddedilmeli
    missing_ctx = reg.call(
        "apply_patch",
        {
            "path": "app.py",
            "old_text": "olmayan_satir_xyz",
            "new_text": "yeni",
        },
    )
    assert not missing_ctx.ok
    assert "bağlam bulunamadı" in missing_ctx.error.lower()

    # 3) Belirsiz (birden fazla geçen) bağlam reddedilmeli
    ambiguous = reg.call(
        "apply_patch",
        {
            "path": "app.py",
            "old_text": "return ",
            "new_text": "return  ",
        },
    )
    assert not ambiguous.ok
    assert "belirsiz bağlam" in ambiguous.error.lower()

    # 4) Salt-okunur mount üzerinde apply_patch reddedilmeli
    ro_patch = reg.call(
        "apply_patch",
        {"path": "@desktop/readonly.txt", "old_text": "eski", "new_text": "yeni"},
    )
    assert not ro_patch.ok
    assert "salt okunur" in ro_patch.error.lower()

    # 5) Doğru hash + benzersiz bağlam ile yama başarılı olmalı, kalan satırlar korunmalı
    good_hash = sha256_short(original)
    ok_res = reg.call(
        "apply_patch",
        {
            "path": "app.py",
            "old_text": "    prefix = 'Merhaba'",
            "new_text": "    prefix = 'Selam'",
            "expected_sha256": good_hash,
        },
    )
    assert ok_res.ok
    assert good_hash in ok_res.output
    patched_text = (ws / "app.py").read_text(encoding="utf-8")
    assert "prefix = 'Selam'" in patched_text
    assert "dokunulmayan-satir" in patched_text

    # WorkingMemoryHook artifact'i güncel içerikle yenilemeli
    wm_hook.after_tool(ctx, ToolCall("apply_patch", {"path": "app.py"}), ok_res)
    art = wm.artifacts.get_by_path("app.py")
    assert art is not None
    assert "prefix = 'Selam'" in art.content

    # undo_last_run yama öncesi yedeği birebir geri yüklemeli
    undo_res = reg.call("undo_last_run", {})
    assert undo_res.ok
    assert (ws / "app.py").read_text(encoding="utf-8") == original


def test_capability_profiles_restrict_tools_and_reduce_schema_tokens(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()

    def _build_for_profile(profile_name: str) -> tuple[ToolRegistry, ExtensionManager]:
        ctx = RunContext(run_id=f"c9_{profile_name}", goal="profil testi", workdir=ws)
        reg = ToolRegistry()
        prof = get_profile(profile_name)
        mgr = ExtensionManager(ctx, reg, profile=prof)
        wm = WorkingMemory(TaskState(task_id=ctx.run_id, goal=ctx.goal))
        pm = PersistentMemory(":memory:")
        mgr.register(FsCoreExtension())
        mgr.register(MemoryExtension(wm, pm))
        mgr.register(ShellSandboxExtension(docker_image="alpine:3.20"))
        for ext_name in prof.default_extensions:
            if not mgr.is_active(ext_name):
                mgr.activate(ext_name)
        mgr.install_loader_tool()
        return reg, mgr

    ro_reg, ro_mgr = _build_for_profile("research-readonly")
    org_reg, _ = _build_for_profile("file-organizer")
    coder_reg, _ = _build_for_profile("sandbox-coder")
    full_reg, full_mgr = _build_for_profile("full")
    full_mgr.activate("shell_sandbox")

    # research-readonly: sadece okuma + arama + hesaplama + recall; yazma/silme/kabuk yok
    ro_names = set(ro_reg.names())
    assert {"read_file", "read_lines", "search_in_file", "list_files", "calculator", "recall"}.issubset(ro_names)
    assert "remember" not in ro_names
    assert "write_file" not in ro_names
    assert "apply_patch" not in ro_names
    assert "delete_file" not in ro_names
    assert "run_shell" not in ro_names
    assert "research-readonly" in ro_mgr.system_prompt_block()

    # file-organizer: dosya düzenleme/yama/soft-delete açık, kabuk kapalı
    org_names = set(org_reg.names())
    assert {"apply_patch", "write_file", "delete_file", "undo_last_run"}.issubset(org_names)
    assert "run_shell" not in org_names

    # sandbox-coder: yama + kabuk açık, yıkıcı delete_file kapalı
    coder_names = set(coder_reg.names())
    assert {"apply_patch", "write_file", "run_shell", "undo_last_run"}.issubset(coder_names)
    assert "delete_file" not in coder_names

    # Token maliyeti: daraltılmış research-readonly şema yükü tam profile göre belirgin şekilde düşük olmalı
    assert estimate_schema_tokens(ro_reg) < estimate_schema_tokens(full_reg)


def test_web_api_lists_profiles_and_creates_profiled_session(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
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
    app = create_app(config_path=cfg_path, llm_factory=lambda _m: _DummyLLM())
    client = TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token})

    res = client.get("/api/profiles").json()
    names = {p["name"] for p in res["profiles"]}
    assert {"research-readonly", "file-organizer", "sandbox-coder", "full"}.issubset(names)

    sess = client.post(
        "/api/sessions",
        json={"perm": "smart", "profile": "research-readonly"},
    ).json()
    assert sess["session"]["profile"] == "research-readonly"
