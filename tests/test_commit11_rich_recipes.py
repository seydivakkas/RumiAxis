from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from rumiaxis.core.interfaces import LLMResponse
from rumiaxis.core.recipes import RecipeSpec, load_recipes, render_recipe
from rumiaxis.frontends.server import create_app


class _DummyLLM:
    def chat(self, messages, tools=None) -> LLMResponse:
        return LLMResponse("tamam", [], 10, 5, 0.01)


def test_legacy_4_field_recipe_remains_backward_compatible():
    spec = RecipeSpec.from_dict(
        {
            "id": "legacy_1",
            "icon": "sparkles",
            "name": "Eski Tarif",
            "prompt": "Merhaba dünya dosyası oluştur.",
        }
    )
    assert spec.id == "legacy_1"
    assert spec.profile == "full"
    assert spec.perm == "smart"
    assert spec.risk == "workspace_write"
    assert "fs_core" in spec.extensions
    assert spec.estimated_tokens > 0
    rendered = render_recipe(spec)
    assert rendered.prompt == "Merhaba dünya dosyası oluştur."
    assert rendered.plan == []


def test_rich_recipe_substitution_and_required_param_validation():
    spec = RecipeSpec.from_dict(
        {
            "id": "r_custom",
            "name": "Özel İnceleme",
            "profile": "research-readonly",
            "risk": "read_only",
            "max_steps": 8,
            "parameters": [
                {"name": "target_file", "label": "Hedef", "type": "workspace_file", "required": True},
                {"name": "topic", "label": "Konu", "type": "string", "default": "özet"},
            ],
            "plan": [
                "{{target_file}} dosyasını oku",
                "{{topic}} hakkında özet çıkar",
            ],
            "prompt": "{{target_file}} için {{topic}} raporu hazırla.",
        }
    )
    with pytest.raises(ValueError, match="Zorunlu tarif parametresi"):
        render_recipe(spec, {})

    rendered = render_recipe(spec, {"target_file": "sales.csv"})
    assert rendered.prompt == "sales.csv için özet raporu hazırla."
    assert rendered.plan == ["sales.csv dosyasını oku", "özet hakkında özet çıkar"]
    assert spec.estimated_tokens < 600  # research-readonly düşük şema yükü


def test_builtin_recipes_include_new_ready_recipes_and_rich_metadata():
    repo_root = Path(__file__).resolve().parents[1]
    recipes = load_recipes(repo_root)
    by_id = {r.id: r for r in recipes}
    # 3 mevcut + 3 yeni hazır tarif (Mutabakat, Güvenli Yama, Salt-Okunur Araştırma)
    assert {"r1", "r2", "r3", "r4", "r5", "r6"}.issubset(by_id.keys())
    assert by_id["r1"].profile == "sandbox-coder"
    assert "shell_sandbox" in by_id["r1"].extensions
    assert by_id["r6"].profile == "research-readonly"
    assert by_id["r6"].risk == "read_only"
    assert by_id["r6"].estimated_tokens < by_id["r1"].estimated_tokens
    assert by_id["r4"].parameters and by_id["r5"].parameters


def test_apply_recipe_endpoint_binds_profile_extensions_and_htn_plan(tmp_path: Path):
    import shutil

    repo_root = Path(__file__).resolve().parents[1]
    (tmp_path / "configs").mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_root / "configs" / "recipes", tmp_path / "configs" / "recipes")

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "demo.py").write_text("print('ok')\n", encoding="utf-8")

    cfg = {
        "model": {"name": "mock", "host": "http://localhost:11434", "num_ctx": 8192},
        "loop": {"max_steps": 25},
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

    # GET /api/recipes zengin alanları döndürmeli
    list_res = client.get("/api/recipes").json()
    recipes = list_res["recipes"]
    r1 = next(r for r in recipes if r["id"] == "r1")
    assert r1["profile"] == "sandbox-coder"
    assert r1["risk"] == "exec_or_external"
    assert r1["estimated_tokens"] > 0
    assert any(p["type"] == "workspace_file" for p in r1["parameters"])

    # Yeni oturum açıp r6 (Salt-Okunur Araştırma) tarifini parametreyle uygula
    sess = client.post("/api/sessions", json={"perm": "smart"}).json()
    sid = sess["session"]["id"]

    applied = client.post(
        f"/api/sessions/{sid}/apply-recipe",
        json={
            "recipe_id": "r6",
            "params": {"target_file": "demo.py", "question": "Ne yapıyor?"},
        },
    ).json()
    assert applied["ok"] is True
    assert applied["profile"] == "research-readonly"
    assert "demo.py" in applied["prompt"]
    assert "Ne yapıyor?" in applied["prompt"]
    assert len(applied["plan"]) == 2
    assert "demo.py" in applied["plan"][0]

    # Oturum snapshot'ında profil, max_steps ve HTN görevleri güncellenmiş olmalı
    snap = applied["snapshot"]
    assert snap["session"]["profile"] == "research-readonly"
    assert snap["session"]["active_recipe_id"] == "r6"
    assert snap["session"]["max_steps"] == 10
    assert len(snap["htn"]) == 3  # kök + 2 alt görev
    assert any("demo.py" in item["title"] for item in snap["htn"])
