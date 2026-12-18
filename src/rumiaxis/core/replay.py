from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from rumiaxis.core.session import SessionTree


def _summarize_event(rec: dict[str, Any]) -> tuple[str, bool | None]:
    ev = str(rec.get("event") or "unknown")
    if ev == "run.started":
        return f"Koşu başladı (max_steps={rec.get('max_steps', '?')})", True
    if ev == "run.resumed":
        return f"Checkpoint'ten devam edildi (adım {rec.get('from_step', 0)})", True
    if ev == "run.paused":
        return f"Duraklatıldı (kalan HTN={rec.get('open_subtasks', 0)})", None
    if ev == "llm.completed":
        role = rec.get("role", "agent")
        pt = rec.get("prompt_tokens", 0)
        ct = rec.get("completion_tokens", 0)
        lat = rec.get("latency_ms", 0)
        return f"LLM ({role}) · {pt}→{ct} tok · {lat} ms", True
    if ev == "tool.started":
        return f"{rec.get('tool', 'tool')} başladı", None
    if ev == "tool.completed":
        ok = bool(rec.get("ok", False))
        lat = rec.get("latency_ms", 0)
        status = "başarılı" if ok else (rec.get("error_type") or "hata")
        retry_tag = " (retry)" if rec.get("retry") else ""
        return f"{rec.get('tool', 'tool')}{retry_tag} · {lat} ms · {status}", ok
    if ev == "fault.injected":
        return f"Hata enjekte: {rec.get('tool')} ({rec.get('kind')})", False
    if ev == "recovery":
        return f"Kurtarma: {rec.get('tool')} → {rec.get('action')}", None
    if ev == "path_policy_decision":
        allowed = rec.get("decision") == "allow"
        return (
            f"Politika ({rec.get('tool')}): "
            f"{'izin' if allowed else 'red'} [{rec.get('reason')}]"
        ), allowed
    if ev == "sandbox.completed":
        ok = not rec.get("timed_out") and int(rec.get("exit_code", -1)) == 0
        return f"Sandbox ({rec.get('mode')}) · exit={rec.get('exit_code')} · {rec.get('duration_ms', 0)} ms", ok
    if ev == "recipe.verified":
        ok = bool(rec.get("passed"))
        return f"Tarif doğrulama · {rec.get('passed_count', 0)}/{rec.get('total_count', 0)}", ok
    if ev == "budget.exhausted":
        return f"Bütçe doldu ({rec.get('limit_type')})", False
    if ev == "loop.circuit_break":
        return f"Devre kesici: {rec.get('tool')} ({rec.get('reason')})", False
    if ev == "run.completed":
        return f"Koşu kapandı ({rec.get('stopped_by')}) · {rec.get('wall_ms', 0)} ms", rec.get("stopped_by") == "done"
    return ev, None


def replay_run(
    trace_path: Path,
    *,
    session_path: Path | None = None,
    up_to_step: int | None = None,
) -> dict[str, Any]:
    """trace_*.jsonl (ve opsiyonel session_*.jsonl) dosyasından LLM/araç çağırmadan
    deterministik yeniden oynatma (replay) raporu üretir.
    """
    tpath = Path(trace_path)
    raw_events: list[dict[str, Any]] = []
    if tpath.is_file():
        for line in tpath.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if isinstance(rec, dict) and "event" in rec:
                raw_events.append(rec)

    # Sıralama: seq artan, eşitse dosya sırası (deterministik)
    indexed = list(enumerate(raw_events))
    indexed.sort(key=lambda pair: (int(pair[1].get("seq", 0)), pair[0]))
    ordered = [r for _, r in indexed]

    if up_to_step is not None:
        ordered = [r for r in ordered if int(r.get("step", 0)) <= int(up_to_step)]

    run_id = str(ordered[0].get("run_id") if ordered else tpath.stem.replace("trace_", ""))
    totals = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "agent_calls": 0,
        "auditor_calls": 0,
        "tool_calls": 0,
        "tool_errors": 0,
        "faults": 0,
        "recoveries": 0,
        "policy_denies": 0,
        "sandbox_runs": 0,
    }
    timeline: list[dict[str, Any]] = []
    recovery_chains: list[dict[str, Any]] = []
    open_chain: dict[str, Any] | None = None
    max_step = 0
    stopped_by = "unknown"
    wall_ms = 0
    resumed_count = 0

    for rec in ordered:
        ev = str(rec.get("event") or "")
        step = int(rec.get("step", 0))
        if step > max_step:
            max_step = step

        if ev == "llm.completed":
            totals["prompt_tokens"] += int(rec.get("prompt_tokens", 0))
            totals["completion_tokens"] += int(rec.get("completion_tokens", 0))
            if rec.get("role") == "auditor":
                totals["auditor_calls"] += 1
            else:
                totals["agent_calls"] += 1
        elif ev == "tool.completed":
            totals["tool_calls"] += 1
            if not rec.get("ok"):
                totals["tool_errors"] += 1
            if rec.get("retry") and open_chain is not None:
                open_chain["stages"].append("ok" if rec.get("ok") else str(rec.get("error_type") or "error"))
                open_chain["ok"] = bool(rec.get("ok"))
                open_chain = None
        elif ev == "fault.injected":
            totals["faults"] += 1
            open_chain = {
                "tool": str(rec.get("tool") or ""),
                "seq": rec.get("seq"),
                "stages": [f"fault:{rec.get('kind', 'unknown')}"],
                "ok": None,
            }
            recovery_chains.append(open_chain)
        elif ev == "recovery":
            totals["recoveries"] += 1
            if open_chain is None:
                open_chain = {
                    "tool": str(rec.get("tool") or ""),
                    "seq": rec.get("seq"),
                    "stages": [str(rec.get("error_type") or "error")],
                    "ok": None,
                }
                recovery_chains.append(open_chain)
            open_chain["stages"].append(str(rec.get("action") or "recovery"))
        elif ev == "path_policy_decision" and rec.get("decision") == "deny":
            totals["policy_denies"] += 1
        elif ev == "sandbox.completed":
            totals["sandbox_runs"] += 1
        elif ev == "run.resumed":
            resumed_count += 1
        elif ev == "run.paused":
            stopped_by = "paused"
        elif ev == "run.completed":
            stopped_by = str(rec.get("stopped_by") or stopped_by)
            wall_ms = int(rec.get("wall_ms", wall_ms))

        summary, ok_flag = _summarize_event(rec)
        timeline.append(
            {
                "seq": rec.get("seq"),
                "step": step,
                "event": ev,
                "summary": summary,
                "ok": ok_flag,
                "latency_ms": rec.get("latency_ms", rec.get("duration_ms")),
            }
        )

    session_info: dict[str, Any] | None = None
    if session_path is not None and Path(session_path).is_file():
        tree = SessionTree(path=session_path)
        all_nodes = list(tree.nodes.values())
        active_nodes = tree.active_path()
        session_info = {
            "node_count": len(all_nodes),
            "active_path_length": len(active_nodes),
            "head_id": tree.head_id,
            "has_branches": len(all_nodes) > len(active_nodes),
        }

    canonical_stream = json.dumps(
        [
            {"seq": item["seq"], "step": item["step"], "event": item["event"], "ok": item["ok"]}
            for item in timeline
        ],
        sort_keys=True,
        ensure_ascii=False,
    )
    digest = hashlib.sha256(canonical_stream.encode("utf-8")).hexdigest()[:16]

    return {
        "mode": "deterministic_replay",
        "live_calls_made": 0,
        "run_id": run_id,
        "up_to_step": up_to_step,
        "event_count": len(timeline),
        "max_step": max_step,
        "stopped_by": stopped_by,
        "resumed_count": resumed_count,
        "wall_ms": wall_ms,
        "totals": totals,
        "recovery_chains": recovery_chains,
        "timeline": timeline,
        "session_tree": session_info,
        "deterministic_digest": digest,
    }
