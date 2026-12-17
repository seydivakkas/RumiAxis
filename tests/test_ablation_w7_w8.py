import csv
from pathlib import Path

from experiments.analyze import analyze_csv
from experiments.run_ablation import FIELDS, run_one
from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.fault_injector import PROFILES, FaultInjectorHook
from tasks.suite import build_suite, sum_task


class FakeLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    def chat(self, messages, tools=None) -> LLMResponse:
        if not self._responses:
            return LLMResponse("Bitti.", [], 5, 3)
        return self._responses.pop(0)


def test_task_suite_setup_and_verify(tmp_path: Path):
    suite = build_suite()
    assert len(suite) == 9

    t = sum_task(3, seed=0)
    t.setup(tmp_path)
    vals = [int((tmp_path / f"data_{i}.txt").read_text()) for i in (1, 2, 3)]
    assert not t.verify(tmp_path)
    (tmp_path / "total.txt").write_text(str(sum(vals)), encoding="utf-8")
    assert t.verify(tmp_path)


def test_fault_injector_hook_timeout_silent_drop_and_corrupt(tmp_path: Path):
    # 1. Timeout enjeksiyonu
    ctx = RunContext(run_id="fi1", goal="oku", workdir=tmp_path)
    (tmp_path / "a.txt").write_text("12345678", encoding="utf-8")
    reg = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx):
        reg.add(spec)

    inj = FaultInjectorHook({"read_file": {"kind": "timeout", "first_n": 1}}, seed=0)
    llm = FakeLLM([LLMResponse("", [ToolCall("read_file", {"path": "a.txt"})]), LLMResponse("tamam", [])])
    sess = SessionTree()
    AgentLoop(llm, reg, sess, HeadlessBridge(), hooks=[inj]).run(ctx)
    tool_msgs = [m["content"] for m in sess.messages() if m.get("role") == "tool"]
    assert "TimeoutError" in tool_msgs[0]
    assert inj.injected == [("read_file", "timeout")]

    # 2. Silent drop enjeksiyonu: başarılı döner ama dosyayı yazmaz
    inj2 = FaultInjectorHook({"write_file": {"kind": "silent_drop", "p": 1.0}}, seed=0)
    ctx2 = RunContext(run_id="fi2", goal="yaz", workdir=tmp_path)
    llm2 = FakeLLM(
        [
            LLMResponse("", [ToolCall("write_file", {"path": "ghost.txt", "content": "x"})]),
            LLMResponse("yazdım", []),
        ]
    )
    AgentLoop(llm2, reg, SessionTree(), HeadlessBridge(), hooks=[inj2]).run(ctx2)
    assert not (tmp_path / "ghost.txt").exists()

    # 3. Corrupt enjeksiyonu: çıktıyı yarıya keser
    inj3 = FaultInjectorHook({"read_file": {"kind": "corrupt", "p": 1.0}}, seed=0)
    ctx3 = RunContext(run_id="fi3", goal="oku", workdir=tmp_path)
    llm3 = FakeLLM([LLMResponse("", [ToolCall("read_file", {"path": "a.txt"})]), LLMResponse("ok", [])])
    sess3 = SessionTree()
    AgentLoop(llm3, reg, sess3, HeadlessBridge(), hooks=[inj3]).run(ctx3)
    tool_msgs3 = [m["content"] for m in sess3.messages() if m.get("role") == "tool"]
    assert tool_msgs3[0] == "1234"


def test_run_one_ablation_and_analyze_pipeline(tmp_path: Path):
    task = sum_task(3, seed=0)
    out_dir = tmp_path / "results"

    # Baseline koşu: dosya yazmadan bitti der -> false_completion
    row_base = run_one(
        "baseline",
        "none",
        task,
        seed=0,
        llm=FakeLLM([LLMResponse("Tamamladım.", [], 10, 4)]),
        out_dir=out_dir,
        backoff_base_s=0.0,
    )
    assert row_base["success"] == 0
    assert row_base["status"] == "done"

    # Full koşu: doğru toplamı yazar -> success=1
    tmp_check = tmp_path / "check"
    tmp_check.mkdir()
    task.setup(tmp_check)
    expected_sum = str(sum(int((tmp_check / f"data_{i}.txt").read_text()) for i in (1, 2, 3)))
    row_full = run_one(
        "full",
        "none",
        task,
        seed=0,
        llm=FakeLLM(
            [
                LLMResponse("", [ToolCall("write_file", {"path": "total.txt", "content": expected_sum})], 15, 6),
                LLMResponse("Yazdım.", [], 12, 4),
            ]
        ),
        out_dir=out_dir,
        backoff_base_s=0.0,
    )
    assert row_full["success"] == 1

    csv_path = out_dir / "pilot.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        w.writerow(row_base)
        w.writerow(row_full)

    analysis_dir = tmp_path / "analysis"
    summary, tax = analyze_csv(csv_path, out_dir=analysis_dir, traces_dir=out_dir / "traces")
    assert (analysis_dir / "summary_by_fault_condition.csv").exists()
    assert (analysis_dir / "failure_taxonomy.csv").exists()
    assert (analysis_dir / "success_by_fault.png").exists()
    assert (analysis_dir / "horizon_curve.png").exists()
    assert "false_completion" in tax.columns
    assert int(tax.loc["baseline", "false_completion"]) == 1
