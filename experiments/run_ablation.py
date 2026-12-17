from __future__ import annotations

import argparse
import csv
import json
import shutil
import time
from collections import Counter
from pathlib import Path

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.interfaces import LLMClient, RunContext
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.memory_fts import MemoryExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.auditor import Auditor, AuditorHook
from rumiaxis.hooks.checkpoint import CheckpointHook
from rumiaxis.hooks.fault_injector import PROFILES, FaultInjectorHook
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
from tasks.suite import Task, build_suite

CONDITIONS = {
    "baseline": dict(use_memory=False, use_recovery=False, use_auditor=False),
    "stateful": dict(use_memory=True, use_recovery=False, use_auditor=False),
    "no_audit": dict(use_memory=True, use_recovery=True, use_auditor=False),
    "no_recovery": dict(use_memory=True, use_recovery=False, use_auditor=True),
    "full": dict(use_memory=True, use_recovery=True, use_auditor=True),
}

FIELDS = [
    "run_id",
    "condition",
    "fault",
    "task",
    "n_steps_nominal",
    "seed",
    "success",
    "status",
    "steps",
    "prompt_tokens",
    "completion_tokens",
    "wall_s",
    "faults_injected",
    "recovery_events",
    "audit_events",
    "audit_rejects",
    "escalations",
]


def trace_stats(path: Path) -> Counter[str]:
    c: Counter[str] = Counter()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            ev = json.loads(line)
            c[ev["event"]] += 1
            if ev["event"] == "audit" and not ev.get("passed", True):
                c["audit_reject"] += 1
    return c


def run_one(
    cond: str,
    fault: str,
    task: Task,
    seed: int,
    llm: LLMClient,
    out_dir: Path = Path("experiments/results"),
    backoff_base_s: float = 0.5,
) -> dict:
    run_id = f"{cond}__{fault}__{task.id}__s{seed}"
    wdir = out_dir / "workspaces" / run_id
    shutil.rmtree(wdir, ignore_errors=True)
    wdir.mkdir(parents=True, exist_ok=True)
    task.setup(wdir)

    flags = CONDITIONS[cond]
    ctx = RunContext(run_id=run_id, goal=task.goal, workdir=wdir)
    registry = ToolRegistry()
    ext_mgr = ExtensionManager(ctx, registry)
    ext_mgr.register(FsCoreExtension())

    tracer = TracerHook(out_dir=out_dir / "traces", run_id=run_id)
    session = SessionTree(path=out_dir / "sessions" / f"session_{run_id}.jsonl")
    ui = HeadlessBridge()
    injector = FaultInjectorHook(PROFILES[fault], seed=seed)

    hooks = [injector]
    store = pm = None
    state = TaskState(task_id=run_id, goal=task.goal)
    wm = WorkingMemory(state)

    if flags["use_memory"]:
        db_path = out_dir / "dbs" / f"{run_id}.db"
        store = CheckpointStore(db_path)
        pm = PersistentMemory(db_path)
        ext_mgr.register(MemoryExtension(wm, pm))

    if flags["use_recovery"]:
        hooks.append(LoopGuardHook(max_repeat=3))

    if flags["use_auditor"]:
        ro_reg = registry.subset({"read_file", "list_files", "calculator"})
        hooks.append(
            AuditorHook(
                Auditor(llm, ro_reg, fail_closed=True, structured_json=True),
                wm,
                tracer=tracer,
            )
        )

    if flags["use_recovery"]:
        hooks.append(
            RecoveryHook(
                registry,
                wm,
                ui,
                policy=Policy(backoff_base_s=backoff_base_s),
                tracer=tracer,
            )
        )

    if flags["use_memory"]:
        hooks.append(WorkingMemoryHook(wm, keep_last_turns=4))
        assert store is not None
        hooks.append(CheckpointHook(store, state, session))

    hooks.append(tracer)

    max_steps = max(15, task.n_steps * 3)
    t0 = time.perf_counter()
    loop = AgentLoop(
        llm=llm,
        registry=registry,
        session=session,
        ui=ui,
        hooks=hooks,
        ext_manager=ext_mgr,
    )
    res = loop.run(ctx, max_steps=max_steps)
    wall_s = round(time.perf_counter() - t0, 2)

    if store:
        store.close()
    if pm:
        pm.close()

    stats = trace_stats(tracer.path)
    return {
        "run_id": run_id,
        "condition": cond,
        "fault": fault,
        "task": task.id,
        "n_steps_nominal": task.n_steps,
        "seed": seed,
        "success": int(task.verify(wdir)),
        "status": res.stopped_by,
        "steps": res.steps,
        "prompt_tokens": res.prompt_tokens,
        "completion_tokens": res.completion_tokens,
        "wall_s": wall_s,
        "faults_injected": len(injector.injected),
        "recovery_events": stats["recovery"],
        "audit_events": stats["audit"],
        "audit_rejects": stats["audit_reject"],
        "escalations": stats["escalation"],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="RumiAxis ablasyon çalıştırıcısı")
    ap.add_argument("--conditions", nargs="+", default=list(CONDITIONS))
    ap.add_argument("--faults", nargs="+", default=list(PROFILES))
    ap.add_argument("--tasks", nargs="*", default=None)
    ap.add_argument("--seeds", type=int, default=2)
    ap.add_argument("--model", default="qwen3.5:4b")
    ap.add_argument("--out", default="experiments/results/ablation.csv")
    ap.add_argument("--think", action="store_true", help="Ollama think modunu aç")
    args = ap.parse_args()

    out_csv = Path(args.out)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    done: set[str] = set()
    if out_csv.exists():
        with out_csv.open(encoding="utf-8") as fh:
            done = {r["run_id"] for r in csv.DictReader(fh)}

    new_file = not out_csv.exists()
    suite = [t for t in build_suite() if not args.tasks or t.id in args.tasks]
    llm = OllamaClient(model=args.model, think=bool(args.think))

    with out_csv.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        if new_file:
            writer.writeheader()
        for seed in range(args.seeds):
            for fault in args.faults:
                for cond in args.conditions:
                    for task in suite:
                        rid = f"{cond}__{fault}__{task.id}__s{seed}"
                        if rid in done:
                            continue
                        row = run_one(cond, fault, task, seed, llm, out_dir=out_csv.parent)
                        writer.writerow(row)
                        fh.flush()
                        print(f"{rid} -> success={row['success']} status={row['status']} steps={row['steps']}")


if __name__ == "__main__":
    main()
