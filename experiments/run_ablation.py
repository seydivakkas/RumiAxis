from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import subprocess
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
    "model",
    "think",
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


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    return cleaned.strip("_") or "unknown"


def make_run_id(
    cond: str,
    fault: str,
    task_id: str,
    seed: int,
    model: str = "qwen3.5:4b",
    think: bool = False,
) -> str:
    """Model ve think ayarını içeren, çakışmasız koşu kimliği üretir."""
    model_slug = _slugify(model)
    think_tag = "t1" if think else "t0"
    return f"{cond}__{fault}__{task_id}__s{seed}__{model_slug}__{think_tag}"


def enabled_hooks_for(cond: str) -> list[str]:
    flags = CONDITIONS[cond]
    names = ["fault_injector"]
    if flags["use_recovery"]:
        names.append("loop_guard")
    if flags["use_auditor"]:
        names.append("auditor")
    if flags["use_recovery"]:
        names.append("recovery")
    if flags["use_memory"]:
        names.extend(["working_memory", "checkpoint"])
    names.append("tracer")
    return names


def _git_metadata() -> dict[str, Any]:
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        dirty = bool(
            subprocess.check_output(
                ["git", "status", "--porcelain"],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
        )
        return {"git_commit": commit, "git_dirty": dirty}
    except Exception:
        return {"git_commit": "unknown", "git_dirty": None}


def write_manifest(
    run_dir: Path,
    *,
    output_csv: Path,
    model: str,
    num_ctx: int,
    temperature: float,
    think: bool,
    tasks: list[str],
    conditions: list[str],
    faults: list[str],
    task_seeds: list[int],
    fault_seeds: list[int],
) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        **_git_metadata(),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "model": model,
        "num_ctx": num_ctx,
        "temperature": temperature,
        "think": bool(think),
        "tasks": list(tasks),
        "conditions": list(conditions),
        "faults": list(faults),
        "task_seeds": list(task_seeds),
        "fault_seeds": list(fault_seeds),
        "enabled_hooks_by_condition": {c: enabled_hooks_for(c) for c in conditions},
        "output_csv": str(output_csv),
        "run_dir": str(run_dir),
    }
    manifest_path = run_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest_path


def _clean_run_artifacts(out_dir: Path, run_id: str) -> Path:
    """Her koşu öncesinde çalışma klasörü, DB, oturum ve iz dosyasını sıfırlar."""
    wdir = out_dir / "workspaces" / run_id
    shutil.rmtree(wdir, ignore_errors=True)
    wdir.mkdir(parents=True, exist_ok=True)

    for rel in (
        out_dir / "traces" / f"trace_{run_id}.jsonl",
        out_dir / "sessions" / f"session_{run_id}.jsonl",
        out_dir / "dbs" / f"{run_id}.db",
        out_dir / "dbs" / f"{run_id}.db-wal",
        out_dir / "dbs" / f"{run_id}.db-shm",
    ):
        if rel.exists():
            rel.unlink()
    return wdir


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
    model: str | None = None,
    think: bool | None = None,
    fault_seed: int | None = None,
) -> dict:
    eff_model = model if model is not None else str(getattr(llm, "model", "unknown"))
    eff_think = bool(think if think is not None else getattr(llm, "think", False))
    eff_fault_seed = seed if fault_seed is None else fault_seed

    run_id = make_run_id(
        cond, fault, task.id, seed, model=eff_model, think=eff_think
    )
    wdir = _clean_run_artifacts(out_dir, run_id)
    task.setup(wdir)

    flags = CONDITIONS[cond]
    ctx = RunContext(run_id=run_id, goal=task.goal, workdir=wdir)
    registry = ToolRegistry()
    ext_mgr = ExtensionManager(ctx, registry)
    ext_mgr.register(FsCoreExtension())

    tracer = TracerHook(out_dir=out_dir / "traces", run_id=run_id)
    session = SessionTree(path=out_dir / "sessions" / f"session_{run_id}.jsonl")
    ui = HeadlessBridge()
    injector = FaultInjectorHook(PROFILES[fault], seed=eff_fault_seed, tracer=tracer)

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
        ro_reg = registry.subset(
            {"read_file", "read_lines", "search_in_file", "list_files", "calculator"}
        )
        hooks.append(
            AuditorHook(
                Auditor(llm, ro_reg, max_steps=2, fail_closed=True, structured_json=True),
                wm,
                tracer=tracer,
                deterministic_only=True,
                max_audits_per_run=2,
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
        "model": eff_model,
        "think": int(eff_think),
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


def run_ablation_batch(
    *,
    conditions: list[str],
    faults: list[str],
    tasks: list[Task],
    seeds: list[int],
    llm: LLMClient,
    out_csv: Path,
    model: str,
    think: bool,
    num_ctx: int = 8192,
    temperature: float = 0.2,
    backoff_base_s: float = 0.5,
) -> tuple[list[dict], Path]:
    """Toplu ablasyon koşusunu yürütür, manifest.json yazar ve yeni koşulan satırları döndürür."""
    run_dir = out_csv.parent
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = write_manifest(
        run_dir,
        output_csv=out_csv,
        model=model,
        num_ctx=num_ctx,
        temperature=temperature,
        think=think,
        tasks=[t.id for t in tasks],
        conditions=conditions,
        faults=faults,
        task_seeds=list(seeds),
        fault_seeds=list(seeds),
    )

    done: set[str] = set()
    if out_csv.exists():
        with out_csv.open(encoding="utf-8") as fh:
            done = {r["run_id"] for r in csv.DictReader(fh)}

    new_file = not out_csv.exists()
    executed_rows: list[dict] = []
    with out_csv.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        if new_file:
            writer.writeheader()
        for seed in seeds:
            for fault in faults:
                for cond in conditions:
                    for task in tasks:
                        rid = make_run_id(
                            cond, fault, task.id, seed, model=model, think=think
                        )
                        if rid in done:
                            continue
                        row = run_one(
                            cond,
                            fault,
                            task,
                            seed,
                            llm,
                            out_dir=run_dir,
                            backoff_base_s=backoff_base_s,
                            model=model,
                            think=think,
                            fault_seed=seed,
                        )
                        writer.writerow(row)
                        fh.flush()
                        executed_rows.append(row)
                        print(
                            f"{rid} -> success={row['success']} status={row['status']} steps={row['steps']}"
                        )
    return executed_rows, manifest_path


def parse_seeds_arg(raw: str | int | list[int]) -> list[int]:
    """'--seeds 3' (0,1,2) veya '--seeds 0,1,2' biçimlerini tohum listesine çevirir."""
    if isinstance(raw, list):
        return [int(x) for x in raw]
    if isinstance(raw, int):
        return list(range(max(1, raw)))
    s = str(raw).strip()
    if "," in s:
        vals = [int(p.strip()) for p in s.split(",") if p.strip()]
        if not vals:
            raise ValueError("Geçersiz --seeds listesi")
        return vals
    count = max(1, int(s))
    return list(range(count))


def main() -> None:
    ap = argparse.ArgumentParser(description="RumiAxis ablasyon çalıştırıcısı")
    ap.add_argument("--conditions", nargs="+", default=list(CONDITIONS))
    ap.add_argument("--faults", nargs="+", default=list(PROFILES))
    ap.add_argument("--tasks", nargs="*", default=None)
    ap.add_argument(
        "--seeds",
        default="0,1,2",
        help="Tohum sayısı (örn. 3) veya virgüllü tohum listesi (varsayılan: 0,1,2)",
    )
    ap.add_argument("--model", default="qwen3.5:4b")
    ap.add_argument("--num-ctx", type=int, default=8192)
    ap.add_argument("--temperature", type=float, default=0.2)
    ap.add_argument(
        "--out",
        default=None,
        help="Çıktı CSV yolu (boşsa her deney için ayrı zaman damgalı dizin oluşturulur)",
    )
    ap.add_argument("--think", action="store_true", help="Ollama think modunu aç")
    args = ap.parse_args()

    seeds = parse_seeds_arg(args.seeds)
    if args.out:
        out_csv = Path(args.out)
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        tag = f"run_{stamp}_{_slugify(args.model)}_{'t1' if args.think else 't0'}"
        out_csv = Path("experiments/results") / tag / "ablation.csv"

    suite = [t for t in build_suite() if not args.tasks or t.id in args.tasks]
    llm = OllamaClient(
        model=args.model,
        num_ctx=args.num_ctx,
        temperature=args.temperature,
        think=bool(args.think),
    )

    run_ablation_batch(
        conditions=list(args.conditions),
        faults=list(args.faults),
        tasks=suite,
        seeds=seeds,
        llm=llm,
        out_csv=out_csv,
        model=args.model,
        think=bool(args.think),
        num_ctx=args.num_ctx,
        temperature=args.temperature,
    )


if __name__ == "__main__":
    main()
