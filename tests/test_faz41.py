from pathlib import Path

from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.auditor import Auditor
from rumiaxis.memory.episodic import EpisodicMemory
from rumiaxis.memory.htn import HTNPlanner
from rumiaxis.orchestrator.manager_executor import ManagerExecutorOrchestrator
from rumiaxis.state.checkpoint import CheckpointStore
from rumiaxis.state.schema import TaskState


class SequenceFakeLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[list[dict]] = []

    def chat(self, messages, tools=None) -> LLMResponse:
        self.calls.append(messages)
        return self._responses.pop(0)


def test_htn_decompose_dependencies_and_rollup():
    state = TaskState(task_id="htn1", goal="rapor hazırla")
    planner = HTNPlanner(state)

    root = planner.add_task("Veriyi işle ve yaz")
    c1, c2 = planner.decompose(root.id, ["veriyi hesapla", "sonucu kaydet"], sequential=True)

    # Sadece c1 hazır (root yaprak değil, c2 ise c1'e bağımlı)
    assert [t.id for t in planner.ready_tasks()] == [c1.id]

    planner.mark_done(c1.id, result="120")
    assert [t.id for t in planner.ready_tasks()] == [c2.id]
    assert planner.get(root.id).status == "open"

    planner.mark_done(c2.id, result="yazıldı")
    assert planner.get(root.id).status == "done"
    assert planner.all_done() is True
    assert "[done]" in planner.render_tree()


def test_episodic_memory_record_and_recall(tmp_path: Path):
    em = EpisodicMemory(tmp_path / "ep.db")
    em.record("t1", "CSV toplam hesapla", "done", 4, "calculator ile toplayıp total.txt yaz")
    em.record("t2", "Python sözdizimi düzelt", "failed", 6, "önce py_compile çalıştır")

    hits = em.recall_similar("CSV hesapla")
    assert len(hits) == 1
    assert hits[0].task_id == "t1"
    assert hits[0].outcome == "done"
    assert len(em.recent(2)) == 2
    em.close()


def test_manager_executor_fresh_context_and_auditor(tmp_path: Path):
    db = tmp_path / "rumiaxis.db"
    store = CheckpointStore(db)
    episodic = EpisodicMemory(db)
    episodic.record("old1", "total.txt hesapla", "done", 3, "Önce sayıları oku sonra yaz")

    state = TaskState(task_id="me1", goal="12*10 hesapla ve total.txt yaz")
    planner = HTNPlanner(state)
    s1 = planner.add_task("12*10 değerini hesapla")
    s2 = planner.add_task("120 değerini total.txt dosyasına yaz", depends_on=[s1.id])

    ctx = RunContext(run_id="me1", goal=state.goal, workdir=tmp_path)
    reg = ToolRegistry()
    for spec in FsCoreExtension().tools(ctx):
        reg.add(spec)

    auditor = Auditor(
        llm=SequenceFakeLLM([LLMResponse('{"pass": true, "reason": "12*10=120"}', [], 5, 4)]),
        readonly_registry=reg.subset({"read_file", "list_files"}),
        programmatic={
            s2.id: lambda: ((tmp_path / "total.txt").read_text(encoding="utf-8").strip() == "120", "total.txt doğrulanamadı")
        },
    )

    llm = SequenceFakeLLM(
        [
            # Alt görev 1 (taze bağlam)
            LLMResponse("", [ToolCall("calculator", {"expression": "12*10"})], 10, 4),
            LLMResponse("Sonuç 120 bulundu.", [], 12, 5),
            # Alt görev 2 (taze bağlam)
            LLMResponse("", [ToolCall("write_file", {"path": "total.txt", "content": "120"})], 11, 5),
            LLMResponse("total.txt dosyasına 120 yazıldı.", [], 13, 6),
        ]
    )

    orch = ManagerExecutorOrchestrator(
        llm=llm,
        registry=reg,
        ui=HeadlessBridge(),
        auditor=auditor,
        store=store,
        episodic=episodic,
    )
    res = orch.run(state, workdir=tmp_path)

    assert res.status == "done"
    assert res.completed_subtasks == 2
    assert res.total_steps == 4
    # Her alt görev taze bağlamla başlamalı (alt görev 2'nin ilk çağrısında alt görev 1'in ham araç mesajları olmamalı)
    sub2_first_call = llm.calls[2]
    assert not any(m.get("role") == "tool" for m in sub2_first_call)
    # Episodic hint enjekte edilmiş olmalı
    assert "Benzer geçmiş deneyimler" in sub2_first_call[1]["content"]
    # Görev bitiminde yeni deneyim kaydedilmiş olmalı
    assert len(episodic.recent(5)) == 2

    store.close()
    episodic.close()
