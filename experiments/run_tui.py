from __future__ import annotations

import uuid
from pathlib import Path

import yaml

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.interfaces import RunContext
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.memory_fts import MemoryExtension
from rumiaxis.extensions.shell_sandbox import ShellSandboxExtension
from rumiaxis.frontends.tui import RichTuiBridge
from rumiaxis.hooks.auditor import Auditor, AuditorHook
from rumiaxis.hooks.checkpoint import CheckpointHook
from rumiaxis.hooks.loop_guard import LoopGuardHook
from rumiaxis.hooks.recovery import RecoveryHook
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.hooks.working_memory import WorkingMemoryHook
from rumiaxis.llm.ollama_client import OllamaClient
from rumiaxis.memory.persistent import PersistentMemory
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.checkpoint import CheckpointStore
from rumiaxis.state.schema import TaskState


def main() -> None:
    cfg = yaml.safe_load(Path("configs/full.yaml").read_text(encoding="utf-8"))
    session_id = uuid.uuid4().hex[:8]
    db_path = Path(cfg["storage"]["db_path"])
    store = CheckpointStore(db_path)
    pm = PersistentMemory(db_path)
    ui = RichTuiBridge(auto_approve={"read_only", "workspace_write"})

    m = cfg["model"]
    llm = OllamaClient(
        model=m["name"],
        host=m["host"],
        num_ctx=m["num_ctx"],
        temperature=m["temperature"],
        timeout=m["timeout"],
    )

    print(f"RumiAxis TUI (oturum={session_id}) — Komutlar: /ext, /exit")
    while True:
        goal = input("\nRumiAxis> ").strip()
        if not goal or goal in ("/exit", "/quit"):
            break

        run_id = f"{session_id}_{uuid.uuid4().hex[:4]}"
        state = TaskState(task_id=run_id, goal=goal)
        wm = WorkingMemory(state)
        ctx = RunContext(run_id=run_id, goal=goal, workdir=Path("workspace"))

        registry = ToolRegistry()
        ext_mgr = ExtensionManager(ctx, registry)
        ext_mgr.register(FsCoreExtension())
        ext_mgr.register(MemoryExtension(wm, pm))
        ext_mgr.register(ShellSandboxExtension())  # progressive disclosure

        if goal == "/ext":
            print(ext_mgr.system_prompt_block())
            continue

        tracer = TracerHook(out_dir=Path(cfg["storage"]["traces_dir"]), run_id=run_id)
        session = SessionTree(path=Path(cfg["storage"]["sessions_dir"]) / f"session_{run_id}.jsonl")
        ro_reg = registry.subset({"read_file", "list_files", "calculator"})

        hooks = [
            LoopGuardHook(max_repeat=3),
            AuditorHook(Auditor(llm, ro_reg), wm, tracer=tracer),
            RecoveryHook(registry, wm, ui, tracer=tracer),
            WorkingMemoryHook(wm, keep_last_turns=4),
            CheckpointHook(store, state, session),
            tracer,
        ]
        loop = AgentLoop(llm, registry, session, ui, hooks=hooks, ext_manager=ext_mgr)
        res = loop.run(ctx, max_steps=cfg["loop"]["max_steps"])
        print(f"--- Durum: {res.stopped_by} | Adım: {res.steps} | Token: {res.prompt_tokens}+{res.completion_tokens} ---")

    store.close()
    pm.close()


if __name__ == "__main__":
    main()
