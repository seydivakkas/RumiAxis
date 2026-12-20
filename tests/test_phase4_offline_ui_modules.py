from __future__ import annotations

import re
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from rumiaxis.frontends.server import create_app


STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "rumiaxis" / "web" / "static"


def test_static_frontend_has_zero_external_cdn_links() -> None:
    """Offline arayüz kuralı: static HTML/CSS/JS içinde dış http:// veya https:// CDN linki bulunmamalı."""
    url_re = re.compile(r"https?://", re.IGNORECASE)
    offenders: list[str] = []
    for fp in sorted(STATIC_DIR.rglob("*")):
        if not fp.is_file() or fp.suffix not in (".html", ".css", ".js"):
            continue
        text = fp.read_text(encoding="utf-8")
        for idx, line in enumerate(text.splitlines(), start=1):
            if url_re.search(line):
                offenders.append(f"{fp.relative_to(STATIC_DIR)}:{idx}: {line.strip()[:120]}")
    assert not offenders, "Harici CDN/URL bağlantıları bulundu:\n" + "\n".join(offenders)


def test_index_html_uses_local_css_icons_and_es_module() -> None:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert 'href="/static/styles.css"' in html
    assert 'src="/static/icons.js"' in html
    assert 'type="module"' in html
    assert 'src="/static/app.js"' in html
    for banned in ("cdn.tailwindcss.com", "unpkg.com", "fonts.googleapis.com"):
        assert banned not in html


def test_app_js_modularized_and_defensive_against_missing_lucide() -> None:
    expected = [
        "styles.css",
        "icons.js",
        "app.js",
        "js/state.js",
        "js/api.js",
        "js/ws.js",
        "js/renderers/feed.js",
        "js/renderers/sidebar.js",
        "js/renderers/inspector.js",
        "js/renderers/ablation.js",
    ]
    for rel in expected:
        assert (STATIC_DIR / rel).is_file(), f"Eksik modül: {rel}"

    app_lines = (STATIC_DIR / "app.js").read_text(encoding="utf-8").splitlines()
    assert len(app_lines) < 620, f"app.js hâlâ monolitik: {len(app_lines)} satır"

    # Hiçbir JS dosyasında doğrudan korumasız lucide.createIcons() çağrısı kalmamalı
    for fp in sorted(STATIC_DIR.rglob("*.js")):
        if fp.name == "icons.js":
            continue
        txt = fp.read_text(encoding="utf-8")
        # window.lucide kontrolü dışındaki doğrudan 'lucide.createIcons(' çağrılarını yasakla
        bare = re.findall(r"(?<!window\.)\blucide\.createIcons\s*\(", txt)
        assert not bare, f"Korumasız lucide.createIcons() çağrısı: {fp.relative_to(STATIC_DIR)}"

    # Sohbet akışı (feed.js) kullanıcı/ajan metnini textContent/createTextNode ile basmalı
    feed_js = (STATIC_DIR / "js" / "renderers" / "feed.js").read_text(encoding="utf-8")
    assert "bubble.textContent" in feed_js
    assert "buildFormattedAssistantFragment" in feed_js


def test_static_offline_assets_served_by_fastapi(tmp_path: Path) -> None:
    cfg = {
        "model": {"name": "mock", "host": "http://127.0.0.1:11434"},
        "storage": {
            "db_path": str(tmp_path / "db.sqlite"),
            "traces_dir": str(tmp_path / "traces"),
        },
        "web": {
            "workspace_dir": str(tmp_path / "ws"),
            "state_dir": str(tmp_path / "state"),
            "trigger_poll_interval_s": 0,
        },
    }
    (tmp_path / "configs").mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "configs" / "test.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    app = create_app(config_path=cfg_path)
    with TestClient(app, headers={"X-RumiAxis-Token": app.state.auth_token}) as client:
        for path in (
            "/",
            "/static/styles.css",
            "/static/icons.js",
            "/static/app.js",
            "/static/js/state.js",
            "/static/js/api.js",
            "/static/js/ws.js",
            "/static/js/renderers/feed.js",
        ):
            r = client.get(path)
            assert r.status_code == 200, f"Statik dosya sunulamadı: {path} ({r.status_code})"
