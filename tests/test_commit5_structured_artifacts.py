from __future__ import annotations

import json
from pathlib import Path

import pytest

from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall, ToolResult
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.working_memory import WorkingMemoryHook
from rumiaxis.memory.artifacts import detect_artifact_kind
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.schema import TaskState


class _SeqLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.seen_messages: list[list[dict]] = []

    def chat(self, messages, tools=None) -> LLMResponse:
        self.seen_messages.append(list(messages))
        return self._responses.pop(0)


def test_structured_artifacts_preserved_uncut_while_text_summary_stays_120_chars(tmp_path: Path):
    state = TaskState(task_id="c5_1", goal="mutabakat tablolarını koru")
    wm = WorkingMemory(state)
    hook = WorkingMemoryHook(wm, keep_last_turns=1, max_fact_chars=120)
    ctx = RunContext(run_id="c5_1", goal=state.goal, workdir=tmp_path, step=1)

    # 1) Kısa düz metin: artifact oluşturmadan 120 krk sınırında normal olgu olarak kalmalı
    hook.after_tool(
        ctx,
        ToolCall("read_file", {"path": "short.txt"}),
        ToolResult(ok=True, output="kısa not içeriği"),
    )
    assert wm.artifacts.list_metadata() == []
    assert any("dosya[short.txt] = kısa not içeriği" in f for f in state.facts)

    # 2) Çok satırlı CSV (120 krk'den uzun): sistem özeti 120 krk ile sınırlı,
    #    ancak tam CSV içeriği ArtifactStore'da kesilmeden saklanmalı
    csv_text = "\n".join(
        [
            "refund_id,order_id,amount,status,reason",
            "REF-1,ORD-101,150,approved,defective",
            "REF-2,ORD-102,200,rejected,late",
            "REF-3,ORD-103,500,approved,damaged_vip_tail_row",
            "REF-4,ORD-104,320,approved,final_row_never_truncated",
        ]
    )
    assert len(csv_text) > 120
    hook.after_tool(
        ctx,
        ToolCall("read_file", {"path": "refunds_page2.csv"}),
        ToolResult(ok=True, output=csv_text),
    )

    rec = wm.artifacts.get_by_path("refunds_page2.csv")
    assert rec is not None
    assert rec.artifact_id == "art_001"
    assert rec.kind == "csv"
    assert rec.total_lines == 5
    assert rec.content == csv_text  # Kesintisiz tam içerik
    assert "REF-4,ORD-104,320,approved,final_row_never_truncated" in rec.content
    assert len(rec.summary) <= 120

    # JSON ve Python kodu da kesilmeden saklanmalı
    json_text = json.dumps({"rules": ["vip_10pct", "dedupe_ref"], "count": 42}, indent=2)
    py_text = "def calc(a, b):\n    return a + b\n"
    hook.after_tool(
        ctx,
        ToolCall("read_file", {"path": "rules.json"}),
        ToolResult(ok=True, output=json_text),
    )
    hook.after_tool(
        ctx,
        ToolCall("write_file", {"path": "calc.py", "content": py_text}),
        ToolResult(ok=True, output="33 karakter yazıldı"),
    )
    assert wm.artifacts.get_by_path("rules.json").kind == "json"
    assert wm.artifacts.get_by_path("calc.py").kind == "code"
    assert wm.artifacts.get_by_path("calc.py").content == py_text

    # before_llm çıktısı güvenilmeyen etiket + artifact referans indeksini göstermeli,
    # ancak ham son satırları sistem mesajına yığmamalı
    pruned = hook.before_llm(ctx, [{"role": "system", "content": "Sistem"}])
    sys_msg = pruned[0]["content"]
    assert "[GÜVENİLMEYEN DOSYA GÖZLEMİ] dosya[refunds_page2.csv]" in sys_msg
    assert "artifact:art_001" in sys_msg
    assert "YAPISAL ARTIFACTLER" in sys_msg
    assert "final_row_never_truncated" not in sys_msg


def test_read_lines_and_search_in_file_handle_large_files_and_artifact_refs(tmp_path: Path):
    # 4000 karakteri aşan 120 satırlık büyük CSV oluştur
    rows = ["id,customer,tier,amount,note"]
    for i in range(1, 121):
        tier = "VIP" if i == 115 else "STD"
        note = "damaged_special_marker" if i == 115 else ("x" * 40)
        rows.append(f"ORD-{i:03d},cust_{i},{tier},{i * 10},{note}")
    big_csv = "\n".join(rows)
    assert len(big_csv) > 4000
    (tmp_path / "orders_big.csv").write_text(big_csv, encoding="utf-8")

    state = TaskState(task_id="c5_2", goal="büyük dosyayı sorgula")
    wm = WorkingMemory(state)
    hook = WorkingMemoryHook(wm, keep_last_turns=2)
    ctx = RunContext(run_id="c5_2", goal=state.goal, workdir=tmp_path)
    hook.on_run_start(ctx)

    reg = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx):
        reg.add(spec)

    # read_file kırpılma uyarısı vermeli, WorkingMemoryHook ise diskten tam içeriği artifact'e almalı
    res_full = reg.call("read_file", {"path": "orders_big.csv"})
    assert res_full.ok
    assert "...[kırpıldı:" in res_full.output
    assert "read_lines" in res_full.output
    hook.after_tool(ctx, ToolCall("read_file", {"path": "orders_big.csv"}), res_full)

    art = wm.artifacts.get_by_path("orders_big.csv")
    assert art is not None
    assert art.total_lines == 121
    assert "ORD-115,cust_115,VIP,1150,damaged_special_marker" in art.content

    # Dosya yolundan doğrudan satır aralığı okuma (114..117)
    res_slice = reg.call(
        "read_lines",
        {"path": "orders_big.csv", "start_line": 115, "end_line": 117},
    )
    assert res_slice.ok
    assert "L116: ORD-115,cust_115,VIP,1150,damaged_special_marker" in res_slice.output
    assert "satır 115-117 / 121" in res_slice.output

    # Artifact ID ile doğrudan satır aralığı ve arama
    res_art_slice = reg.call(
        "read_lines",
        {"path": art.artifact_id, "start_line": 116, "end_line": 116},
    )
    assert res_art_slice.ok
    assert "ORD-115" in res_art_slice.output

    res_search = reg.call(
        "search_in_file",
        {"path": art.artifact_id, "query": "damaged_special_marker"},
    )
    assert res_search.ok
    assert "1 eşleşme" in res_search.output
    assert "L116: ORD-115" in res_search.output

    # Regex araması
    res_regex = reg.call(
        "search_in_file",
        {"path": "orders_big.csv", "query": r"ORD-11[45],", "regex": True},
    )
    assert res_regex.ok
    assert "ORD-114" in res_regex.output
    assert "ORD-115" in res_regex.output

    # Workspace dışına path traversal engeli
    bad_slice = reg.call("read_lines", {"path": "../secret.txt", "start_line": 1, "end_line": 5})
    assert not bad_slice.ok
    assert "yasak" in bad_slice.error.lower()

    bad_search = reg.call("search_in_file", {"path": "../secret.txt", "query": "key"})
    assert not bad_search.ok
    assert "yasak" in bad_search.error.lower()


def test_agent_loop_queries_preserved_csv_artifact_after_turn_pruning(tmp_path: Path):
    """Tur budaması (keep_last_turns=1) sonrası ajan kesilmemiş CSV artifact'ini sorgulayıp doğru yanıt verebilmeli."""
    csv_body = "\n".join(
        [
            "refund_id,order_id,amount,status",
            "REF-1,ORD-1,100,approved",
            "REF-2,ORD-2,200,approved",
            "REF-3,ORD-3,300,rejected",
            "REF-4,ORD-4,400,approved",
            "REF-5,ORD-5,550,approved_tail_target",
        ]
    )
    (tmp_path / "refunds.csv").write_text(csv_body, encoding="utf-8")
    (tmp_path / "dummy.txt").write_text("ara dosya", encoding="utf-8")

    state = TaskState(task_id="c5_loop", goal="REF-5 tutarını doğrula")
    wm = WorkingMemory(state)
    wm_hook = WorkingMemoryHook(wm, keep_last_turns=1, max_fact_chars=80)
    ctx = RunContext(run_id="c5_loop", goal=state.goal, workdir=tmp_path)

    reg = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx):
        reg.add(spec)

    llm = _SeqLLM(
        [
            # 1) refunds.csv oku (artifact art_001 oluşur)
            LLMResponse("", [ToolCall("read_file", {"path": "refunds.csv"})], 40, 10, 0.01),
            # 2) dummy.txt oku (keep_last_turns=1 olduğu için refunds.csv ham turu budanır)
            LLMResponse("", [ToolCall("read_file", {"path": "dummy.txt"})], 40, 10, 0.01),
            # 3) Budama sonrası sistem mesajındaki art_001 referansını search_in_file ile sorgula
            LLMResponse(
                "",
                [ToolCall("search_in_file", {"path": "art_001", "query": "REF-5"})],
                45,
                12,
                0.01,
            ),
            # 4) Doğru yanıtı ver
            LLMResponse("REF-5 tutarı 550 (L6: approved_tail_target).", [], 50, 15, 0.01),
        ]
    )
    loop = AgentLoop(
        llm=llm,
        registry=reg,
        session=SessionTree(tmp_path / "session.jsonl"),
        ui=HeadlessBridge(),
        hooks=[wm_hook],
    )
    res = loop.run(ctx, max_steps=6)
    assert res.stopped_by == "done"
    assert "550" in res.final
    # 3. adım sistem mesajında art_001 indeksi görünmüş olmalı
    step3_sys = llm.seen_messages[2][0]["content"]
    assert "art_001" in step3_sys
    # 4. adım mesajlarında search_in_file sonucu yer almış olmalı
    assert any("550" in str(m.get("content", "")) for m in llm.seen_messages[3])


def test_detect_artifact_kind_rules():
    assert detect_artifact_kind("notes.txt", "kısa metin", max_fact_chars=120) is None
    assert detect_artifact_kind("notes.txt", "a" * 150, max_fact_chars=120) == "text"
    assert detect_artifact_kind("data.csv", "a,b\n1,2") == "csv"
    assert detect_artifact_kind("cfg.json", '{"k": 1}') == "json"
    assert detect_artifact_kind("app.py", "x = 1") == "code"
    assert detect_artifact_kind("unknown.dat", "col1,col2\nv1,v2\nv3,v4") == "csv"
    assert detect_artifact_kind("unknown.dat", '{"ok": true}') == "json"
