from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from rumiaxis.core.interfaces import SessionNode
from rumiaxis.core.loop import DEFAULT_SYSTEM
from rumiaxis.core.session import SessionTree
from rumiaxis.core.trash import TrashManager
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.schema import TaskState
from rumiaxis.web.workspace_security import workspace_display_label

if TYPE_CHECKING:
    from rumiaxis.web.runtime import SessionManager
    from rumiaxis.web.sessions import WebSession


def build_feed(
    nodes: list[SessionNode],
    hook_events: list[dict[str, Any]],
    notes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []

    for n in nodes:
        if n.kind == "user":
            text = str(n.meta.get("display") or n.payload.get("content") or "")
            items.append({"type": "user", "text": text, "ts": n.ts})
        elif n.kind == "assistant":
            text = str(n.payload.get("content") or "").strip()
            if text:
                items.append({"type": "assistant", "text": text, "ts": n.ts})
        elif n.kind == "tool":
            ok = bool(n.meta.get("ok", True))
            err_type = str(n.meta.get("error_type") or "")
            err_msg = str(n.meta.get("error") or "")
            out_text = str(n.meta.get("output") or n.payload.get("content") or "")
            if ok:
                status = "ok"
                raw_summary = out_text
            elif err_type in ("permission_denied", "silent_wrong", "escalated"):
                status = "warn"
                raw_summary = f"{err_type}: {err_msg}" if err_msg else err_type
            else:
                status = "error"
                raw_summary = f"{err_type}: {err_msg}" if err_msg else err_type

            summary = " ".join(raw_summary.splitlines()).strip()[:90] or "(çıktı yok)"
            latency_s = float(n.meta.get("latency_s", 0.0))
            args_str = json.dumps(n.meta.get("arguments", {}), ensure_ascii=False)
            full_out = (out_text if ok else f"{err_type}: {err_msg}".strip(": "))[:2000]
            items.append(
                {
                    "type": "tool",
                    "id": n.node_id,
                    "name": str(n.meta.get("tool_name", "tool")),
                    "status": status,
                    "duration": f"{latency_s:.1f}s",
                    "summary": summary,
                    "args": args_str,
                    "output": full_out,
                    "ts": n.ts,
                }
            )
        elif n.kind == "branch_summary":
            content = str(n.payload.get("content") or "")
            items.append(
                {
                    "type": "tool",
                    "id": n.node_id,
                    "name": "branch_summary (checkout)",
                    "status": "warn",
                    "duration": "0.0s",
                    "summary": " ".join(content.splitlines()).strip()[:90],
                    "args": "{}",
                    "output": content[:2000],
                    "ts": n.ts,
                }
            )

    for ev in hook_events:
        ename = ev["event"]
        data = ev["data"]
        ts = float(ev["ts"])
        if ename == "recovery":
            err_t = str(data.get("error_type", ""))
            act = str(data.get("action", "")).upper()
            items.append(
                {
                    "type": "tool",
                    "id": ev["id"],
                    "name": "RecoveryHook",
                    "status": "warn",
                    "duration": "0.0s",
                    "summary": f"{err_t} -> {act}",
                    "args": json.dumps(
                        {"tool": data.get("tool"), "attempt": data.get("attempt")},
                        ensure_ascii=False,
                    ),
                    "output": f"Aksiyon: {act} (replans={data.get('replans', 0)})",
                    "ts": ts,
                }
            )
        elif ename == "audit":
            passed = bool(data.get("passed", True))
            reason = str(data.get("reason", ""))
            items.append(
                {
                    "type": "tool",
                    "id": ev["id"],
                    "name": "AuditorHook",
                    "status": "ok" if passed else "error",
                    "duration": "0.0s",
                    "summary": f"pass={str(passed).lower()} · {reason}"[:90],
                    "args": json.dumps(
                        {"subtask_id": data.get("subtask_id")}, ensure_ascii=False
                    ),
                    "output": reason or f"pass={passed}",
                    "ts": ts,
                }
            )
        elif ename == "code_audit":
            passed = bool(data.get("passed", True))
            reason = str(data.get("reason", ""))
            items.append(
                {
                    "type": "tool",
                    "id": ev["id"],
                    "name": "CodeVerifierHook",
                    "status": "ok" if passed else "error",
                    "duration": "0.0s",
                    "summary": f"{data.get('path', '')} · {reason}"[:90],
                    "args": json.dumps({"path": data.get("path")}, ensure_ascii=False),
                    "output": reason,
                    "ts": ts,
                }
            )
        elif ename == "branch_recovery":
            items.append(
                {
                    "type": "tool",
                    "id": ev["id"],
                    "name": "SessionTree.checkout",
                    "status": "warn",
                    "duration": "0.0s",
                    "summary": f"-> {data.get('checkout_node_id', '')} ({data.get('reason', '')})"[:90],
                    "args": json.dumps(
                        {"checkout_node_id": data.get("checkout_node_id")},
                        ensure_ascii=False,
                    ),
                    "output": f"Temiz kontrol noktasına dallanıldı ({data.get('reason', '')}).",
                    "ts": ts,
                }
            )
        elif ename == "escalation":
            items.append(
                {
                    "type": "tool",
                    "id": ev["id"],
                    "name": "Eskalasyon",
                    "status": "warn",
                    "duration": "0.0s",
                    "summary": str(data.get("decision", "escalated"))[:90],
                    "args": json.dumps(data, ensure_ascii=False),
                    "output": str(data.get("summary") or data.get("guidance") or ""),
                    "ts": ts,
                }
            )

    for note in notes:
        items.append({"type": "assistant", "text": note["text"], "ts": note["ts"]})

    items.sort(key=lambda x: x["ts"])
    return items


def build_htn(state: TaskState) -> list[dict[str, Any]]:
    if not state.plan:
        return []
    all_root = all(t.parent_id is None for t in state.plan)
    out: list[dict[str, Any]] = []
    if all_root:
        root_status = "done" if all(t.status == "done" for t in state.plan) else "open"
        out.append(
            {
                "id": 0,
                "parent": None,
                "title": (state.goal or "Görev planı")[:80],
                "status": root_status,
                "deps": [],
            }
        )
        for t in state.plan:
            out.append(
                {
                    "id": t.id,
                    "parent": 0,
                    "title": t.description,
                    "status": t.status,
                    "deps": list(t.depends_on),
                }
            )
    else:
        for t in state.plan:
            out.append(
                {
                    "id": t.id,
                    "parent": t.parent_id,
                    "title": t.description,
                    "status": t.status,
                    "deps": list(t.depends_on),
                }
            )
    return out


def build_tui(
    manager: "SessionManager",
    session: "WebSession",
    nodes: list[SessionNode],
) -> list[dict[str, Any]]:
    active_list = ", ".join(sorted(session.active_exts)) or "(yok)"
    passive_list = (
        ", ".join(
            meta["name"]
            for meta in manager._ext_catalog_meta
            if meta["id"] not in session.active_exts
        )
        or "(yok)"
    )
    header = {
        "title": f"RumiAxis TUI · {session.model} (num_ctx={manager.num_ctx})",
        "color": "cyan",
        "body": f"Oturum: {session.id} | Aktif: {active_list} | Pasif: {passive_list}",
    }

    timed: list[tuple[float, dict[str, Any]]] = []
    for n in nodes:
        if n.kind == "user":
            text = str(n.meta.get("display") or n.payload.get("content") or "")
            timed.append((n.ts, {"title": "Kullanıcı", "color": "blue", "body": text}))
        elif n.kind == "assistant":
            calls = n.payload.get("tool_calls") or []
            content = str(n.payload.get("content") or "").strip()
            if calls:
                names = ", ".join(c["function"]["name"] for c in calls if "function" in c)
                body = f"{content}\nAraç çağrıları: {names}".strip()
                timed.append((n.ts, {"title": "Ajan", "color": "violet", "body": body}))
            elif content:
                timed.append(
                    (n.ts, {"title": "Nihai Yanıt", "color": "emerald", "body": content})
                )
        elif n.kind == "tool":
            ok = bool(n.meta.get("ok", True))
            name = str(n.meta.get("tool_name", "tool"))
            body = str(n.payload.get("content") or "")[:500]
            timed.append(
                (
                    n.ts,
                    {
                        "title": f"Araç: {name}",
                        "color": "emerald" if ok else "rose",
                        "body": body,
                    },
                )
            )
        elif n.kind == "branch_summary":
            timed.append(
                (
                    n.ts,
                    {
                        "title": "Dal Özeti",
                        "color": "amber",
                        "body": str(n.payload.get("content") or ""),
                    },
                )
            )

    for extra in session.tui_extra:
        timed.append(
            (
                float(extra["ts"]),
                {
                    "title": extra["title"],
                    "color": extra["color"],
                    "body": extra["body"],
                },
            )
        )

    timed.sort(key=lambda pair: pair[0])
    return [header, *[entry for _, entry in timed]]


def build_session_snapshot(
    manager: "SessionManager",
    session: "WebSession",
    *,
    ablation_flags: dict[str, dict[str, bool]],
    fts_rows: list[dict[str, str]],
    episodic_rows: list[dict[str, Any]],
    user_rules: list[dict[str, Any]],
) -> dict[str, Any]:
    workdir = manager.get_workspace_dir(session.id)
    ws_label = workspace_display_label(manager.root, workdir)
    with session.lock:
        tree = SessionTree(path=session.session_path)
        all_nodes = sorted(tree.nodes.values(), key=lambda x: x.ts)
        active_ids = {n.node_id for n in tree.active_path()}
        head_id = tree.head_id

        feed = build_feed(all_nodes, list(session.hook_events), list(session.notes))
        htn = build_htn(session.state)

        nodes_out: list[dict[str, Any]] = []
        for n in all_nodes:
            branch = "main" if n.node_id in active_ids else "failed"
            label = f"{n.node_id} · {n.kind}"
            if n.kind == "tool":
                label += f" · {n.meta.get('tool_name', 'tool')}"
            tok = int(n.meta.get("prompt_tokens", 0)) + int(
                n.meta.get("completion_tokens", 0)
            )
            content_str = str(n.payload.get("content") or "")
            if tok == 0:
                tok = max(1, len(content_str) // 4) if content_str else 0
            lat = float(n.meta.get("latency_s", 0.0))
            detail = content_str[:300]
            if not detail and n.payload.get("tool_calls"):
                detail = json.dumps(n.payload["tool_calls"], ensure_ascii=False)[:300]
            nodes_out.append(
                {
                    "id": n.node_id,
                    "parent": n.parent_id,
                    "branch": branch,
                    "label": label,
                    "tokens": tok,
                    "latency": f"{lat:.1f}s",
                    "detail": detail,
                    "kind": n.kind,
                }
            )

        working_lines = WorkingMemory(session.state).render().splitlines()
        exts_out = [
            {
                "id": meta["id"],
                "name": meta["name"],
                "desc": meta["desc"],
                "tokens": meta["tokens"],
                "active": meta["id"] in session.active_exts,
                "locked": meta["locked"],
            }
            for meta in manager._ext_catalog_meta
        ]
        ext_tokens = sum(e["tokens"] for e in exts_out if e["active"])
        base_tokens = max(1, len(DEFAULT_SYSTEM) // 4)
        used_tokens = max(session.last_prompt_tokens, base_tokens + ext_tokens)
        tui = build_tui(manager, session, all_nodes)

        sess_info = {
            "id": session.id,
            "title": session.title,
            "status": session.status,
            "model": session.model,
            "perm": session.perm,
            "condition": session.condition,
            "profile": session.profile,
            "use_subagents": session.use_subagents,
            "workspace_dir": str(workdir.resolve()),
            "workspace_label": ws_label,
            "active_recipe_id": session.active_recipe_id,
            "max_steps": session.max_steps_override
            or int(manager.cfg.get("loop", {}).get("max_steps", 25)),
            "steps": session.state.step,
            "running": session.running,
        }
        flags = ablation_flags.get(session.condition, ablation_flags["full"])
        aud_cfg = manager.cfg.get("auditor", {}) or {}
        det_only = bool(aud_cfg.get("deterministic_only", True))
        fs_cfg = manager.cfg.get("filesystem") or {}
        docker_live = bool(manager.shell_docker_image)
        subagent_live = bool(session.use_subagents and flags["use_memory"])
        mcp_or_trig_live = bool(manager.mcp_configs) or bool(manager.trigger_scheduler_running)

        runtime_components = [
            {
                "name": "AgentLoop + fs_core",
                "desc": f"Aktif profil: {session.profile} (read_lines, list_dir, search_files, apply_patch)",
                "active": session.perm != "chat",
            },
            {
                "name": "FilesystemPolicy + İzin Duvarı",
                "desc": (
                    "Hassas yol engeli AÇIK"
                    if fs_cfg.get("block_sensitive", True)
                    else "Hassas yol engeli KAPALI"
                ),
                "active": bool(fs_cfg.get("block_sensitive", True)),
            },
            {
                "name": "WorkingMemory + ArtifactStore",
                "desc": "Kesilmeden disk artifact deposu + otomatik bağlam sıkıştırma",
                "active": bool(flags["use_memory"]),
            },
            {
                "name": "Checkpoint + Resume + Replay",
                "desc": "SQLite WAL kontrol noktası, duraklat/devam ve deterministik replay",
                "active": bool(flags["use_memory"]),
            },
            {
                "name": "BudgetGuard + LoopGuard",
                "desc": "Adım/token/süre bütçesi + imza tabanlı döngü devre kesicisi",
                "active": bool(flags["use_recovery"]) or session.perm != "chat",
            },
            {
                "name": "RecoveryHook + SessionTree",
                "desc": "RETRY_SAME, politika reddi ayrımı ve dallanmış geri sarma",
                "active": bool(flags["use_recovery"]),
            },
            {
                "name": "Approval Gate + .agent_trash",
                "desc": f"İzin modu: {session.perm} · soft-delete ve tek tık geri alma",
                "active": session.perm == "smart",
            },
            {
                "name": "Docker Ephemeral Sandbox",
                "desc": (
                    f"Canlı konteyner: {manager.shell_docker_image} (--network=none, --read-only)"
                    if docker_live
                    else "Docker kapalı — konteyner sandbox şu an devre dışı"
                ),
                "active": docker_live,
            },
            {
                "name": "AuditorHook + Recipe Verify",
                "desc": (
                    "Deterministik JSON/verify modu aktif (0-token)"
                    if det_only
                    else "LLM + deterministik doğrulama aktif"
                ),
                "active": bool(flags["use_auditor"]),
            },
            {
                "name": "HTN + İzole Alt-Ajanlar",
                "desc": (
                    "ManagerExecutorOrchestrator bu oturumda etkin"
                    if subagent_live
                    else "Kapalı — HTN panelinden 'Alt-Ajan' açıldığında devreye girer"
                ),
                "active": subagent_live,
            },
            {
                "name": "Episodic + Kullanıcı Kuralları",
                "desc": "FTS5 episodik geri çağırma ve düzenlenebilir kalıcı kurallar",
                "active": bool(flags["use_memory"] and session.condition == "full"),
            },
            {
                "name": "MCP Köprüsü + Arka Plan Tetikleyici",
                "desc": (
                    f"Zamanlayıcı: {'çalışıyor' if manager.trigger_scheduler_running else 'kapalı'} · "
                    f"MCP: {len(manager.mcp_configs)}"
                ),
                "active": mcp_or_trig_live,
            },
        ]
        ablation_out = {
            "condition": session.condition,
            "components": runtime_components,
        }
        pending_approval = (
            dict(session.pending_approval) if session.pending_approval else None
        )
        pending_escalation = (
            dict(session.pending_escalation) if session.pending_escalation else None
        )
        notes_copy = list(session.notes)
        telemetry_copy = list(session.telemetry_events)

    undoable_runs = TrashManager(workdir).pending_undo_runs()
    return {
        "session": sess_info,
        "feed": feed,
        "htn": htn,
        "nodes": nodes_out,
        "head_id": head_id,
        "memory": {
            "working": working_lines,
            "fts": fts_rows,
            "rules": user_rules,
            "episodic": episodic_rows,
        },
        "extensions": exts_out,
        "budget": {"used": used_tokens, "limit": manager.num_ctx},
        "pending_approval": pending_approval,
        "pending_escalation": pending_escalation,
        "trash": {"undoable_runs": undoable_runs, "count": len(undoable_runs)},
        "tui": tui,
        "notes": notes_copy,
        "ablation": ablation_out,
        "telemetry": telemetry_copy,
    }
