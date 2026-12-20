from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from rumiaxis.core.interfaces import RunContext
from rumiaxis.extensions.shell_sandbox import ShellSandboxExtension, analyze_shell_command
from rumiaxis.frontends.server import create_app, is_allowed_host, is_allowed_origin


def _make_cfg(tmp_path: Path) -> Path:
    cfg = {
        "model": {"name": "mock-model", "host": "http://127.0.0.1:11434"},
        "storage": {
            "db_path": str(tmp_path / "rumiaxis.db"),
            "traces_dir": str(tmp_path / "traces"),
        },
        "web": {
            "workspace_dir": str(tmp_path / "ws"),
            "state_dir": str(tmp_path / "state"),
            "trigger_poll_interval_s": 0,
        },
    }
    (tmp_path / "configs").mkdir(parents=True, exist_ok=True)
    p = tmp_path / "configs" / "sec.yaml"
    p.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return p


def test_origin_and_host_allowlist_helpers() -> None:
    assert is_allowed_host("127.0.0.1:8765")
    assert is_allowed_host("localhost:8765")
    assert is_allowed_host("[::1]:8765")
    assert not is_allowed_host("evil.example:8765")
    assert not is_allowed_host("127.0.0.1.evil.example:8765")

    assert is_allowed_origin("http://127.0.0.1:8765")
    assert is_allowed_origin("http://localhost:8765")
    assert is_allowed_origin("https://[::1]:8765")
    assert not is_allowed_origin("https://evil.example")
    assert not is_allowed_origin("http://127.0.0.1.evil.example")
    assert not is_allowed_origin("null")
    assert not is_allowed_origin("file:///tmp/evil.html")


def test_missing_or_wrong_token_rejected_with_401_and_index_issues_cookie_and_meta(
    tmp_path: Path,
) -> None:
    app = create_app(config_path=_make_cfg(tmp_path))
    with TestClient(app) as client:
        # Token'sız API isteği -> 401
        r_no_tok = client.get("/api/sessions")
        assert r_no_tok.status_code == 401

        # Yanlış token -> 401
        r_bad_tok = client.get("/api/sessions", headers={"X-RumiAxis-Token": "wrong-token"})
        assert r_bad_tok.status_code == 401

        # GET / aynı origin HTML içinde meta token + HttpOnly SameSite=Strict çerez vermeli
        r_idx = client.get("/")
        assert r_idx.status_code == 200
        m = re.search(r'<meta\s+name="rumiaxis-token"\s+content="([^"]+)"', r_idx.text)
        assert m is not None
        meta_token = m.group(1)
        assert meta_token == app.state.auth_token
        set_cookie = r_idx.headers.get("set-cookie", "").lower()
        assert "rumiaxis_token=" in set_cookie
        assert "samesite=strict" in set_cookie
        assert "httponly" in set_cookie

        # Çerez alındıktan sonra aynı istemci API'ye erişebilir
        r_ok = client.get("/api/sessions")
        assert r_ok.status_code == 200


def test_cross_origin_http_and_cswsh_websocket_rejected(tmp_path: Path) -> None:
    app = create_app(config_path=_make_cfg(tmp_path))
    tok = app.state.auth_token
    with TestClient(app) as client:
        # Geçerli token ile oturum aç
        sid = client.post(
            "/api/sessions",
            json={"model": "m1"},
            headers={"X-RumiAxis-Token": tok},
        ).json()["session"]["id"]

        # Kötü niyetli Origin ile HTTP API -> 403
        r_evil_origin = client.get(
            "/api/sessions",
            headers={"X-RumiAxis-Token": tok, "Origin": "https://evil.example"},
        )
        assert r_evil_origin.status_code == 403

        # Kötü Host başlığı (DNS rebinding) -> 403
        r_evil_host = client.get(
            "/api/sessions",
            headers={"X-RumiAxis-Token": tok, "Host": "evil.example:8765"},
        )
        assert r_evil_host.status_code == 403

        # Kötü niyetli Origin ile WebSocket (CSWSH) -> reddedilmeli (4403)
        with pytest.raises(WebSocketDisconnect) as exc_origin:
            with client.websocket_connect(
                f"/ws/{sid}?token={tok}",
                headers={"Origin": "https://attacker.evil"},
            ):
                pass
        assert exc_origin.value.code == 4403

        # Token'sız WebSocket -> reddedilmeli (4401)
        with pytest.raises(WebSocketDisconnect) as exc_notok:
            with client.websocket_connect(
                f"/ws/{sid}",
                headers={"Origin": "http://127.0.0.1:8765"},
            ):
                pass
        assert exc_notok.value.code == 4401

        # Geçerli localhost Origin + geçerli token -> kabul edilip ilk snapshot gelmeli
        with client.websocket_connect(
            f"/ws/{sid}?token={tok}",
            headers={"Origin": "http://127.0.0.1:8765"},
        ) as ws:
            first = ws.receive_json()
            assert first["type"] == "snapshot"
            assert first["data"]["session"]["id"] == sid


def test_shell_sandbox_structural_bypass_detection_and_docker_off_risk(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)

    # Boşluk / ayrı bayrak / kök dizin bypass varyasyonları her modda engellenmeli
    for cmd in (
        "rm  -rf  /",
        "rm -r -f /",
        "rm --recursive --force /*",
        "rm -rf ~",
        "mkfs.ext4 /dev/sda1",
        "dd if=/dev/zero of=/dev/sda",
        ":() { :|:& };:",
    ):
        res = analyze_shell_command(cmd, workdir=ws, docker_isolated=True)
        assert not res.allowed, f"Engellenmesi gereken komut geçti: {cmd}"

    # Docker kapalıyken (host mode) satır içi yorumlayıcılar, subshell ve path escape engellenmeli
    for cmd in (
        'python -c "import shutil; shutil.rmtree(\'/\')"',
        'python3 -c "print(1)"',
        'bash -c "rm -rf ."',
        "powershell -Command Get-ChildItem",
        "echo $(whoami)",
        "cat ../../etc/passwd",
        "cat ~/.ssh/id_rsa",
        "cat .env",
    ):
        res = analyze_shell_command(cmd, workdir=ws, docker_isolated=False)
        assert not res.allowed, f"Host modunda engellenmesi gereken komut geçti: {cmd}"

    # Docker kapalıyken run_shell risk seviyesi 'destructive' olmalı (bypass'sız insan onayı)
    ctx = RunContext(run_id="r1", goal="", workdir=ws)
    ext_no_docker = ShellSandboxExtension(docker_image=None, allow_host_exec=True)
    spec_no_docker = ext_no_docker.tools(ctx)[0]
    assert spec_no_docker.risk == "destructive"

    with pytest.raises(PermissionError):
        spec_no_docker.fn(command="rm  -rf  /")
    with pytest.raises(PermissionError):
        spec_no_docker.fn(command='python -c "print(123)"')

    # Docker açıkken risk 'exec_or_external' olur
    ext_docker = ShellSandboxExtension(docker_image="python:3.12-slim", allow_host_exec=False)
    spec_docker = ext_docker.tools(ctx)[0]
    assert spec_docker.risk == "exec_or_external"
