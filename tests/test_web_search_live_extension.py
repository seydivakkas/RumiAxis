from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.interfaces import LLMResponse, RunContext
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions import web_search as ws_mod
from rumiaxis.extensions.mcp_bridge import McpBridgeExtension
from rumiaxis.extensions.web_search import WebSearchExtension
from rumiaxis.frontends.headless import HeadlessBridge


class _CaptureLLM:
    def __init__(self) -> None:
        self.last_messages: list[dict[str, Any]] = []

    def chat(self, messages, tools=None):
        self.last_messages = list(messages)
        return LLMResponse(content="Tamam.", tool_calls=[], prompt_tokens=10, completion_tokens=5)


class _BotBlockedMcpClient:
    def list_tools(self):
        return [
            {
                "name": "search",
                "description": "ddg search",
                "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
            }
        ]

    def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        return (
            "No results were found for your search query. "
            "This could be due to DuckDuckGo's bot detection or the query returned no matches."
        )

    def close(self) -> None:
        pass


def test_web_search_aggregates_and_formats_dated_results(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    monkeypatch.delenv("SEARXNG_URL", raising=False)

    monkeypatch.setattr(
        ws_mod,
        "_fetch_google_news_rss",
        lambda q, lang, region, limit=4, timeout=8.0: [
            {
                "title": f"Google yeni Gemini Helium modelini tanıttı ({region})",
                "snippet": "Kaynak: Technopat",
                "url": f"https://news.example/{region}",
                "date": "2026-12-20",
                "ts": 1797724800.0,
                "source": f"Google News ({region})",
                "kind": "news",
            }
        ],
    )
    monkeypatch.setattr(
        ws_mod,
        "_fetch_wikipedia_search",
        lambda q, lang="en", limit=2, timeout=8.0: [
            {
                "title": "Gemini (language model)",
                "snippet": "Multimodal LLM family by Google DeepMind.",
                "url": f"https://{lang}.wikipedia.org/wiki/Gemini",
                "date": "2026-12-20",
                "ts": 1797724800.0,
                "source": f"Wikipedia ({lang.upper()})",
                "kind": "wiki",
            }
        ]
        if lang == "en"
        else [],
    )
    monkeypatch.setattr(ws_mod, "_fetch_hn_algolia", lambda q, limit=3, timeout=8.0: [])

    ctx = RunContext(run_id="ws_1", goal="test", workdir=tmp_path)
    reg = ToolRegistry()
    mgr = ExtensionManager(ctx, reg)
    mgr.register(WebSearchExtension())
    mgr.activate("web_search")

    res = reg.call("web_search", {"query": "Google yeni Gemini modeli", "max_results": 4})
    assert res.ok is True
    assert "Gemini Helium" in res.output
    assert "2026-12-20" in res.output
    assert "Google News (TR)" in res.output
    assert "Wikipedia (EN)" in res.output


def test_web_search_blocks_secret_exfiltration_queries(tmp_path: Path):
    ctx = RunContext(run_id="ws_sec", goal="test", workdir=tmp_path)
    reg = ToolRegistry()
    mgr = ExtensionManager(ctx, reg)
    mgr.register(WebSearchExtension())
    mgr.activate("web_search")

    res = reg.call("web_search", {"query": "sk-proj-1234567890abcdef123456"})
    assert res.ok is False
    assert "Güvenlik engeli" in (res.error or "")


def test_mcp_bridge_flags_duckduckgo_bot_block_as_error(tmp_path: Path):
    ctx = RunContext(run_id="mcp_ddg", goal="test", workdir=tmp_path)
    reg = ToolRegistry()
    ext = McpBridgeExtension(
        name="mcp_web_search",
        command=["fake"],
        client=_BotBlockedMcpClient(),
        enforce_fs_policy=False,
    )
    for spec in ext.tools(ctx):
        reg.add(spec)

    res = reg.call("mcp_web_search__search", {"query": "Google Gemini"})
    assert res.ok is False
    assert "bot korumasına takıldı" in (res.error or "")


def test_agent_loop_injects_current_date_in_system_prompt(tmp_path: Path):
    llm = _CaptureLLM()
    ctx = RunContext(run_id="dt_1", goal="Bugün ne oldu?", workdir=tmp_path)
    tree = SessionTree(path=tmp_path / "s.jsonl")
    loop = AgentLoop(llm=llm, registry=ToolRegistry(), session=tree, ui=HeadlessBridge())
    loop.run(ctx, max_steps=2)

    today = datetime.now().strftime("%Y-%m-%d")
    sys_msg = llm.last_messages[0]["content"]
    assert f"Bugünün tarihi: {today}" in sys_msg
