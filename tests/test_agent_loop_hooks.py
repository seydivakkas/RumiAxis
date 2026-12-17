from pathlib import Path

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.interfaces import BaseHook, LLMResponse, RunContext, ToolCall, ToolResult, ToolSpec
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.tracer import TracerHook


class FakeLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.seen_messages: list[list[dict]] = []

    def chat(self, messages, tools=None) -> LLMResponse:
        self.seen_messages.append(messages)
        return self._responses.pop(0)


class LazyNoteExtension:
    name = "lazy_note"
    summary = "Özel bir selamlama aracı sağlar."
    always_active = False

    def tools(self, ctx: RunContext) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="greet",
                description="Kısa selam üretir.",
                parameters={"properties": {"who": {"type": "string"}}, "required": ["who"]},
                fn=lambda who: f"Merhaba {who}",
                risk="read_only",
            )
        ]

    def hooks(self, ctx: RunContext):
        return []

    def prompt_fragment(self) -> str:
        return "lazy_note aktif."


class BlockToolHook(BaseHook):
    name = "blocker"

    def before_tool(self, ctx: RunContext, call: ToolCall):
        if call.name == "calculator":
            return ToolResult(ok=False, error_type="loop_blocked", error="tekrar engellendi")
        return call


def test_progressive_disclosure_and_tracer(tmp_path: Path):
    ctx = RunContext(run_id="e2e", goal="lazy_note yükle ve selamla", workdir=tmp_path / "ws")
    reg = ToolRegistry()
    mgr = ExtensionManager(ctx, reg)
    mgr.register(FsCoreExtension())
    mgr.register(LazyNoteExtension())

    # Başlangıçta greet aracı kayıtlı değil
    assert reg.get("greet") is None

    llm = FakeLLM(
        [
            LLMResponse("", [ToolCall("activate_extension", {"name": "lazy_note"})], 10, 5),
            LLMResponse("", [ToolCall("greet", {"who": "RumiAxis"})], 12, 4),
            LLMResponse("Tamamlandı: Merhaba RumiAxis", [], 14, 6),
        ]
    )
    tracer = TracerHook(out_dir=tmp_path / "traces", run_id="e2e")
    session = SessionTree(path=tmp_path / "session.jsonl")
    loop = AgentLoop(llm, reg, session, HeadlessBridge(), hooks=[tracer], ext_manager=mgr)

    res = loop.run(ctx)
    assert res.stopped_by == "done"
    assert res.steps == 3
    assert res.prompt_tokens == 36
    assert "Merhaba RumiAxis" in res.final
    assert tracer.path.exists()
    assert reg.get("greet") is not None


def test_hook_short_circuit_before_tool(tmp_path: Path):
    ctx = RunContext(run_id="blk", goal="hesapla", workdir=tmp_path / "ws")
    reg = ToolRegistry()
    mgr = ExtensionManager(ctx, reg)
    mgr.register(FsCoreExtension())

    llm = FakeLLM(
        [
            LLMResponse("", [ToolCall("calculator", {"expression": "1+1"})], 5, 3),
            LLMResponse("Engellendiğini gördüm.", [], 6, 4),
        ]
    )
    session = SessionTree()
    loop = AgentLoop(llm, reg, session, HeadlessBridge(), hooks=[BlockToolHook()], ext_manager=mgr)
    res = loop.run(ctx)

    assert res.stopped_by == "done"
    tool_msgs = [m["content"] for m in session.messages() if m.get("role") == "tool"]
    assert tool_msgs == ["HATA[loop_blocked]: tekrar engellendi"]
