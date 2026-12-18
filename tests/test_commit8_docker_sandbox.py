from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from rumiaxis.core.fs_policy import FilesystemPolicy, MountSpec
from rumiaxis.core.interfaces import RunContext
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.extensions.shell_sandbox import (
    ShellSandboxExtension,
    redact_sensitive_output,
)
from rumiaxis.hooks.tracer import TracerHook


def test_docker_sandbox_argv_enforces_hardening_and_readonly_mounts(tmp_path: Path):
    ws = tmp_path / "workspace"
    desktop = tmp_path / "Desktop"
    ws.mkdir()
    desktop.mkdir()

    policy = FilesystemPolicy(
        workspace=ws,
        mounts=[MountSpec.create("desktop", desktop, mode="ro")],
    )
    ctx = RunContext(run_id="c8_argv", goal="docker flags", workdir=ws)
    ctx.metadata["fs_policy"] = policy

    ext = ShellSandboxExtension(
        docker_image="python:3.12-slim",
        timeout_s=15,
        cpus="0.5",
        memory="128m",
        pids_limit=32,
        tmpfs_size="32m",
    )
    assert ext.execution_mode == "docker_sandbox"
    ro_mounts = ext._effective_ro_mounts(ctx)
    assert len(ro_mounts) == 1
    assert ro_mounts[0].name == "desktop"
    assert ro_mounts[0].mode == "ro"

    argv = ext.build_docker_argv(
        ws,
        "python -c 'print(123)'",
        container_name="rumiaxis_sbx_test",
        ro_mounts=ro_mounts,
    )
    assert argv[:4] == ["docker", "run", "--rm", "--name"]
    assert "--network=none" in argv
    assert "--read-only" in argv
    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges" in argv
    assert "--cpus=0.5" in argv
    assert "--memory=128m" in argv
    assert "--memory-swap=128m" in argv
    assert "--pids-limit=32" in argv
    assert "/tmp:rw,noexec,nosuid,size=32m" in argv
    assert f"{ws.resolve()}:/workspace:rw" in argv
    assert f"{desktop.resolve()}:/mounts/desktop:ro" in argv


def test_docker_sandbox_redacts_secrets_and_emits_telemetry_without_raw_output(
    tmp_path: Path, monkeypatch
):
    ws = tmp_path / "workspace"
    desktop = tmp_path / "Desktop"
    ws.mkdir()
    desktop.mkdir()

    secret_sk = "sk-proj1234567890abcdef123456"
    secret_env = "MY_API_KEY=super_secret_val_999"
    secret_bearer = "Bearer eyJhbGciOiJIUzI1NiJ9.abcdef"

    captured_calls: list[list[str]] = []

    def _fake_run(argv, **kwargs):
        captured_calls.append(list(argv))
        return SimpleNamespace(
            returncode=0,
            stdout=f"ok line\n{secret_sk}\n{secret_env}\n",
            stderr=f"warn {secret_bearer}\n",
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)

    emitted: list[dict] = []
    tracer = TracerHook(
        out_dir=tmp_path / "traces",
        run_id="c8_sec",
        on_emit=emitted.append,
    )
    ctx = RunContext(run_id="c8_sec", goal="sandbox run", workdir=ws, step=3)
    tracer.on_run_start(ctx)
    ctx.metadata["fs_policy"] = FilesystemPolicy(
        workspace=ws,
        mounts=[MountSpec.create("desktop", desktop, mode="ro")],
    )

    ext = ShellSandboxExtension(docker_image="alpine:3.20", cpus="1.0", memory="256m")
    reg = ToolRegistry()
    for spec in ext.tools(ctx):
        reg.add(spec)

    res = reg.call("run_shell", {"command": "echo test"})
    assert res.ok
    assert "[exit=0]" in res.output
    # Araç çıktısındaki tüm gizli anahtarlar maskelenmiş olmalı
    assert secret_sk not in res.output
    assert "super_secret_val_999" not in res.output
    assert "eyJhbGciOiJIUzI1NiJ9" not in res.output
    assert "[REDACTED]" in res.output

    # Telemetri JSONL içinde sandbox.completed olmalı ve ham stdout/stderr/sır sızmamalı
    raw_trace = tracer.path.read_text(encoding="utf-8")
    recs = [json.loads(ln) for ln in raw_trace.splitlines() if ln.strip()]
    sbx_recs = [r for r in recs if r.get("event") == "sandbox.completed"]
    assert len(sbx_recs) == 1
    sbx = sbx_recs[0]
    assert sbx["mode"] == "docker_sandbox"
    assert sbx["exit_code"] == 0
    assert sbx["timed_out"] is False
    assert sbx["network"] == "none"
    assert sbx["read_only_rootfs"] is True
    assert sbx["ro_mounts_count"] == 1
    assert sbx["cpu_limit"] == "1.0"
    assert sbx["memory_limit"] == "256m"
    assert sbx["redacted_secrets"] >= 3
    assert sbx["stdout_bytes"] > 0
    assert sbx["stderr_bytes"] > 0

    assert secret_sk not in raw_trace
    assert "super_secret_val_999" not in raw_trace
    assert "ok line" not in raw_trace
    assert [r["seq"] for r in emitted if r["event"] == "sandbox.completed"] == [sbx["seq"]]


def test_docker_sandbox_timeout_kills_ephemeral_container_and_logs(
    tmp_path: Path, monkeypatch
):
    ws = tmp_path / "workspace"
    ws.mkdir()

    rm_calls: list[list[str]] = []

    def _fake_run(argv, **kwargs):
        if argv[:2] == ["docker", "rm"]:
            rm_calls.append(list(argv))
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise subprocess.TimeoutExpired(cmd=argv, timeout=1)

    monkeypatch.setattr(subprocess, "run", _fake_run)

    tracer = TracerHook(out_dir=tmp_path / "traces", run_id="c8_timeout")
    ctx = RunContext(run_id="c8_timeout", goal="timeout", workdir=ws, step=2)
    tracer.on_run_start(ctx)

    ext = ShellSandboxExtension(docker_image="alpine:3.20", timeout_s=1)
    reg = ToolRegistry()
    for spec in ext.tools(ctx):
        reg.add(spec)

    res = reg.call("run_shell", {"command": "sleep 60"})
    assert not res.ok
    assert "zaman aşımı" in res.error.lower()
    # Timeout sonrası konteynerin docker rm -f ile temizlendiğini doğrula
    assert len(rm_calls) == 1
    assert rm_calls[0][:3] == ["docker", "rm", "-f"]
    assert rm_calls[0][3].startswith("rumiaxis_sbx_")

    recs = [json.loads(ln) for ln in tracer.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    sbx = [r for r in recs if r.get("event") == "sandbox.completed"][0]
    assert sbx["timed_out"] is True
    assert sbx["exit_code"] == -1


def test_redact_helper_and_live_panel_sandbox_telemetry():
    cleaned, n = redact_sensitive_output(
        "normal\nTOKEN=abc12345\n-----BEGIN RSA PRIVATE KEY-----\nSECRET\n-----END RSA PRIVATE KEY-----"
    )
    assert n >= 2
    assert "abc12345" not in cleaned
    assert "SECRET" not in cleaned

    js_path = Path(__file__).resolve().parents[1] / "src/rumiaxis/web/static/live-run-panel.js"
    node_script = f"""
const assert = require('assert');
const {{ LiveRunPanelStore }} = require({json.dumps(str(js_path))});
const store = new LiveRunPanelStore('s1');
store.ingestTelemetry({{
  event: 'sandbox.completed', run_id: 's1', seq: 5, step: 2, ts: 200,
  mode: 'docker_sandbox', docker_image: 'python:3.12-slim',
  exit_code: 0, duration_ms: 420, timed_out: false,
  cpu_limit: '1.0', memory_limit: '256m', pids_limit: 64,
  network: 'none', read_only_rootfs: true, ro_mounts_count: 1,
  stdout_bytes: 120, stderr_bytes: 0, redacted_secrets: 1
}});
assert.ok(store.lastSandbox);
assert.strictEqual(store.lastSandbox.mode, 'docker_sandbox');
assert.strictEqual(store.lastSandbox.exit_code, 0);
assert.strictEqual(store.lastSandbox.redacted_secrets, 1);
assert.strictEqual(store.items[0].tone, 'emerald');
console.log('NODE_C8_OK');
"""
    proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True)
    assert "NODE_C8_OK" in proc.stdout
