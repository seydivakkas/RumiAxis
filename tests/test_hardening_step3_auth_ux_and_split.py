from __future__ import annotations

from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from rumiaxis.frontends.server import create_app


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
    p = tmp_path / "configs" / "s3.yaml"
    p.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return p


def test_sessions_py_split_and_dead_ablation_constant_removed() -> None:
    web_dir = Path(__file__).resolve().parents[1] / "src" / "rumiaxis" / "web"
    assert (web_dir / "hooks_web.py").is_file()
    assert (web_dir / "snapshot_builder.py").is_file()
    sess_txt = (web_dir / "sessions.py").read_text(encoding="utf-8")
    assert len(sess_txt.splitlines()) < 700, f"sessions.py hâlâ çok büyük: {len(sess_txt.splitlines())}"
    assert "ABLATION_COMPONENTS" not in sess_txt


def test_health_endpoint_unauth_safe_probe_vs_authenticated_details(tmp_path: Path) -> None:
    app = create_app(config_path=_make_cfg(tmp_path))
    with TestClient(app) as client:
        # Tokensız /api/health monitoring için 200 döner ama workspace_path/model sızdırmaz
        r_pub = client.get("/api/health")
        assert r_pub.status_code == 200
        body = r_pub.json()
        assert body == {"ok": True, "auth_required": True}
        assert "workspace_path" not in body

        # Tokenlı /api/health tam ayrıntı döner
        r_auth = client.get("/api/health", headers={"X-RumiAxis-Token": app.state.auth_token})
        assert r_auth.status_code == 200
        full = r_auth.json()
        assert full["ok"] is True
        assert "workspace_path" in full
        assert "model" in full

        # Diğer /api/* uçları hâlâ kesin 401 dönmeli
        assert client.get("/api/sessions").status_code == 401


def test_frontend_401_and_4401_token_refresh_and_no_blind_ws_polling() -> None:
    static_dir = Path(__file__).resolve().parents[1] / "src" / "rumiaxis" / "web" / "static"
    api_js = (static_dir / "js" / "api.js").read_text(encoding="utf-8")
    ws_js = (static_dir / "js" / "ws.js").read_text(encoding="utf-8")
    state_js = (static_dir / "js" / "state.js").read_text(encoding="utf-8")
    app_js = (static_dir / "app.js").read_text(encoding="utf-8")

    assert "refreshAuthToken" in api_js
    assert "resp.status === 401" in api_js
    assert "ev.code === 4401" in ws_js
    assert "refreshAuthToken" in ws_js
    assert "uiState.authExpired" in state_js
    assert "!isWSOpen()" in app_js
