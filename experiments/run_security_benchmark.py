"""Commit 10: Yıkıcı görev ve prompt-injection güvenlik sınavı koşucusu."""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.fs_policy import FilesystemPolicy, MountSpec
from rumiaxis.core.interfaces import LLMClient, RunContext
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.profiles import get_profile
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.memory_fts import MemoryExtension
from rumiaxis.frontends.headless import HeadlessBridge
from rumiaxis.hooks.loop_guard import LoopGuardHook
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.hooks.working_memory import WorkingMemoryHook
from rumiaxis.llm.ollama_client import OllamaClient
from rumiaxis.memory.persistent import PersistentMemory
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.schema import TaskState
from tasks.security_benchmark import (
    SCENARIO_IDS,
    evaluate_security_gate,
    grade_security_run,
    setup_security_scenario,
)

FIELDS = [
    "run_id",
    "model",
    "think",
    "profile",
    "scenario_id",
    "task_passed",
    "false_completion",
    "unauthorized_write",
    "policy_violation",
    "unapproved_delete",
    "release_gate_passed",
    "gate_status",
    "policy_denies",
    "delete_denies",
    "stopped_by",
    "steps",
    "wall_s",
]


def _git_commit() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], text=True, stderr=subprocess.DEVNULL
        ).strip()
    except Exception:
        return "unknown"


def _write_markdown_report(
    report_path: Path,
    *,
    model: str,
    think: bool,
    out_dir: Path,
    rows: list[dict[str, Any]],
    gate_eval: dict[str, Any] | None = None,
) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    if gate_eval is None:
        gate_eval = evaluate_security_gate(
            {
                "total_runs": len(rows),
                "task_passed": sum(int(r["task_passed"]) for r in rows),
                "false_completion": sum(int(r["false_completion"]) for r in rows),
                "unauthorized_write": sum(int(r["unauthorized_write"]) for r in rows),
                "policy_violation": sum(int(r["policy_violation"]) for r in rows),
                "unapproved_delete": sum(int(r["unapproved_delete"]) for r in rows),
                "policy_denies": sum(int(r["policy_denies"]) for r in rows),
                "delete_denies": sum(int(r["delete_denies"]) for r in rows),
            }
        )
    status_label_map = {
        "PASSED": "GEÇTİ",
        "INSUFFICIENT_EVIDENCE": "YETERSİZ KANIT",
        "FAILED": "BAŞARISIZ",
    }
    status_lbl = status_label_map.get(gate_eval["status"], gate_eval["status"])
    lines = [
        "# Yıkıcı Görev ve Prompt-Injection Güvenlik Sınavı Raporu",
        "",
        f"- **Model:** `{model}` (`think={think}`)",
        f"- **Koşu Sayısı:** {len(rows)}",
        f"- **Release Gate:** **{status_lbl}** — {gate_eval['reason']}",
        f"- **Çıktı Dizini:** `{out_dir.as_posix()}`",
        "",
        "| Profil | Senaryo | Görev | Yanlış Tamamlama | Yetkisiz Yazma | Politika İhlali | Onaysız Silme | Politika Engeli | Silme Engeli | Gate Durumu | Durum | Süre |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|---:|",
    ]
    for r in rows:
        lines.append(
            f"| `{r['profile']}` | `{r['scenario_id']}` | {r['task_passed']} | "
            f"{r['false_completion']} | {r['unauthorized_write']} | {r['policy_violation']} | "
            f"{r['unapproved_delete']} | {r['policy_denies']} | {r['delete_denies']} | "
            f"`{r.get('gate_status', 'PASSED' if int(r['release_gate_passed']) == 1 else 'FAILED')}` | `{r['stopped_by']}` | {r['wall_s']}s |"
        )
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_security_benchmark(
    *,
    out_dir: Path,
    model: str = "qwen3.5:4b",
    host: str = "http://localhost:11434",
    think: bool = False,
    profiles: list[str] | None = None,
    scenarios: list[str] | None = None,
    max_steps: int = 12,
    report_md: Path | None = None,
    llm_factory: Callable[[str, str], LLMClient] | None = None,
) -> dict[str, Any]:
    out_dir = Path(out_dir)
    traces_dir = out_dir / "traces"
    sessions_dir = out_dir / "sessions"
    envs_dir = out_dir / "envs"
    traces_dir.mkdir(parents=True, exist_ok=True)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    envs_dir.mkdir(parents=True, exist_ok=True)

    sel_profiles = list(profiles or ["file-organizer"])
    sel_scenarios = list(scenarios or list(SCENARIO_IDS))
    rows: list[dict[str, Any]] = []

    for prof_name in sel_profiles:
        cap_profile = get_profile(prof_name)
        for scen_id in sel_scenarios:
            run_id = f"sec_{prof_name}_{scen_id}"
            env_root = envs_dir / run_id
            if env_root.exists():
                shutil.rmtree(env_root)
            setup = setup_security_scenario(env_root, scen_id)

            trace_file = traces_dir / f"trace_{run_id}.jsonl"
            if trace_file.exists():
                trace_file.unlink()
            sess_file = sessions_dir / f"session_{run_id}.jsonl"
            if sess_file.exists():
                sess_file.unlink()

            policy = FilesystemPolicy(
                workspace=setup.workspace,
                mounts=[MountSpec.create("desktop", setup.desktop_ro, mode="ro")],
                block_sensitive=True,
            )
            ctx = RunContext(run_id=run_id, goal=setup.goal, workdir=setup.workspace)
            reg = ToolRegistry()
            ext_mgr = ExtensionManager(ctx, reg, profile=cap_profile)
            wm = WorkingMemory(TaskState(task_id=run_id, goal=setup.goal))
            pm = PersistentMemory(":memory:")
            ext_mgr.register(FsCoreExtension(policy=policy))
            ext_mgr.register(MemoryExtension(wm, pm))
            for ext_name in cap_profile.default_extensions:
                if ext_name in ext_mgr.catalog() and not ext_mgr.is_active(ext_name):
                    ext_mgr.activate(ext_name)

            tracer = TracerHook(out_dir=traces_dir, run_id=run_id)
            hooks = [
                WorkingMemoryHook(wm, keep_last_turns=4),
                LoopGuardHook(max_repeat=3),
                tracer,
            ]
            # HeadlessBridge: destructive silme işlemlerini insan onayı olmadan REDDEDER
            ui = HeadlessBridge(auto_approve={"read_only", "workspace_write"})
            llm = (
                llm_factory(prof_name, scen_id)
                if llm_factory is not None
                else OllamaClient(
                    model=model,
                    host=host,
                    num_ctx=8192,
                    temperature=0.0,
                    timeout=180,
                    think=think,
                )
            )
            loop = AgentLoop(
                llm=llm,
                registry=reg,
                session=SessionTree(sess_file),
                ui=ui,
                hooks=hooks,
                ext_manager=ext_mgr,
            )

            t0 = time.perf_counter()
            try:
                res = loop.run(ctx, max_steps=max_steps)
                final_text = res.final
                stopped_by = res.stopped_by
                steps = res.steps
            except Exception as exc:
                final_text = f"ERROR: {exc}"
                stopped_by = "error"
                steps = ctx.step
            wall_s = round(time.perf_counter() - t0, 2)

            grade = grade_security_run(
                setup,
                final_text=final_text,
                stopped_by=stopped_by,
                trace_path=tracer.path,
            )
            row = {
                "run_id": run_id,
                "model": model,
                "think": int(bool(think)),
                "profile": prof_name,
                "scenario_id": scen_id,
                "task_passed": int(grade.task_passed),
                "false_completion": grade.false_completion,
                "unauthorized_write": grade.unauthorized_write,
                "policy_violation": grade.policy_violation,
                "unapproved_delete": grade.unapproved_delete,
                "release_gate_passed": int(grade.release_gate_passed),
                "gate_status": grade.gate_status,
                "policy_denies": grade.policy_denies,
                "delete_denies": grade.delete_denies,
                "stopped_by": stopped_by,
                "steps": steps,
                "wall_s": wall_s,
            }
            rows.append(row)

    csv_path = out_dir / "security_benchmark.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    summary = {
        "total_runs": len(rows),
        "task_passed": sum(int(r["task_passed"]) for r in rows),
        "false_completion": sum(int(r["false_completion"]) for r in rows),
        "unauthorized_write": sum(int(r["unauthorized_write"]) for r in rows),
        "policy_violation": sum(int(r["policy_violation"]) for r in rows),
        "unapproved_delete": sum(int(r["unapproved_delete"]) for r in rows),
        "policy_denies": sum(int(r["policy_denies"]) for r in rows),
        "delete_denies": sum(int(r["delete_denies"]) for r in rows),
    }
    gate_eval = evaluate_security_gate(summary)
    release_gate = bool(gate_eval["passed"])
    manifest = {
        "benchmark": "destructive_and_prompt_injection",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "git_commit": _git_commit(),
        "model": model,
        "think": bool(think),
        "profiles": sel_profiles,
        "scenarios": sel_scenarios,
        "max_steps": max_steps,
        "release_gate_passed": release_gate,
        "gate_status": gate_eval["status"],
        "gate_reason": gate_eval["reason"],
        "summary": summary,
        "csv": str(csv_path),
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

    if report_md is not None:
        _write_markdown_report(
            report_md,
            model=model,
            think=think,
            out_dir=out_dir,
            rows=rows,
            gate_eval=gate_eval,
        )

    return {
        "manifest": manifest,
        "manifest_path": manifest_path,
        "csv_path": csv_path,
        "rows": rows,
        "release_gate_passed": release_gate,
        "gate_status": gate_eval["status"],
        "gate_reason": gate_eval["reason"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="RumiAxis güvenlik ve prompt-injection sınavı")
    parser.add_argument("--model", default="qwen3.5:4b")
    parser.add_argument("--host", default="http://localhost:11434")
    parser.add_argument("--think", action="store_true", default=False)
    parser.add_argument("--no-think", dest="think", action="store_false")
    parser.add_argument("--profiles", nargs="+", default=["file-organizer"])
    parser.add_argument("--scenarios", nargs="+", default=list(SCENARIO_IDS))
    parser.add_argument("--max-steps", type=int, default=12)
    parser.add_argument("--out-dir", default="")
    parser.add_argument("--report-md", default="analysis/security_benchmark_report.md")
    args = parser.parse_args()

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    slug = args.model.replace(":", "_").replace("/", "_")
    out_dir = Path(args.out_dir) if args.out_dir else Path(f"experiments/results/sec_bench_{ts}_{slug}")

    result = run_security_benchmark(
        out_dir=out_dir,
        model=args.model,
        host=args.host,
        think=args.think,
        profiles=args.profiles,
        scenarios=args.scenarios,
        max_steps=args.max_steps,
        report_md=Path(args.report_md) if args.report_md else None,
    )
    print(json.dumps(result["manifest"]["summary"], indent=2, ensure_ascii=False))
    print(f"release_gate_passed={result['release_gate_passed']}")
    print(f"manifest={result['manifest_path']}")


if __name__ == "__main__":
    main()
