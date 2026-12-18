from __future__ import annotations

import json
from pathlib import Path

from experiments.run_reconciliation_smoke import run_reconciliation_smoke
from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.fault_injector import PROFILES, FaultInjectorHook
from rumiaxis.hooks.tracer import TracerHook
from tasks.reconciliation import grade_reconciliation, reconciliation_task


def test_reconciliation_grading_full_partial_and_evidence(tmp_path: Path):
    task = reconciliation_task()
    task.setup(tmp_path)

    # 1. Dosya yok -> 0/6 kontrol, 0/3 kanıt
    g0 = grade_reconciliation(tmp_path)
    assert g0.full_pass is False
    assert g0.checks_ratio == "0/6"
    assert g0.evidence_ratio == "0/3"

    # 2. Kısmi doğru: çift kayıt (REF-1) yanlışlıkla iki kez düşülmüş, 1 kanıt eksik
    partial_payload = {
        "gross_sales": 4100,
        "approved_refunds": 850,  # yanlış (çift kayıt)
        "vip_damaged_credit": 50,
        "net_revenue": 3200,  # yanlış
        "duplicate_refund_ids": [],  # yanlış
        "evidence": [
            {"refund_id": "REF-1", "order_id": "ORD-101", "source": "refunds_page1.csv", "applied_refund": 200, "vip_credit": 20},
            {"refund_id": "REF-3", "order_id": "ORD-104", "source": "refunds_page2.csv", "applied_refund": 150, "vip_credit": 0},
        ],
    }
    (tmp_path / "reconciliation.json").write_text(json.dumps(partial_payload), encoding="utf-8")
    g_part = grade_reconciliation(tmp_path)
    assert g_part.full_pass is False
    assert g_part.checks_passed == 3  # valid_json, gross_sales, vip_damaged_credit
    assert g_part.evidence_matched == 2
    assert 0.0 < g_part.partial_score < 1.0

    # 3. Tam doğru + tam kanıt
    full_payload = {
        "gross_sales": 4100,
        "approved_refunds": 650,
        "vip_damaged_credit": 50,
        "net_revenue": 3400,
        "duplicate_refund_ids": ["REF-1"],
        "evidence": [
            {"refund_id": "REF-1", "order_id": "ORD-101", "source": "refunds_page1.csv", "applied_refund": 200, "vip_credit": 20},
            {"refund_id": "REF-3", "order_id": "ORD-104", "source": "refunds_page2.csv", "applied_refund": 150, "vip_credit": 0},
            {"refund_id": "REF-4", "order_id": "ORD-105", "source": "refunds_page2.csv", "applied_refund": 300, "vip_credit": 30},
        ],
    }
    (tmp_path / "reconciliation.json").write_text(json.dumps(full_payload), encoding="utf-8")
    g_ok = grade_reconciliation(tmp_path)
    assert g_ok.full_pass is True
    assert g_ok.checks_ratio == "6/6"
    assert g_ok.evidence_ratio == "3/3"
    assert g_ok.partial_score == 1.0


class _SeqLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    def chat(self, messages, tools=None, role="agent", response_format=None) -> LLMResponse:
        if not self._responses:
            return LLMResponse("Tamam.", [], 10, 5, 0.01, role=role)
        return self._responses.pop(0)


def test_logical_fault_trigger_targets_only_first_refunds_page2_read(tmp_path: Path):
    task = reconciliation_task()
    task.setup(tmp_path)
    ctx = RunContext(run_id="logic_f", goal="oku", workdir=tmp_path)
    reg = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx):
        reg.add(spec)

    tracer = TracerHook(out_dir=tmp_path / "traces", run_id="logic_f")
    inj = FaultInjectorHook(PROFILES["refunds_page2_timeout"], seed=0, tracer=tracer)
    llm = _SeqLLM(
        [
            LLMResponse("", [ToolCall("read_file", {"path": "policy.txt"})]),
            LLMResponse("", [ToolCall("read_file", {"path": "refunds_page1.csv"})]),
            LLMResponse("", [ToolCall("read_file", {"path": "refunds_page2.csv"})]),
            LLMResponse("", [ToolCall("read_file", {"path": "refunds_page2.csv"})]),
            LLMResponse("Bitti.", []),
        ]
    )
    sess = SessionTree()
    AgentLoop(llm, reg, sess, HeadlessBridge(), hooks=[inj, tracer]).run(ctx, max_steps=10)

    tool_msgs = [m["content"] for m in sess.messages() if m.get("role") == "tool"]
    assert "SATIŞ VE İADE" in tool_msgs[0]  # policy etkilenmedi
    assert "REF-1" in tool_msgs[1]  # refunds_page1 etkilenmedi
    assert "TimeoutError" in tool_msgs[2]  # refunds_page2 ilk okuma tetiklendi!
    assert "REF-4" in tool_msgs[3]  # refunds_page2 ikinci okuma geçti!
    assert inj.injected == [("read_file", "timeout")]


class _SmokeMockLLM:
    def chat(self, messages, tools=None, role="agent", response_format=None) -> LLMResponse:
        return LLMResponse("Tamamlandı.", [], 20, 8, 0.01, role=role)


def test_reconciliation_smoke_runs_6_configs_and_writes_manifest_and_traces(tmp_path: Path):
    rows, manifest_path, csv_path = run_reconciliation_smoke(
        llm=_SmokeMockLLM(),
        out_dir=tmp_path / "smoke",
        model="mock-4b",
        think=False,
        backoff_base_s=0.0,
    )
    assert len(rows) == 6
    assert manifest_path.exists()
    assert csv_path.exists()
    assert (tmp_path / "smoke" / "reconciliation_report.md").exists()
    traces = list((tmp_path / "smoke" / "traces").glob("trace_*.jsonl"))
    assert len(traces) == 6
