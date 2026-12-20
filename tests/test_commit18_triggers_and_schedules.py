from __future__ import annotations

import shutil
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from rumiaxis.core.fs_policy import FilesystemPolicy, MountSpec
from rumiaxis.core.interfaces import LLMResponse
from rumiaxis.core.triggers import TriggerManager
from rumiaxis.frontends.server import create_app


class _DummyLLM:
    def chat(self, messages, tools=None) -> LLMResponse:
        return LLMResponse("Tamamlandı.", [], 15, 6, 0.01)


def _setup_repo_root(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    (tmp_path / "configs").mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_root / "configs" / "recipes", tmp_path / "configs" / "recipes")
    ws = tmp_path / "workspace"
    ws.mkdir(exist_ok=True)
    return ws


def test_schedule_readonly_auto_executes_and_respects_interval(tmp_path: Path):
    ws = _setup_repo_root(tmp_path)
    (ws / "README.md").write_text("# Proje\nDetay\n", encoding="utf-8")

    tm = TriggerManager(
        root=tmp_path,
        state_dir=tmp_path / "state",
        workspace_dir=ws,
    )
    tm.add_trigger(
        {
            "id": "weekly_ro",
            "name": "Haftalık Salt-Okunur Özet",
            "kind": "schedule",
            "recipe_id": "r6",  # read_only (research-readonly)
            "params": {"target_file": "README.md", "question": "Özet çıkar"},
            "interval_s": 600,
        }
    )

    executed_ids: list[str] = []

    def _exec(item):
        executed_ids.append(item.recipe_id)
        return "sess_auto_1"

    # İlk poll vadesi geldi -> read_only olduğu için otomatik çalışmalı!
    fired1 = tm.poll_once(now=1000.0, executor=_exec)
    assert len(fired1) == 1
    assert fired1[0].status == "executed"
    assert fired1[0].session_id == "sess_auto_1"
    assert executed_ids == ["r6"]

    # Aralık dolmadan tekrar poll -> çift tetiklenmemeli
    fired2 = tm.poll_once(now=1200.0, executor=_exec)
    assert fired2 == []

    # Aralık dolunca (1600.0 >= 1000 + 600) tekrar çalışmalı
    fired3 = tm.poll_once(now=1605.0, executor=_exec)
    assert len(fired3) == 1
    assert len(executed_ids) == 2


def test_folder_trigger_queues_write_recipes_for_approval_and_blocks_sensitive_dirs(
    tmp_path: Path,
):
    ws = _setup_repo_root(tmp_path)
    inbox = ws / "inbox"
    inbox.mkdir()
    desktop = tmp_path / "Desktop"
    desktop.mkdir()

    policy = FilesystemPolicy(
        workspace=ws,
        mounts=[MountSpec.create("desktop", desktop, mode="ro")],
    )
    tm = TriggerManager(
        root=tmp_path,
        state_dir=tmp_path / "state",
        workspace_dir=ws,
        policy=policy,
    )

    # Hassas klasör veya traversal izleme reddedilmeli
    with pytest.raises(PermissionError):
        tm.add_trigger(
            {
                "name": "Yasak",
                "kind": "folder",
                "recipe_id": "r4",
                "watch_dir": "../outside",
                "glob_pattern": "*.csv",
            }
        )
    with pytest.raises(PermissionError):
        tm.add_trigger(
            {
                "name": "SSH Yasak",
                "kind": "folder",
                "recipe_id": "r4",
                "watch_dir": ".ssh",
                "glob_pattern": "*",
            }
        )

    # Yeni CSV düşünce r4 (Mutabakat - workspace_write) tetikleyicisi
    tm.add_trigger(
        {
            "id": "csv_watch",
            "name": "Yeni CSV Mutabakat",
            "kind": "folder",
            "recipe_id": "r4",
            "watch_dir": "inbox",
            "glob_pattern": "*.csv",
        }
    )

    executed: list[str] = []
    # Henüz CSV yok -> tetik yok
    assert tm.poll_once(executor=lambda it: (executed.append(it.queue_id) or "s")) == []

    # Yeni CSV düşer (ve hassas .env dosyası da düşerse yok sayılır)
    (inbox / "sales_jan.csv").write_text("id,amount\n1,100\n", encoding="utf-8")
    (inbox / ".env").write_text("SECRET=1\n", encoding="utf-8")

    fired = tm.poll_once(executor=lambda it: (executed.append(it.queue_id) or "s"))
    assert len(fired) == 1
    item = fired[0]
    # Yazma tarifi olduğu için ASLA otomatik çalışmamalı, onay kuyruğunda beklemeli!
    assert item.status == "awaiting_approval"
    assert item.trigger_file == "inbox/sales_jan.csv"
    assert executed == []

    # Aynı dosya değişmeden tekrar poll -> tekilleştirilmiş, ikinci kez eklenmemeli
    assert tm.poll_once(executor=lambda it: (executed.append(it.queue_id) or "s")) == []

    # Kullanıcı onaylayınca çalışmalı
    approved = tm.approve_queued(
        item.queue_id,
        executor=lambda it: (executed.append(it.queue_id) or "sess_approved_1"),
    )
    assert approved.status == "executed"
    assert approved.session_id == "sess_approved_1"
    assert executed == [item.queue_id]


def test_web_triggers_rest_api_approve_and_reject(tmp_path: Path):
    ws = _setup_repo_root(tmp_path)
    (ws / "incoming.csv").write_text("a,b\n1,2\n", encoding="utf-8")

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
    cfg_path = tmp_path / "configs" / "full.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    app = create_app(config_path=cfg_path, llm_factory=lambda _m: _DummyLLM())
    client = TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token})

    # Klasör tetikleyicisi ekle (r4 -> workspace_write -> onay kuyruğu)
    c_res = client.post(
        "/api/triggers",
        json={
            "id": "t_csv",
            "name": "CSV İzleyici",
            "kind": "folder",
            "recipe_id": "r4",
            "watch_dir": ".",
            "glob_pattern": "*.csv",
        },
    )
    assert c_res.status_code == 200

    # Poll -> incoming.csv onay kuyruğuna düşer
    p_res = client.post("/api/triggers/poll").json()
    assert len(p_res["fired"]) == 1
    qid = p_res["fired"][0]["queue_id"]
    assert p_res["fired"][0]["status"] == "awaiting_approval"

    # Kuyrukta görünmeli ve reddedilebilmeli
    q_list = client.get("/api/triggers/queue?status=awaiting_approval").json()["queue"]
    assert len(q_list) == 1
    rej = client.post(f"/api/triggers/queue/{qid}/reject").json()
    assert rej["item"]["status"] == "rejected"

    # İkinci bir dosya düşür ve bu kez onayla -> gerçek oturum başlasın
    (ws / "incoming2.csv").write_text("a,b\n3,4\n", encoding="utf-8")
    p2 = client.post("/api/triggers/poll").json()
    qid2 = p2["fired"][0]["queue_id"]
    appr = client.post(f"/api/triggers/queue/{qid2}/approve").json()
    assert appr["item"]["status"] == "executed"
    assert appr["item"]["session_id"].startswith("rumi_")

    # Worker'ın temizce bitmesini bekle
    sid = appr["item"]["session_id"]
    deadline = time.time() + 5.0
    while time.time() < deadline:
        snap = client.get(f"/api/sessions/{sid}").json()
        if not snap["session"]["running"]:
            break
        time.sleep(0.05)

    # Tetikleyici silme
    d_res = client.delete("/api/triggers/t_csv")
    assert d_res.status_code == 200
