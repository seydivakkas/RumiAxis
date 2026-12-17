from __future__ import annotations

import json
import math
import sys
from collections import Counter
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd


def wilson(k: float, n: float, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1.0 + z * z / n
    c = (p + z * z / (2.0 * n)) / d
    h = z * math.sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def classify_failure(row: pd.Series, traces_dir: Path) -> str:
    if row["success"]:
        return "success"
    if row["status"] == "done":
        return "false_completion"
    if row["status"] == "escalated":
        return "escalated"

    # Düzeltme: TracerHook dosyaları trace_{run_id}.jsonl olarak kaydeder
    tp = traces_dir / f"trace_{row['run_id']}.jsonl"
    calls: Counter[tuple[str, str]] = Counter()
    if tp.exists():
        for line in tp.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            ev = json.loads(line)
            if ev.get("event") == "tool_call":
                calls[(ev["name"], json.dumps(ev.get("arguments"), sort_keys=True))] += 1
    return "loop" if calls and max(calls.values()) > 3 else "stall_max_steps"


def analyze_csv(
    csv_path: Path | str,
    out_dir: Path | str = "analysis",
    traces_dir: Path | str | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    csv_path = Path(csv_path)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    t_dir = Path(traces_dir) if traces_dir else csv_path.parent / "traces"

    df = pd.read_csv(csv_path)
    summary = (
        df.groupby(["fault", "condition"])
        .agg(
            runs=("success", "size"),
            success=("success", "sum"),
            steps=("steps", "mean"),
            prompt_tok=("prompt_tokens", "mean"),
            comp_tok=("completion_tokens", "mean"),
            wall_s=("wall_s", "mean"),
        )
        .reset_index()
    )
    summary["rate"] = summary["success"] / summary["runs"]
    summary[["ci_lo", "ci_hi"]] = summary.apply(
        lambda r: pd.Series(wilson(r["success"], r["runs"])), axis=1
    )
    summary.round(3).to_csv(out_dir / "summary_by_fault_condition.csv", index=False)

    pivot = summary.pivot(index="fault", columns="condition", values="rate")
    ax = pivot.plot(kind="bar", figsize=(9, 5))
    ax.set_ylabel("Tamamlama oranı")
    ax.set_ylim(0, 1.05)
    ax.set_title("Hata profiline göre koşul başarısı")
    plt.tight_layout()
    plt.savefig(out_dir / "success_by_fault.png", dpi=150)
    plt.close()

    df["length_bin"] = pd.cut(
        df["n_steps_nominal"], [0, 5, 9, 100], labels=["kısa", "orta", "uzun"]
    )
    clean_df = df[df["fault"] == "none"]
    if not clean_df.empty:
        horizon = (
            clean_df.groupby(["length_bin", "condition"], observed=True)["success"]
            .mean()
            .unstack()
        )
        ax2 = horizon.plot(marker="o", figsize=(7, 4))
        ax2.set_ylabel("Tamamlama oranı")
        ax2.set_ylim(0, 1.05)
        ax2.set_title("Görev uzunluğuna göre başarı (hatasız)")
        plt.tight_layout()
        plt.savefig(out_dir / "horizon_curve.png", dpi=150)
        plt.close()

    df["failure_cause"] = df.apply(lambda r: classify_failure(r, t_dir), axis=1)
    failed = df[df["success"] == 0]
    if failed.empty:
        tax = pd.DataFrame()
    else:
        tax = failed.groupby(["condition", "failure_cause"]).size().unstack(fill_value=0)
    tax.to_csv(out_dir / "failure_taxonomy.csv")
    return summary, tax


def main() -> None:
    csv_path = sys.argv[1] if len(sys.argv) > 1 else "experiments/results/ablation.csv"
    summary, tax = analyze_csv(csv_path)
    print(summary.round(3).to_string(index=False))
    if not tax.empty:
        print("\nHata taksonomisi:")
        print(tax.to_string())


if __name__ == "__main__":
    main()
