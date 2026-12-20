from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from rumiaxis.core.profiles import list_profiles
from rumiaxis.core.recipes import load_recipes


def summarize_experiment_csv(csv_path: Path) -> dict[str, Any] | None:
    if not csv_path.is_file():
        return None
    try:
        with csv_path.open("r", encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
    except Exception:
        return None
    if not rows:
        return None

    by_cond: dict[str, dict[str, Any]] = {}
    total_ok = 0
    total_fault_exp = 0
    total_fault_ok = 0
    unique_seeds: set[str] = set()

    for r in rows:
        cond = str(r.get("condition") or r.get("profile") or "default").strip()
        ok = str(
            r.get("success") or r.get("full_pass") or r.get("task_passed") or "0"
        ).strip() in ("1", "true", "True")
        seed_val = str(r.get("seed") or "").strip()
        if seed_val:
            unique_seeds.add(seed_val)
        faults = 0
        try:
            faults = int(float(r.get("faults_injected") or 0))
        except ValueError:
            faults = 0
        steps = 0.0
        try:
            steps = float(r.get("steps") or 0)
        except ValueError:
            steps = 0.0
        wall_s = 0.0
        try:
            wall_s = float(r.get("wall_s") or 0)
        except ValueError:
            wall_s = 0.0
        ptok = 0.0
        try:
            ptok = float(r.get("prompt_tokens") or 0)
        except ValueError:
            ptok = 0.0

        bucket = by_cond.setdefault(
            cond,
            {
                "condition": cond,
                "runs": 0,
                "success": 0,
                "fault_exposed": 0,
                "fault_exposed_success": 0,
                "_steps_sum": 0.0,
                "_wall_sum": 0.0,
                "_tok_sum": 0.0,
            },
        )
        bucket["runs"] += 1
        if ok:
            bucket["success"] += 1
            total_ok += 1
        if faults > 0:
            bucket["fault_exposed"] += 1
            total_fault_exp += 1
            if ok:
                bucket["fault_exposed_success"] += 1
                total_fault_ok += 1
        bucket["_steps_sum"] += steps
        bucket["_wall_sum"] += wall_s
        bucket["_tok_sum"] += ptok

    cond_list: list[dict[str, Any]] = []
    min_cond_runs = min((b["runs"] for b in by_cond.values()), default=0)
    for b in by_cond.values():
        n = max(1, b["runs"])
        fe = b["fault_exposed"]
        cond_list.append(
            {
                "condition": b["condition"],
                "runs": b["runs"],
                "success": b["success"],
                "success_rate": round(b["success"] / n, 3),
                "fault_exposed": fe,
                "fault_exposed_success": b["fault_exposed_success"],
                "fault_exposed_rate": round(b["fault_exposed_success"] / fe, 3) if fe else None,
                "avg_steps": round(b["_steps_sum"] / n, 1),
                "avg_wall_s": round(b["_wall_sum"] / n, 1),
                "avg_prompt_tokens": int(round(b["_tok_sum"] / n)),
                "sample_sufficient": b["runs"] >= 3,
            }
        )

    seeds_count = len(unique_seeds)
    sample_warning = ""
    if min_cond_runs < 3:
        sample_warning = (
            f"Yetersiz örneklem (koşul başına min n={min_cond_runs}<3); "
            "Wilson %95 GA / istatistiksel anlamlılık iddia edilemez."
        )
    elif seeds_count > 0 and seeds_count < 3:
        sample_warning = (
            f"Tekil/az tohumlu deney (seeds={seeds_count}<3); "
            "sonuçlar pilot niteliğindedir."
        )

    return {
        "file": csv_path.name,
        "total_runs": len(rows),
        "success": total_ok,
        "success_rate": round(total_ok / len(rows), 3),
        "fault_exposed": total_fault_exp,
        "fault_exposed_success": total_fault_ok,
        "unique_seeds": seeds_count,
        "sample_sufficient": not bool(sample_warning),
        "sample_warning": sample_warning,
        "conditions": cond_list,
    }


def get_experiments_summary(
    root: Path,
    cfg: dict[str, Any],
    *,
    default_model: str,
    num_ctx: int,
    shell_docker_image: str | None,
    allow_host_shell: bool,
    triggers_count: int,
    trigger_scheduler_running: bool,
    trigger_poll_interval_s: float,
    mcp_configs: list[dict[str, Any]],
) -> dict[str, Any]:
    """experiments/results/ altındaki gerçek CSV ve manifest.json çıktıları ile canlı yetenekleri döner."""
    results_dir = (root / "experiments" / "results").resolve()
    manifests: list[dict[str, Any]] = []
    csv_reports: list[dict[str, Any]] = []

    if results_dir.is_dir():
        for fp in sorted(results_dir.glob("*.csv"), key=lambda p: p.stat().st_mtime, reverse=True):
            summary = summarize_experiment_csv(fp)
            if summary:
                csv_reports.append(summary)

        for mpath in sorted(
            results_dir.glob("*/manifest.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        ):
            try:
                raw = json.loads(mpath.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(raw, dict):
                continue
            csv_rel = raw.get("output_csv") or raw.get("csv") or ""
            csv_summary = None
            if csv_rel:
                cand = Path(str(csv_rel))
                if not cand.is_absolute():
                    cand = (root / cand).resolve()
                if not cand.is_file():
                    cand = (mpath.parent / Path(str(csv_rel)).name).resolve()
                csv_summary = summarize_experiment_csv(cand)

            kind = "security" if raw.get("benchmark") else "ablation"
            gate_passed = raw.get("release_gate_passed")
            gate_status = raw.get("gate_status") or ""
            gate_reason = raw.get("gate_reason") or ""
            if kind == "security" and isinstance(raw.get("summary"), dict):
                from tasks.security_benchmark import evaluate_security_gate

                g_eval = evaluate_security_gate(raw["summary"])
                gate_passed = bool(g_eval["passed"])
                gate_status = str(g_eval["status"])
                gate_reason = str(g_eval["reason"])

            task_seeds = list(raw.get("task_seeds") or [])
            sample_warning = ""
            if kind == "ablation":
                if task_seeds and len(task_seeds) < 3:
                    sample_warning = (
                        f"Yetersiz tohum sayısı (seeds={len(task_seeds)}<3); "
                        "istatistiksel anlamlılık / Wilson %95 GA iddia edilemez."
                    )
                elif csv_summary and csv_summary.get("sample_warning"):
                    sample_warning = str(csv_summary["sample_warning"])

            manifests.append(
                {
                    "name": mpath.parent.name,
                    "kind": kind,
                    "benchmark": raw.get("benchmark") or "",
                    "created_at": str(raw.get("created_at") or ""),
                    "git_commit": str(raw.get("git_commit") or "")[:10],
                    "model": str(raw.get("model") or ""),
                    "think": raw.get("think"),
                    "tasks": list(raw.get("tasks") or raw.get("scenarios") or []),
                    "conditions": list(raw.get("conditions") or raw.get("profiles") or []),
                    "task_seeds": task_seeds,
                    "release_gate_passed": gate_passed,
                    "gate_status": gate_status,
                    "gate_reason": gate_reason,
                    "sample_warning": sample_warning,
                    "summary": raw.get("summary"),
                    "csv_summary": csv_summary,
                }
            )

    fs_cfg = cfg.get("filesystem") or {}
    mounts = list(fs_cfg.get("mounts") or [])
    sandbox_mode = (
        f"docker ({shell_docker_image})"
        if shell_docker_image
        else ("host (açık)" if allow_host_shell else "kapalı (güvenli varsayılan)")
    )
    live_caps = {
        "default_model": default_model,
        "num_ctx": num_ctx,
        "sandbox_mode": sandbox_mode,
        "docker_image": shell_docker_image,
        "allow_host_shell": allow_host_shell,
        "block_sensitive": bool(fs_cfg.get("block_sensitive", True)),
        "mounts": [
            {"name": m.get("name"), "path": m.get("path"), "mode": m.get("mode", "ro")}
            for m in mounts
            if isinstance(m, dict)
        ],
        "mcp_servers": [str(m.get("name", "")) for m in mcp_configs if m.get("name")],
        "profiles": [p["name"] for p in list_profiles()],
        "recipes_count": len(load_recipes(root)),
        "triggers_count": triggers_count,
        "trigger_scheduler_running": bool(trigger_scheduler_running),
        "trigger_poll_interval_s": float(trigger_poll_interval_s),
        "budgets": dict(cfg.get("budgets") or {}),
    }

    return {
        "live_capabilities": live_caps,
        "manifests": manifests,
        "csv_reports": csv_reports,
    }
