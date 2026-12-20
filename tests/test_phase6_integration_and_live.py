from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from rumiaxis.core.interfaces import LLMResponse, ToolCall
from rumiaxis.frontends.server import create_app


class _EndToEndScriptedLLM:
    def __init__(self) -> None:
        self.calls = 0

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        role: str = "agent",
    ) -> LLMResponse:
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                content="Yüklenen dosyayı okuyorum.",
                tool_calls=[ToolCall(name="read_file", arguments={"path": "note.txt"})],
                prompt_tokens=120,
                completion_tokens=24,
            )
        if self.calls == 2:
            return LLMResponse(
                content="Geçici dosyayı silmek için onay istiyorum.",
                tool_calls=[ToolCall(name="delete_file", arguments={"path": "temp.tmp"})],
                prompt_tokens=180,
                completion_tokens=20,
            )
        return LLMResponse(
            content="note.txt okundu (kod=RUMIAXIS-42) ve temp.tmp onayla geri dönüşüme taşındı.",
            tool_calls=[],
            prompt_tokens=210,
            completion_tokens=30,
        )


def _make_cfg(tmp_path: Path, model_name: str = "qwen3.5:4b") -> Path:
    cfg = {
        "model": {
            "name": model_name,
            "host": "http://127.0.0.1:11434",
            "num_ctx": 8192,
            "temperature": 0.1,
            "timeout": 90,
            "think": False,
        },
        "loop": {"max_steps": 6},
        "auditor": {"deterministic_only": True, "max_audits_per_run": 1},
        "storage": {
            "db_path": str(tmp_path / "rumiaxis.db"),
            "traces_dir": str(tmp_path / "traces"),
        },
        "web": {
            "workspace_dir": str(tmp_path / "ws"),
            "state_dir": str(tmp_path / "state"),
            "approval_timeout_s": 10.0,
            "trigger_poll_interval_s": 0,
        },
    }
    (tmp_path / "configs").mkdir(parents=True, exist_ok=True)
    p = tmp_path / "configs" / "e2e.yaml"
    p.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return p


def _wait_for(predicate, timeout_s: float = 15.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_full_http_websocket_lifecycle_with_cookie_auth_upload_approval_undo_and_replay(
    tmp_path: Path,
) -> None:
    """Gerçek tarayıcı akışı: GET / (token+cookie) -> oturum -> upload -> WS -> onay -> undo -> replay."""
    cfg_path = _make_cfg(tmp_path, model_name="scripted-e2e")
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "temp.tmp").write_text("gecici", encoding="utf-8")

    app = create_app(config_path=cfg_path, llm_factory=lambda _m: _EndToEndScriptedLLM())
    with TestClient(app) as client:
        # 1) Tarayıcı gibi ana sayfayı aç -> meta token + HttpOnly SameSite=Strict çerez al
        r_home = client.get("/")
        assert r_home.status_code == 200
        m = re.search(r'<meta\s+name="rumiaxis-token"\s+content="([^"]+)"', r_home.text)
        assert m is not None
        token = m.group(1)
        hdrs = {"X-RumiAxis-Token": token, "Origin": "http://127.0.0.1:8765"}

        # 2) Oturum oluştur + dosya yükle
        created = client.post("/api/sessions", json={"model": "scripted-e2e", "perm": "smart"}, headers=hdrs)
        assert created.status_code == 200
        sid = created.json()["session"]["id"]

        up = client.post(
            f"/api/files/upload?session_id={sid}",
            files={"files": ("note.txt", b"gizli_kod=RUMIAXIS-42\n", "text/plain")},
            headers=hdrs,
        )
        assert up.status_code == 200
        assert "note.txt" in up.json()["uploaded"]

        # 3) WebSocket üzerinden bağlan, görev gönder ve onay akışını WS üstünden çöz
        with client.websocket_connect(
            f"/ws/{sid}?token={token}",
            headers={"Origin": "http://127.0.0.1:8765"},
        ) as ws:
            init_msg = ws.receive_json()
            assert init_msg["type"] == "snapshot"

            ws.send_json({"type": "message", "text": "note.txt oku ve temp.tmp sil"})

            # Onay kartı gelene kadar WS olaylarını topla
            seen_telemetry = []
            approval_req_id = None
            for _ in range(40):
                msg = ws.receive_json()
                if msg.get("type") == "telemetry":
                    seen_telemetry.append(msg["data"])
                elif msg.get("type") == "approval_required":
                    approval_req_id = msg["data"]["request_id"]
                    break
                elif msg.get("type") == "snapshot":
                    pa = (msg.get("data") or {}).get("pending_approval")
                    if pa:
                        approval_req_id = pa["request_id"]
                        break
                    sess_data = (msg.get("data") or {}).get("session") or {}
                    if sess_data.get("status") in ("hata", "tamam") and not sess_data.get("running"):
                        break

            assert approval_req_id is not None, "WS üzerinden onay talebi alınamadı"
            ws.send_json({"type": "approval", "request_id": approval_req_id, "decision": "approve_once"})

            # Görev bitene kadar WS üzerinden snapshot bekle (WS açıkken aynı TestClient'tan HTTP GET yapma)
            ws_done = False
            for _ in range(40):
                msg = ws.receive_json()
                if msg.get("type") == "snapshot":
                    s = (msg.get("data") or {}).get("session") or {}
                    if not s.get("running") and s.get("status") == "tamam":
                        ws_done = True
                        break
            assert ws_done, "WS üzerinden tamamlanma snapshot'ı alınamadı"

        # 4) temp.tmp soft-delete (.agent_trash) ile taşınmış olmalı -> undo geri getirmeli
        assert not (ws_dir / "temp.tmp").exists()
        undo_res = client.post(f"/api/sessions/{sid}/undo", headers=hdrs)
        assert undo_res.status_code == 200
        assert undo_res.json()["ok"] is True
        assert (ws_dir / "temp.tmp").exists()

        # 5) Checkpoints ve deterministik replay (0 LLM çağrısı) çalışmalı
        cp = client.get(f"/api/sessions/{sid}/checkpoints", headers=hdrs)
        assert cp.status_code == 200
        assert len(cp.json()["steps"]) >= 1

        rep = client.get(f"/api/sessions/{sid}/replay", headers=hdrs)
        assert rep.status_code == 200
        assert len(rep.json()["timeline"]) >= 1


def _ollama_has_model(model_name: str, host: str = "http://127.0.0.1:11434") -> bool:
    try:
        r = httpx.get(f"{host}/api/tags", timeout=2.0)
        if r.status_code != 200:
            return False
        models = [str(m.get("name", "")) for m in (r.json().get("models") or [])]
        return any(m == model_name or m.startswith(model_name + ":") for m in models)
    except Exception:
        return False


@pytest.mark.live_llm
def test_live_ollama_qwen_reads_workspace_file_end_to_end(tmp_path: Path) -> None:
    """Gerçek yerel Ollama qwen3.5:4b ile uçtan uca HTTP API + telemetri doğrulaması."""
    model_name = "qwen3.5:4b"
    if not _ollama_has_model(model_name):
        pytest.skip(f"Yerel Ollama veya {model_name} erişilebilir değil; canlı LLM testi atlandı.")

    cfg_path = _make_cfg(tmp_path, model_name=model_name)
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "code.txt").write_text("DOGRULAMA_KODU=RUMI-7391\n", encoding="utf-8")

    app = create_app(config_path=cfg_path)
    with TestClient(app) as client:
        hdrs = {"X-RumiAxis-Token": app.state.auth_token, "Origin": "http://127.0.0.1:8765"}
        sid = client.post(
            "/api/sessions",
            json={"model": model_name, "perm": "smart", "profile": "research-readonly"},
            headers=hdrs,
        ).json()["session"]["id"]

        r = client.post(
            f"/api/sessions/{sid}/messages",
            json={"text": "Workspace'teki code.txt dosyasını read_file ile oku ve içindeki DOGRULAMA_KODU değerini tek satırda yaz."},
            headers=hdrs,
        )
        assert r.status_code == 200

        finished = _wait_for(
            lambda: not client.get(f"/api/sessions/{sid}", headers=hdrs).json()["session"]["running"],
            timeout_s=60.0,
        )
        assert finished, "Yerel qwen3.5:4b 60 sn içinde tamamlanamadı"

        snap = client.get(f"/api/sessions/{sid}", headers=hdrs).json()
        assert snap["session"]["status"] == "tamam", f"Beklenmeyen durum: {snap['session']['status']}"
        assistant_texts = " ".join(
            str(f.get("text") or "") for f in snap["feed"] if f.get("type") == "assistant"
        )
        assert "RUMI-7391" in assistant_texts, f"Model doğru kodu okuyamadı: {assistant_texts}"
        llm_events = [e for e in snap["telemetry"] if e.get("event") == "llm.completed"]
        assert llm_events, "Gerçek llm.completed telemetrisi üretilmedi"
        assert llm_events[-1].get("prompt_tokens", 0) > 0
