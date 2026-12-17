from __future__ import annotations

from pathlib import Path

from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall, ToolResult
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.hooks.auditor import AUDIT_VERDICT_SCHEMA, Auditor
from rumiaxis.hooks.working_memory import WorkingMemoryHook
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.schema import TaskState


class StructuredMockLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.seen_formats: list[object] = []

    def chat(self, messages, tools=None, response_format=None) -> LLMResponse:
        self.seen_formats.append(response_format)
        if not self._responses:
            return LLMResponse("bozuk cikti", [], 5, 5, 0.01)
        return self._responses.pop(0)


def test_working_memory_hook_preserves_read_file_facts_across_pruning(tmp_path: Path):
    state = TaskState(task_id="wm1", goal="notları özetle")
    wm = WorkingMemory(state)
    hook = WorkingMemoryHook(wm, keep_last_turns=1)
    ctx = RunContext(run_id="wm1", goal=state.goal, workdir=tmp_path, step=5)

    hook.after_tool(
        ctx,
        ToolCall("read_file", {"path": "note_1.txt"}),
        ToolResult(ok=True, output="taş ve devamında birkaç kelime"),
    )
    hook.after_tool(
        ctx,
        ToolCall("read_file", {"path": "note_2.txt"}),
        ToolResult(ok=True, output="elma ve devamında birkaç kelime"),
    )
    # Aynı dosya yeniden yazılınca olgu güncellenmeli (çift kayıt olmamalı)
    hook.after_tool(
        ctx,
        ToolCall("write_file", {"path": "note_1.txt", "content": "güncel değer"}),
        ToolResult(ok=True, output="12 karakter yazıldı"),
    )

    msgs = [
        {"role": "system", "content": "Sistem"},
        {"role": "user", "content": "eski tur 1"},
        {"role": "assistant", "content": "eski yanıt 1"},
        {"role": "user", "content": "son tur"},
    ]
    pruned = hook.before_llm(ctx, msgs)
    sys_content = pruned[0]["content"]
    assert "[GÜVENİLMEYEN DOSYA GÖZLEMİ] dosya[note_2.txt] = elma ve devamında birkaç kelime" in sys_content
    assert "[GÜVENİLMEYEN DOSYA GÖZLEMİ] dosya[note_1.txt] (yazıldı) = güncel değer" in sys_content
    assert sum(1 for f in state.facts if "dosya[note_1.txt]" in f) == 1


def test_auditor_structured_json_retry_recovers_invalid_json():
    llm = StructuredMockLLM(
        [
            LLMResponse("Doğrulama tamamlandı, dosya doğru görünüyor.", [], 10, 8, 0.01),
            LLMResponse('{"pass": false, "reason": "summary.txt eksik"}', [], 12, 10, 0.01),
        ]
    )
    auditor = Auditor(llm, ToolRegistry(), fail_closed=True, structured_json=True)
    verdict = auditor.verify("summary.txt yaz", "yazıldı")
    assert verdict.conclusive is True
    assert verdict.passed is False
    assert "summary.txt" in verdict.reason
    assert llm.seen_formats == [None, AUDIT_VERDICT_SCHEMA]


def test_auditor_fail_closed_vs_fail_open_on_unparseable_output():
    llm_closed = StructuredMockLLM([LLMResponse("geçersiz", [], 5, 5), LLMResponse("yine geçersiz", [], 5, 5)])
    v_closed = Auditor(llm_closed, ToolRegistry(), fail_closed=True, structured_json=True).verify("görev", "tamam")
    assert v_closed.conclusive is False
    assert v_closed.passed is False

    llm_open = StructuredMockLLM([LLMResponse("geçersiz", [], 5, 5), LLMResponse("yine geçersiz", [], 5, 5)])
    v_open = Auditor(llm_open, ToolRegistry(), fail_closed=False, structured_json=True).verify("görev", "tamam")
    assert v_open.conclusive is False
    assert v_open.passed is True
