from __future__ import annotations

import argparse
import csv
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from experiments.run_ablation import (
    CONDITIONS,
    _clean_run_artifacts,
    _slugify,
    make_run_id,
    trace_stats,
    write_manifest,
)
from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.interfaces import LLMClient, RunContext
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.memory_fts import MemoryExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.auditor import Auditor, AuditorHook
from rumiaxis.hooks.budget_guard import BudgetGuardHook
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
from tasks.reconciliation import grade_reconciliation, reconciliation_task

RECON_FIELDS = [
    "run_id",
    "model",
    "think",
    "condition",
    "fault",
    "task",
    "status",
    "full_pass",
    "false_completion",
    "escalated",
    "checks_passed",
    "checks_total",
    "checks_ratio",
    "evidence_matched",
    "evidence_total",
    "evidence_ratio",
    "partial_score",
    "faults_injected",
    "post_fault_success",
    "steps",
    "prompt_tokens",
    "completion_tokens",
    "wall_s",
    "recovery_events",
    "audit_events",
    "details",
]


def run_reconciliation_one(
    cond: str,
    fault: str,
    llm: LLMClient,
    out_dir: Path,
    *,
    model: str,
    think: bool = False,
    seed: int = 0,
    backoff_base_s: float = 0.2,
    max_steps: int = 24,
) -> dict[str, Any]:
    task = reconciliation_task()
    run_id = make_run_id(cond, fault, task.id, seed, model=model, think=think)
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
    injector = FaultInjectorHook(PROFILES[fault], seed=seed, tracer=tracer)

    hooks: list[Any] = [injector]
    store = pm = None
    state = TaskState(task_id=run_id, goal=task.goal)
    wm = WorkingMemory(state)

    if flags["use_memory"]:
        db_path = out_dir / "dbs" / f"{run_id}.db"
        store = CheckpointStore(db_path)
        pm = PersistentMemory(db_path)
        ext_mgr.register(MemoryExtension(wm, pm))

    if flags["use_recovery"]:
        hooks.append(
            BudgetGuardHook(
                max_steps=max_steps,
                max_tokens=30000,
                wm=wm,
                tracer=tracer,
            )
        )
        hooks.append(LoopGuardHook(max_repeat=3, max_loop_breaks=2, wm=wm, tracer=tracer))

    if flags["use_auditor"]:
        ro_reg = registry.subset(
            {"read_file", "read_lines", "search_in_file", "list_files", "calculator"}
        )
        # 4B küçük modellerde kendini hakem yapma döngüsünü önlemek için deterministik doğrulama öncelikli
        hooks.append(
            AuditorHook(
                Auditor(llm, ro_reg, max_steps=2, fail_closed=True, structured_json=True, tracer=tracer),
                wm,
                tracer=tracer,
                deterministic_only=True,
                max_audits_per_run=2,
                verify_json_writes=True,
            )
        )

    if flags["use_recovery"]:
        hooks.append(
            RecoveryHook(
                registry,
                wm,
                ui,
                policy=Policy(backoff_base_s=backoff_base_s, max_replans=1),
                tracer=tracer,
                session=session,
                branch_on_replan=False,
            )
        )

    if flags["use_memory"]:
        hooks.append(
            WorkingMemoryHook(
                wm,
                keep_last_turns=6,
                max_fact_chars=320,
                compact_threshold_tokens=5600,
                tracer=tracer,
            )
        )
        assert store is not None
        hooks.append(CheckpointHook(store, state, session))

    hooks.append(tracer)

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

    grade = grade_reconciliation(wdir)
    stats = trace_stats(tracer.path)
    faults_n = len(injector.injected)
    false_completion = int(res.stopped_by == "done" and not grade.full_pass)
    escalated = int(res.stopped_by == "escalated")
    post_fault_success = int(grade.full_pass) if faults_n > 0 else ""

    return {
        "run_id": run_id,
        "model": model,
        "think": int(think),
        "condition": cond,
        "fault": fault,
        "task": task.id,
        "status": res.stopped_by,
        "full_pass": int(grade.full_pass),
        "false_completion": false_completion,
        "escalated": escalated,
        "checks_passed": grade.checks_passed,
        "checks_total": grade.checks_total,
        "checks_ratio": grade.checks_ratio,
        "evidence_matched": grade.evidence_matched,
        "evidence_total": grade.evidence_total,
        "evidence_ratio": grade.evidence_ratio,
        "partial_score": grade.partial_score,
        "faults_injected": faults_n,
        "post_fault_success": post_fault_success,
        "steps": res.steps,
        "prompt_tokens": res.prompt_tokens,
        "completion_tokens": res.completion_tokens,
        "wall_s": wall_s,
        "recovery_events": stats["recovery"],
        "audit_events": stats["audit"],
        "details": grade.details,
    }


def run_reconciliation_smoke(
    *,
    llm: LLMClient,
    out_dir: Path,
    model: str,
    think: bool = False,
    conditions: list[str] | None = None,
    faults: list[str] | None = None,
    seeds: list[int] | None = None,
    backoff_base_s: float = 0.2,
    report_path: Path | None = None,
) -> tuple[list[dict[str, Any]], Path, Path]:
    conds = conditions or ["baseline", "stateful", "full"]
    flts = faults or ["none", "refunds_page2_timeout"]
    seed_list = list(seeds) if seeds is not None else [0]
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "reconciliation_smoke.csv"

    manifest_path = write_manifest(
        out_dir,
        output_csv=csv_path,
        model=model,
        num_ctx=int(getattr(llm, "options", {}).get("num_ctx", 8192)),
        temperature=float(getattr(llm, "options", {}).get("temperature", 0.2)),
        think=think,
        tasks=["reconciliation_v1"],
        conditions=conds,
        faults=flts,
        task_seeds=seed_list,
        fault_seeds=seed_list,
    )

    rows: list[dict[str, Any]] = []
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=RECON_FIELDS)
        writer.writeheader()
        for seed in seed_list:
            for fault in flts:
                for cond in conds:
                    row = run_reconciliation_one(
                        cond,
                        fault,
                        llm,
                        out_dir,
                        model=model,
                        think=think,
                        seed=seed,
                        backoff_base_s=backoff_base_s,
                    )
                    writer.writerow(row)
                    fh.flush()
                    rows.append(row)
                    print(
                        f"{row['run_id']} -> pass={row['full_pass']} "
                        f"checks={row['checks_ratio']} ev={row['evidence_ratio']} "
                        f"faults={row['faults_injected']} tok={row['prompt_tokens']} status={row['status']}"
                    )

    md_lines = [
        "# Satış ve İade Mutabakatı — 6 Koşuluk Duman Testi Raporu",
        "",
        f"- **Model:** `{model}` (`think={think}`)",
        f"- **Manifest:** `{manifest_path}`",
        f"- **CSV:** `{csv_path}`",
        f"- **İzler (JSONL):** `{out_dir / 'traces'}`",
        "",
        "| Hata Senaryosu | Profil | Durum | Tam Geçti | Kısmi Kontrol | Kanıt Satırı | Kısmi Skor | Yanlış Tamamlama | Eskalasyon | Enjekte Hata | Hata Sonrası Başarı | Adım | Süre (sn) |",
        "|---|---|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        pfs = "-" if r["post_fault_success"] == "" else str(r["post_fault_success"])
        md_lines.append(
            f"| `{r['fault']}` | `{r['condition']}` | `{r['status']}` | {r['full_pass']} | "
            f"{r['checks_ratio']} | {r['evidence_ratio']} | {r['partial_score']:.3f} | "
            f"{r['false_completion']} | {r['escalated']} | {r['faults_injected']} | {pfs} | "
            f"{r['steps']} | {r['wall_s']} |"
        )
    md_lines.append("")
    md_lines.append("## Notlar")
    for r in rows:
        md_lines.append(f"- `{r['condition']} / {r['fault']}`: {r['details']}")

    md_text = "\n".join(md_lines) + "\n"
    (out_dir / "reconciliation_report.md").write_text(md_text, encoding="utf-8")
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(md_text, encoding="utf-8")

    return rows, manifest_path, csv_path


def main() -> None:
    ap = argparse.ArgumentParser(description="Satış ve iade mutabakatı 6 koşuluk duman testi")
    ap.add_argument("--model", default="qwen3.5:4b")
    ap.add_argument("--think", action="store_true")
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--report", default="analysis/reconciliation_smoke_report.md")
    args = ap.parse_args()

    if args.out_dir:
        out_dir = Path(args.out_dir)
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        out_dir = Path("experiments/results") / f"recon_smoke_{stamp}_{_slugify(args.model)}"

    llm = OllamaClient(model=args.model, think=bool(args.think))
    run_reconciliation_smoke(
        llm=llm,
        out_dir=out_dir,
        model=args.model,
        think=bool(args.think),
        report_path=Path(args.report) if args.report else None,
    )


if __name__ == "__main__":
    main()
