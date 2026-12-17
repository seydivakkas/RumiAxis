from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.interfaces import RunContext
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.memory_fts import MemoryExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.auditor import Auditor, AuditorHook
from rumiaxis.hooks.checkpoint import CheckpointHook
from rumiaxis.hooks.loop_guard import LoopGuardHook
from rumiaxis.hooks.recovery import RecoveryHook
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.hooks.working_memory import WorkingMemoryHook
from rumiaxis.llm.ollama_client import OllamaClient
from rumiaxis.memory.persistent import PersistentMemory
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.recovery.strategies import Policy
from rumiaxis.state.checkpoint import CheckpointStore
from rumiaxis.state.schema import TaskState


def main() -> None:
    if len(sys.argv) < 3:
        print("Kullanım: python experiments/run_recovering.py <task_id> <hedef>")
        sys.exit(1)

    task_id, goal = sys.argv[1], sys.argv[2]
    cfg = yaml.safe_load(Path("configs/full.yaml").read_text(encoding="utf-8"))
    db_path = Path(cfg["storage"]["db_path"])
    sessions_dir = Path(cfg["storage"]["sessions_dir"])
    traces_dir = Path(cfg["storage"]["traces_dir"])

    store = CheckpointStore(db_path)
    pm = PersistentMemory(db_path)
    tracer = TracerHook(out_dir=traces_dir, run_id=task_id)
    session = SessionTree(path=sessions_dir / f"session_{task_id}.jsonl")

    state = store.load_latest(task_id)
    if state is not None:
        tracer.log("resume", step=state.step, head_node_id=state.head_node_id)
        if state.head_node_id and state.head_node_id in session.nodes:
            session.checkout(state.head_node_id)
    else:
        state = TaskState(task_id=task_id, goal=goal)

    ctx = RunContext(
        run_id=task_id,
        goal=state.goal,
        workdir=Path("workspace"),
        step=state.step,
        status=state.status,
        prompt_tokens=state.prompt_tokens,
        completion_tokens=state.completion_tokens,
    )

    wm = WorkingMemory(state)
    registry = ToolRegistry()
    ext_mgr = ExtensionManager(ctx, registry)
    ext_mgr.register(FsCoreExtension())
    ext_mgr.register(MemoryExtension(wm, pm))

    ui = HeadlessBridge(auto_approve=set(cfg["ui"]["auto_approve"]))
    m = cfg["model"]
    llm = OllamaClient(
        model=m["name"],
        host=m["host"],
        num_ctx=m["num_ctx"],
        temperature=m["temperature"],
        timeout=m["timeout"],
    )

    hooks = []
    rec_cfg = cfg["recovery"]
    aud_cfg = cfg["auditor"]
    if rec_cfg["enabled"]:
        hooks.append(LoopGuardHook(max_repeat=rec_cfg["max_repeat"]))
    if aud_cfg["enabled"]:
        ro_reg = registry.subset(set(aud_cfg["readonly_tools"]))
        auditor = Auditor(llm, ro_reg, max_steps=aud_cfg["max_steps"])
        hooks.append(AuditorHook(auditor, wm, tracer=tracer))
    if rec_cfg["enabled"]:
        policy = Policy(
            max_transient_retries=rec_cfg["max_transient_retries"],
            max_schema_retries=rec_cfg["max_schema_retries"],
            max_logic_retries=rec_cfg["max_logic_retries"],
            max_replans=rec_cfg["max_replans"],
            backoff_base_s=rec_cfg["backoff_base_s"],
        )
        hooks.append(RecoveryHook(registry, wm, ui, policy=policy, tracer=tracer))

    # WorkingMemory -> Checkpoint -> Tracer her zaman kurtarma sonrası sonucu görür
    hooks.extend(
        [
            WorkingMemoryHook(wm, keep_last_turns=cfg["memory"]["keep_last_turns"]),
            CheckpointHook(store, state, session),
            tracer,
        ]
    )

    loop = AgentLoop(
        llm=llm,
        registry=registry,
        session=session,
        ui=ui,
        hooks=hooks,
        ext_manager=ext_mgr,
    )
    res = loop.run(ctx, max_steps=cfg["loop"]["max_steps"])
    print(json.dumps(res.__dict__, ensure_ascii=False, indent=2))
    print("iz:", tracer.path)


if __name__ == "__main__":
    main()
