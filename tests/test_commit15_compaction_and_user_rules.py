from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall, ToolResult
from rumiaxis.frontends.server import create_app
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.hooks.working_memory import WorkingMemoryHook, _estimate_messages_tokens
from rumiaxis.memory.persistent import PersistentMemory, sanitize_user_rule
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.schema import TaskState


class _DummyLLM:
    def chat(self, messages, tools=None) -> LLMResponse:
        return LLMResponse("tamam", [], 10, 5, 0.01)


def test_context_compaction_reduces_tokens_while_pinning_rules_and_artifacts(tmp_path: Path):
    state = TaskState(task_id="c15_cmp", goal="uzun analiz")
    wm = WorkingMemory(state)
    wm.set_plan(["Veriyi oku", "Tabloyu doğrula", "Raporu yaz"])
    wm.complete(1, "sales.csv okundu", ok=True)
    wm.complete(2, "3 satır doğrulandı", ok=True)

    tracer = TracerHook(out_dir=tmp_path / "traces", run_id="c15_cmp")
    ctx = RunContext(run_id="c15_cmp", goal=state.goal, workdir=tmp_path, step=8)
    hook = WorkingMemoryHook(
        wm,
        keep_last_turns=4,
        compact_threshold_tokens=400,  # Test için düşük eşik
        compact_keep_turns=1,
        user_rules_provider=lambda: ["Yanıtları daima Türkçe ve kısa yaz", "Asla onay olmadan dosya silme"],
        tracer=tracer,
    )
    hook.on_run_start(ctx)

    # Yapısal CSV artifact'i oluştur -> sıkıştırmada asla kaybolmamalı
    hook.after_tool(
        ctx,
        ToolCall("read_file", {"path": "sales.csv"}),
        ToolResult(ok=True, output="id,amt\n1,100\n2,200\n3,300\n"),
    )

    # Uzun eski turlar oluştur (> 400 token)
    long_msgs = [{"role": "system", "content": "Sistem"}]
    for i in range(4):
        long_msgs.append({"role": "user", "content": f"tur {i} " + ("uzun metin " * 40)})
        long_msgs.append(
            {
                "role": "assistant",
                "content": f"yanıt {i}",
                "tool_calls": [{"function": {"name": "read_file", "arguments": {"path": "x.txt"}}}],
            }
        )
        long_msgs.append({"role": "tool", "tool_name": "read_file", "content": "veri " * 300})

    before_est = _estimate_messages_tokens(long_msgs)
    compacted = hook.before_llm(ctx, long_msgs)
    after_est = _estimate_messages_tokens(compacted)

    assert hook.compaction_count == 1
    assert after_est < before_est
    sys_text = compacted[0]["content"]
    # Sabit kullanıcı kuralları, sıkıştırılmış HTN özeti ve art_001 korunmuş olmalı
    assert "KULLANICI KURALLARI (sabit):" in sys_text
    assert "Yanıtları daima Türkçe ve kısa yaz" in sys_text
    assert "SIKIŞTIRILMIŞ GEÇMİŞ" in sys_text
    assert "Veriyi oku" in sys_text
    assert "art_001" in sys_text

    events = [json.loads(ln) for ln in tracer.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    c_evs = [e for e in events if e.get("event") == "context.compacted"]
    assert len(c_evs) == 1
    assert c_evs[0]["after_tokens"] < c_evs[0]["before_tokens"]
    assert c_evs[0]["artifact_count"] == 1
    assert c_evs[0]["pinned_rules_count"] == 2


def test_user_rules_reject_raw_file_dumps_and_secrets():
    with pytest.raises(ValueError, match="ham dosya"):
        sanitize_user_rule("satir1\nsatir2\nsatir3\nsatir4")
    with pytest.raises(ValueError, match="240"):
        sanitize_user_rule("a" * 250)
    with pytest.raises(ValueError, match="gizli anahtar"):
        sanitize_user_rule("Her zaman API_KEY=secret_123456 kullan")
    assert sanitize_user_rule("  Kodlarda type hint kullan  ") == "Kodlarda type hint kullan"


def test_web_memory_rules_crud_endpoints_and_fts_sync(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    (tmp_path / "configs").mkdir(parents=True, exist_ok=True)
    cfg = {
        "model": {"name": "mock", "host": "http://localhost:11434", "num_ctx": 8192},
        "loop": {"max_steps": 10},
        "web": {
            "workspace_dir": str(ws),
            "state_dir": str(tmp_path / "state"),
            "approval_timeout_s": 5,
            "allow_host_shell": False,
        },
        "auditor": {"enabled": False},
        "mcp_servers": [],
    }
    cfg_path = tmp_path / "configs" / "full.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    app = create_app(config_path=cfg_path, llm_factory=lambda _m: _DummyLLM())
    client = TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token})

    # Ekle
    r_add = client.post("/api/memory/rules", json={"text": "Özetleri madde madde yaz"})
    assert r_add.status_code == 200
    rid = r_add.json()["rule"]["id"]

    # Ham dosya dökümü / sır reddedilmeli (400)
    r_bad = client.post("/api/memory/rules", json={"text": "TOKEN=super_secret_999"})
    assert r_bad.status_code == 400

    # Listele & FTS5 aramasında bul
    assert len(client.get("/api/memory/rules").json()["rules"]) == 1
    pm = PersistentMemory(app.state.manager.db_path)
    try:
        assert any("madde madde" in hit for hit in pm.search("madde"))
    finally:
        pm.close()

    # Güncelle
    r_upd = client.put(f"/api/memory/rules/{rid}", json={"text": "Özetleri tablo halinde yaz"})
    assert r_upd.status_code == 200
    assert r_upd.json()["rule"]["text"] == "Özetleri tablo halinde yaz"

    # Sil
    r_del = client.delete(f"/api/memory/rules/{rid}")
    assert r_del.status_code == 200
    assert client.get("/api/memory/rules").json()["rules"] == []
