from pathlib import Path

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.interfaces import LLMResponse, RunContext, ToolCall
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.memory_fts import MemoryExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.checkpoint import CheckpointHook
from rumiaxis.hooks.working_memory import WorkingMemoryHook
from rumiaxis.memory.persistent import PersistentMemory
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.checkpoint import CheckpointStore
from rumiaxis.state.schema import TaskState


class FakeLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.seen_messages: list[list[dict]] = []

    def chat(self, messages, tools=None) -> LLMResponse:
        self.seen_messages.append(messages)
        return self._responses.pop(0)


def test_checkpoint_save_resume_rollback(tmp_path: Path):
    store = CheckpointStore(tmp_path / "ckpt.db")
    for step in (1, 2, 3):
        store.save(TaskState(task_id="t1", goal="g", step=step))
    assert store.load_latest("t1").step == 3
    assert store.list_steps("t1") == [1, 2, 3]

    rolled = store.rollback("t1", 1)
    assert rolled is not None and rolled.step == 1
    assert store.list_steps("t1") == [1]
    store.close()


def test_persistent_memory_fts5_and_delete_sync(tmp_path: Path):
    pm = PersistentMemory(tmp_path / "mem.db")
    mid = pm.add("Kullanıcı CSV çıktısını tercih ediyor", task_id="t1")
    assert pm.search("CSV tercih")
    assert pm.search("!!!") == []

    pm.delete(mid)
    assert pm.search("CSV") == []
    pm.close()


def test_working_memory_turn_safe_slicing():
    state = TaskState(task_id="t1", goal="test")
    wm = WorkingMemory(state)
    hook = WorkingMemoryHook(wm, keep_last_turns=2)
    ctx = RunContext(run_id="t1", goal="test", workdir=Path("."))

    msgs = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "başla"},
        {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "a", "arguments": {}}}]},
        {"role": "tool", "tool_name": "a", "content": "sonuç a"},
        {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "b", "arguments": {}}}]},
        {"role": "tool", "tool_name": "b", "content": "sonuç b"},
        {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "c", "arguments": {}}}]},
        {"role": "tool", "tool_name": "c", "content": "sonuç c"},
    ]
    pruned = hook.before_llm(ctx, msgs)
    assert pruned[0]["role"] == "system"
    assert "--- DURUM ---" in pruned[0]["content"]
    # Son 2 tur = (assistant b + tool b) ve (assistant c + tool c) -> yetim tool yok
    roles = [m["role"] for m in pruned[1:]]
    assert roles == ["assistant", "tool", "assistant", "tool"]


def test_stateful_loop_checkpoint_and_resume(tmp_path: Path):
    db = tmp_path / "rumiaxis.db"
    sess_path = tmp_path / "session_t9.jsonl"
    ws = tmp_path / "ws"

    # 1. Çalıştırma: max_steps=1 ile yarıda kesilir (plan + remember kaydeder)
    store1 = CheckpointStore(db)
    pm1 = PersistentMemory(db)
    st1 = TaskState(task_id="t9", goal="plan yap ve hatırla")
    wm1 = WorkingMemory(st1)
    ctx1 = RunContext(run_id="t9", goal=st1.goal, workdir=ws)
    reg1 = ToolRegistry()
    mgr1 = ExtensionManager(ctx1, reg1)
    mgr1.register(FsCoreExtension())
    mgr1.register(MemoryExtension(wm1, pm1))
    sess1 = SessionTree(path=sess_path)

    llm1 = FakeLLM(
        [
            LLMResponse(
                "",
                [
                    ToolCall("set_plan", {"subtasks": ["bilgiyi kaydet", "bitir"]}),
                    ToolCall("remember", {"text": "RumiAxis 8GB VRAM için optimize"}),
                ],
                20,
                10,
            )
        ]
    )
    loop1 = AgentLoop(
        llm1,
        reg1,
        sess1,
        HeadlessBridge(),
        hooks=[WorkingMemoryHook(wm1), CheckpointHook(store1, st1, sess1)],
        ext_manager=mgr1,
    )
    res1 = loop1.run(ctx1, max_steps=1)
    assert res1.stopped_by == "max_steps"
    assert store1.load_latest("t9").step == 1
    assert len(store1.load_latest("t9").plan) == 2

    # 2. Çalıştırma: SQLite + SessionTree üzerinden kaldığı yerden devam eder
    st2 = store1.load_latest("t9")
    st2.status = "running"
    wm2 = WorkingMemory(st2)
    ctx2 = RunContext(
        run_id="t9",
        goal=st2.goal,
        workdir=ws,
        step=st2.step,
        status="running",
        prompt_tokens=st2.prompt_tokens,
        completion_tokens=st2.completion_tokens,
    )
    reg2 = ToolRegistry()
    mgr2 = ExtensionManager(ctx2, reg2)
    mgr2.register(FsCoreExtension())
    mgr2.register(MemoryExtension(wm2, pm1))
    sess2 = SessionTree(path=sess_path)

    llm2 = FakeLLM(
        [
            LLMResponse("", [ToolCall("recall", {"query": "VRAM"})], 15, 5),
            LLMResponse("Bellekten doğrulandı ve tamamlandı.", [], 18, 8),
        ]
    )
    loop2 = AgentLoop(
        llm2,
        reg2,
        sess2,
        HeadlessBridge(),
        hooks=[WorkingMemoryHook(wm2), CheckpointHook(store1, st2, sess2)],
        ext_manager=mgr2,
    )
    res2 = loop2.run(ctx2, max_steps=5)
    assert res2.stopped_by == "done"
    assert res2.steps == 3
    assert "Bellekten doğrulandı" in res2.final
    assert store1.load_latest("t9").status == "done"
    store1.close()
    pm1.close()
