from __future__ import annotations

import contextlib
import threading
import time
from typing import TYPE_CHECKING, Any, Literal

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.fs_policy import FilesystemPolicy
from rumiaxis.core.interfaces import LLMClient, RunContext
from rumiaxis.core.loop import DEFAULT_SYSTEM, AgentLoop
from rumiaxis.core.profiles import get_profile
from rumiaxis.core.recipes import run_recipe_verifications
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.replay import replay_run
from rumiaxis.core.session import SessionTree
from rumiaxis.core.trash import TrashManager
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.mcp_bridge import McpBridgeExtension
from rumiaxis.extensions.memory_fts import MemoryExtension
from rumiaxis.extensions.shell_sandbox import ShellSandboxExtension
from rumiaxis.extensions.web_search import WebSearchExtension
from rumiaxis.frontends.web_bridge import WebSocketBridge
from rumiaxis.hooks.auditor import Auditor, AuditorHook
from rumiaxis.hooks.budget_guard import BudgetGuardHook
from rumiaxis.hooks.checkpoint import CheckpointHook
from rumiaxis.hooks.code_auditor import CodeVerifierHook
from rumiaxis.hooks.loop_guard import LoopGuardHook
from rumiaxis.hooks.recovery import RecoveryHook
from rumiaxis.hooks.working_memory import WorkingMemoryHook
from rumiaxis.llm.ollama_client import OllamaClient
from rumiaxis.memory.artifacts import ArtifactStore
from rumiaxis.memory.episodic import EpisodicMemory
from rumiaxis.memory.htn import HTNPlanner
from rumiaxis.memory.persistent import PersistentMemory
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.orchestrator.manager_executor import ManagerExecutorOrchestrator
from rumiaxis.recovery.strategies import Policy
from rumiaxis.state.checkpoint import CheckpointStore
from rumiaxis.web.sessions import (
    ABLATION_FLAGS,
    DEFAULT_SESSION_TITLE,
    BusyError,
    ExtensionSyncHook,
    WebEventsHook,
    WebSession,
    WebTracerHook,
)
from rumiaxis.web.workspace_security import safe_workspace_file

if TYPE_CHECKING:
    from rumiaxis.web.runtime import SessionManager


class TaskRunner:
    """Oturum bazlı kilitli (session.run_lock) görev, denetim, pause/resume ve replay yürütücüsü."""

    def __init__(self, manager: "SessionManager") -> None:
        self.manager = manager

    def make_llm(self, model_name: str) -> LLMClient:
        m = self.manager
        if m._llm_factory is not None:
            return m._llm_factory(model_name)
        mc = m.cfg.get("model", {})
        return OllamaClient(
            model=model_name,
            host=m.ollama_host,
            num_ctx=int(mc.get("num_ctx", 8192)),
            temperature=float(mc.get("temperature", 0.2)),
            timeout=float(mc.get("timeout", 300)),
            think=mc.get("think"),
        )

    def submit(
        self,
        session_id: str,
        text: str,
        attachments: list[str] | None = None,
        model: str | None = None,
        perm: str | None = None,
    ) -> WebSession:
        m = self.manager
        session = m.get_session(session_id)
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("Boş görev gönderilemez")

        if cleaned == "/audit" or cleaned.startswith("/audit "):
            focus = cleaned[len("/audit") :].strip()
            return self.start_audit(session_id, model=model, focus=focus)

        if cleaned == "/plan":
            body = HTNPlanner(session.state).render_tree()
            session.add_note(f"HTN Görev Ağacı (/plan):\n{body}")
            session.add_tui_entry("HTN Görev Ağacı (/plan)", "cyan", body)
            m.hub.publish_snapshot(session)
            return session

        # Oturum bazlı kilit: A oturumu onay beklerken B oturumu paralel çalışabilir.
        if not session.run_lock.acquire(blocking=False):
            raise BusyError("Bu oturumda zaten bir görev çalışıyor")

        display_text = cleaned
        goal_body = cleaned
        force_planning = False
        if goal_body.startswith("/plan "):
            force_planning = True
            rest = goal_body[len("/plan ") :].strip()
            goal_body = (
                "Önce set_plan aracıyla görevi kısa alt görevlere ayır, "
                f"her alt görev bitince complete_subtask çağır. Görev: {rest}"
            )

        workdir = m.get_workspace_dir(session.id)
        att_blocks: list[str] = []
        for rel in attachments or []:
            fp = safe_workspace_file(workdir, rel)
            if fp is None:
                continue
            try:
                snippet = fp.read_text(encoding="utf-8", errors="replace")[:2000]
            except Exception:
                continue
            att_blocks.append(f"--- {rel} ---\n{snippet}")

        full_goal = goal_body
        if att_blocks:
            full_goal = f"{goal_body}\n\nBağlam dosyaları:\n" + "\n\n".join(att_blocks)

        with session.lock:
            if model:
                session.model = model
            if perm in ("smart", "auto", "chat"):
                session.perm = perm
            if session.title == DEFAULT_SESSION_TITLE:
                session.title = display_text[:48]
            session.running = True
            session.status = "çalışıyor"

        m._save_index()
        m.hub.publish_snapshot(session)

        t = threading.Thread(
            target=self._run_worker,
            args=(session, full_goal, display_text),
            kwargs={"force_planning": force_planning},
            daemon=True,
            name=f"rumiaxis-run-{session.id}",
        )
        t.start()
        return session

    def _run_worker(
        self,
        session: WebSession,
        full_goal: str,
        display_text: str,
        *,
        resume: bool = False,
        resume_from_step: int = 0,
        force_planning: bool = False,
    ) -> None:
        m = self.manager
        workdir = m.get_workspace_dir(session.id)
        store: CheckpointStore | None = None
        pm: PersistentMemory | None = None
        episodic: EpisodicMemory | None = None
        mcp_exts: list[McpBridgeExtension] = []
        try:
            session.pause_event.clear()
            tree = SessionTree(path=session.session_path)
            if resume and session.state.head_node_id:
                with contextlib.suppress(KeyError):
                    tree.head_id = session.state.head_node_id
            ui = WebSocketBridge(
                publish_fn=lambda msg: m.hub.publish_event(session.id, msg),
                approval_timeout_s=m.approval_timeout_s,
                session=session,
                on_state_change=lambda: m.hub.publish_snapshot(session),
                workdir=workdir,
            )

            if not resume or display_text:
                user_node = tree.append(
                    "user",
                    {"role": "user", "content": full_goal},
                    meta={"display": display_text or full_goal, "resumed": resume},
                )
                ui.on_event(user_node)

            ctx = RunContext(
                run_id=session.id,
                goal=full_goal,
                workdir=workdir,
                step=resume_from_step if resume else session.state.step,
                prompt_tokens=session.state.prompt_tokens if resume else 0,
                completion_tokens=session.state.completion_tokens if resume else 0,
            )
            with session.lock:
                if not resume or not session.state.goal:
                    session.state.goal = full_goal
                session.state.status = "running"

            art_store = ArtifactStore(persist_dir=m.state_dir / "artifacts" / session.id)
            wm = WorkingMemory(session.state, artifacts=art_store)
            llm = self.make_llm(session.model)
            tracer = WebTracerHook(m.traces_dir, session.id, session, m.hub)
            if resume:
                tracer.log(
                    "run.resumed",
                    step=ctx.step,
                    from_step=ctx.step,
                    head_node_id=tree.head_id or "",
                    artifact_count=len(art_store.list_metadata()),
                )
            session.fault.set_tracer(tracer)
            events_hook = WebEventsHook(session, m.hub)
            default_steps = int(m.cfg.get("loop", {}).get("max_steps", 25))
            max_steps = (
                int(session.max_steps_override)
                if session.max_steps_override
                else default_steps
            )

            if session.perm == "chat":
                loop = AgentLoop(
                    llm=llm,
                    registry=ToolRegistry(),
                    session=tree,
                    ui=ui,
                    hooks=[tracer, events_hook],
                    ext_manager=None,
                )
                res = loop.run(ctx, max_steps=max_steps)
            else:
                flags = ABLATION_FLAGS.get(session.condition, ABLATION_FLAGS["full"])
                store = CheckpointStore(m.db_path) if flags["use_memory"] else None
                pm = PersistentMemory(m.db_path) if flags["use_memory"] else None
                episodic = (
                    EpisodicMemory(m.db_path)
                    if (flags["use_memory"] and session.condition == "full")
                    else None
                )

                fs_policy = FilesystemPolicy.from_config(workdir, m.cfg.get("filesystem"))
                ui.set_context(workdir=workdir, policy=fs_policy, tracer=tracer)
                cap_profile = get_profile(session.profile)
                registry = ToolRegistry()
                ext_mgr = ExtensionManager(ctx, registry, profile=cap_profile)
                ext_mgr.register(FsCoreExtension(policy=fs_policy))
                if flags["use_memory"] and pm is not None:
                    ext_mgr.register(MemoryExtension(wm, pm))
                sbx_cfg = m.cfg.get("sandbox", {}) or {}
                ext_mgr.register(
                    ShellSandboxExtension(
                        timeout_s=int(sbx_cfg.get("timeout_s", 20)),
                        docker_image=m.shell_docker_image,
                        allow_host_exec=m.allow_host_shell,
                        cpus=str(sbx_cfg.get("cpus", "1.0")),
                        memory=str(sbx_cfg.get("memory", "256m")),
                        pids_limit=int(sbx_cfg.get("pids_limit", 64)),
                        tmpfs_size=str(sbx_cfg.get("tmpfs_size", "64m")),
                    )
                )
                ext_mgr.register(WebSearchExtension())

                for mc in m.mcp_configs:
                    raw_cmd = [str(x) for x in mc.get("command", [])]
                    resolved_cmd = [
                        arg.replace("${workspace}", str(workdir.resolve())).replace(
                            "${root}", str(m.root.resolve())
                        )
                        for arg in raw_cmd
                    ]
                    timeout_s = float(mc.get("timeout_s", 30.0))
                    pooled_client = m.mcp_pool.acquire(resolved_cmd, timeout_s=timeout_s)
                    mext = McpBridgeExtension(
                        name=str(mc["name"]),
                        command=resolved_cmd,
                        summary=str(mc.get("summary", "Harici stdio MCP sunucusu")),
                        always_active=False,
                        policy=fs_policy,
                        tool_risk_overrides=mc.get("tool_risk_overrides") or None,
                        default_risk=mc.get("default_risk", "exec_or_external"),
                        enforce_fs_policy=bool(mc.get("enforce_fs_policy", True)),
                        read_only_only=bool(mc.get("read_only_only", False)),
                        sql_guard=bool(mc.get("sql_guard", False)),
                        client=pooled_client,
                        timeout_s=timeout_s,
                    )
                    mcp_exts.append(mext)
                    ext_mgr.register(mext)

                desired_exts = set(session.active_exts)
                for ename in sorted(desired_exts):
                    if ename in ext_mgr.catalog() and not ext_mgr.is_active(ename):
                        try:
                            ext_mgr.activate(ename)
                        except Exception as exc:
                            session.add_note(f"Eklenti etkinleştirilemedi ({ename}): {exc}")

                if force_planning or bool(session.state.plan):
                    plan_pm = pm if pm is not None else PersistentMemory(":memory:")
                    for spec in MemoryExtension(wm, plan_pm).tools(ctx):
                        if (
                            spec.name in ("set_plan", "complete_subtask")
                            and spec.name not in registry.names()
                        ):
                            registry.add(spec)

                ro_names = set(
                    m.cfg.get("auditor", {}).get(
                        "readonly_tools",
                        [
                            "read_file",
                            "read_lines",
                            "search_in_file",
                            "list_files",
                            "list_dir",
                            "search_files",
                            "calculator",
                        ],
                    )
                )
                ro_reg = registry.subset(ro_names)

                rec_cfg = m.cfg.get("recovery", {})
                policy = Policy(
                    max_transient_retries=int(rec_cfg.get("max_transient_retries", 3)),
                    max_schema_retries=int(rec_cfg.get("max_schema_retries", 2)),
                    max_logic_retries=int(rec_cfg.get("max_logic_retries", 2)),
                    max_replans=int(rec_cfg.get("max_replans", 2)),
                    backoff_base_s=float(rec_cfg.get("backoff_base_s", 1.0)),
                )
                keep_turns = int(m.cfg.get("memory", {}).get("keep_last_turns", 4))
                aud_cfg = m.cfg.get("auditor", {})
                aud_max_steps = int(aud_cfg.get("max_steps", 4))
                aud_fail_closed = bool(aud_cfg.get("fail_closed", True))
                aud_structured = bool(aud_cfg.get("structured_json", True))

                bud_cfg = m.cfg.get("budgets", {}) or {}
                eff_max_tokens = session.max_tokens_override or bud_cfg.get("max_tokens")
                eff_max_wall_s = session.max_wall_s_override or bud_cfg.get("max_wall_s")
                hooks: list[Any] = [
                    session.fault,
                    BudgetGuardHook(
                        max_steps=max_steps,
                        max_tokens=int(eff_max_tokens) if eff_max_tokens else None,
                        max_wall_s=float(eff_max_wall_s) if eff_max_wall_s else None,
                        wm=wm,
                        tracer=tracer,
                    ),
                ]
                if flags["use_recovery"]:
                    hooks.append(
                        LoopGuardHook(
                            max_repeat=int(rec_cfg.get("max_repeat", 3)),
                            max_same_error=int(bud_cfg.get("max_same_error", 3)),
                            max_loop_breaks=int(bud_cfg.get("max_loop_breaks", 2)),
                            wm=wm,
                            tracer=tracer,
                        )
                    )
                if flags["use_auditor"]:
                    hooks.append(
                        CodeVerifierHook(
                            run_pytest=m.run_pytest_on_write,
                            tracer=tracer,
                        )
                    )
                    hooks.append(
                        AuditorHook(
                            Auditor(
                                llm,
                                ro_reg,
                                max_steps=aud_max_steps,
                                fail_closed=aud_fail_closed,
                                structured_json=aud_structured,
                            ),
                            wm,
                            tracer=tracer,
                            recipe_verify=list(session.recipe_verify),
                            deterministic_only=bool(aud_cfg.get("deterministic_only", True)),
                            max_audits_per_run=int(aud_cfg.get("max_audits_per_run", 2)),
                        )
                    )
                if flags["use_recovery"]:
                    hooks.append(
                        RecoveryHook(
                            registry,
                            wm,
                            ui,
                            policy=policy,
                            tracer=tracer,
                            session=tree,
                        )
                    )
                if flags["use_memory"] and store is not None:
                    compact_thr = int(
                        m.cfg.get("memory", {}).get("compact_threshold_tokens", 5200)
                    )
                    hooks.append(
                        WorkingMemoryHook(
                            wm,
                            keep_last_turns=keep_turns,
                            compact_threshold_tokens=compact_thr,
                            user_rules_provider=lambda: [
                                r["text"] for r in m.list_user_rules()
                            ],
                            tracer=tracer,
                        )
                    )
                    hooks.append(
                        CheckpointHook(
                            store,
                            session.state,
                            tree,
                            pause_event=session.pause_event,
                            tracer=tracer,
                        )
                    )
                hooks.extend(
                    [
                        tracer,
                        ExtensionSyncHook(session, ext_mgr, m.hub),
                        events_hook,
                    ]
                )

                system_prompt = DEFAULT_SYSTEM
                if episodic is not None:
                    similar = episodic.recall_similar(full_goal, k=2)
                    if similar:
                        hint_lines = ["Benzer geçmiş deneyimler:"]
                        for ep in similar:
                            hint_lines.append(
                                f"- [{ep.outcome}] {ep.goal[:80]} -> {ep.lesson[:140]}"
                            )
                        system_prompt = DEFAULT_SYSTEM + "\n\n" + "\n".join(hint_lines)

                use_subagent_orch = session.use_subagents and bool(
                    HTNPlanner(session.state).ready_tasks()
                )
                if use_subagent_orch:
                    tracer.log(
                        "run.started",
                        step=ctx.step,
                        max_steps=max_steps,
                        mode="manager_executor",
                    )
                    orch = ManagerExecutorOrchestrator(
                        llm=llm,
                        registry=registry,
                        ui=ui,
                        auditor=None,
                        store=store,
                        episodic=episodic,
                        tracer=tracer,
                        isolate_profiles=True,
                        artifacts=art_store,
                    )
                    orch_res = orch.run(
                        session.state,
                        workdir=workdir,
                        max_steps_per_subtask=max(
                            4, max_steps // max(1, len(session.state.plan))
                        ),
                    )
                    summary_text = (
                        "\n".join(orch_res.summaries)
                        or f"Alt-ajan orkestrasyonu bitti ({orch_res.status})."
                    )
                    asst_node = tree.append(
                        "assistant",
                        {"role": "assistant", "content": summary_text},
                        meta={
                            "prompt_tokens": orch_res.prompt_tokens,
                            "completion_tokens": orch_res.completion_tokens,
                            "mode": "manager_executor",
                        },
                    )
                    ui.on_event(asst_node)
                    tracer.log(
                        "run.completed",
                        step=orch_res.total_steps,
                        stopped_by=orch_res.status,
                        steps=orch_res.total_steps,
                        prompt_tokens=orch_res.prompt_tokens,
                        completion_tokens=orch_res.completion_tokens,
                        wall_ms=0,
                    )
                    with session.lock:
                        session.last_prompt_tokens = max(
                            session.last_prompt_tokens, orch_res.prompt_tokens
                        )
                        session.active_exts = set(ext_mgr.active_names())
                    res = type(
                        "_OrchRunResult",
                        (),
                        {
                            "final": summary_text,
                            "steps": orch_res.total_steps,
                            "stopped_by": orch_res.status,
                            "head_node_id": asst_node.node_id,
                        },
                    )()
                else:
                    loop = AgentLoop(
                        llm=llm,
                        registry=registry,
                        session=tree,
                        ui=ui,
                        hooks=hooks,
                        ext_manager=ext_mgr,
                        system_prompt=system_prompt,
                    )
                    res = loop.run(ctx, max_steps=max_steps)

                    if episodic is not None:
                        lesson = (res.final or "").strip()[:140]
                        for node in reversed(tree.active_path()):
                            if node.kind == "tool" and not node.meta.get("ok", True):
                                err_msg = str(
                                    node.meta.get("error") or node.meta.get("error_type") or ""
                                )
                                if err_msg:
                                    lesson = err_msg[:140]
                                    break
                        if not lesson:
                            lesson = f"Durum: {res.stopped_by}"
                        episodic.record(
                            session.id,
                            display_text[:200],
                            res.stopped_by,
                            res.steps,
                            lesson,
                        )
                    with session.lock:
                        session.active_exts = set(ext_mgr.active_names())

            status_map = {
                "done": "tamam",
                "paused": "duraklatıldı",
                "max_steps": "adım sınırı",
                "escalated": "eskalasyon",
                "budget_exhausted": "bütçe doldu",
                "loop_escalated": "döngü kesildi",
            }
            with session.lock:
                session.status = status_map.get(res.stopped_by, res.stopped_by)
                session.state.status = res.stopped_by
                session.state.head_node_id = res.head_node_id
        except Exception as exc:
            with session.lock:
                session.status = "hata"
            session.add_note(f"⚠️ LLM/çalışma hatası: {exc}")
        finally:
            session.fault.set_tracer(None)
            for mext in mcp_exts:
                with contextlib.suppress(Exception):
                    mext.close()
            if store is not None:
                with contextlib.suppress(Exception):
                    store.close()
            if pm is not None:
                with contextlib.suppress(Exception):
                    pm.close()
            if episodic is not None:
                with contextlib.suppress(Exception):
                    episodic.close()
            with session.lock:
                session.running = False
            m._save_index()
            session.run_lock.release()
            m.hub.publish_snapshot(session)

    def start_audit(
        self, session_id: str, model: str | None = None, focus: str = ""
    ) -> WebSession:
        m = self.manager
        session = m.get_session(session_id)
        if not session.run_lock.acquire(blocking=False):
            raise BusyError("Bu oturumda zaten bir görev çalışıyor")

        with session.lock:
            if model:
                session.model = model
            session.running = True
            session.status = "çalışıyor"

        m.hub.publish_snapshot(session)
        t = threading.Thread(
            target=self._audit_worker,
            args=(session, focus),
            daemon=True,
            name=f"rumiaxis-audit-{session.id}",
        )
        t.start()
        return session

    def _audit_worker(self, session: WebSession, focus: str = "") -> None:
        m = self.manager
        workdir = m.get_workspace_dir(session.id)
        try:
            done_tasks = [t for t in session.state.plan if t.status == "done"]
            recipe_verify = list(session.recipe_verify)

            fallback_goal = (session.state.goal or "").strip()
            fallback_reply = ""
            if not done_tasks:
                tree = SessionTree(path=session.session_path)
                for node in reversed(tree.active_path()):
                    if node.kind == "assistant" and not fallback_reply:
                        fallback_reply = str(node.payload.get("content") or "").strip()
                    elif node.kind == "user" and not fallback_goal:
                        fallback_goal = str(
                            node.meta.get("display") or node.payload.get("content") or ""
                        ).strip()
                    if fallback_reply and fallback_goal:
                        break

            if not done_tasks and not fallback_reply and not recipe_verify:
                session.add_note(
                    "Denetlenecek tamamlanmış görev veya asistan yanıtı bulunamadı."
                )
                session.add_tui_entry(
                    "AuditorHook (/audit)",
                    "emerald",
                    "Denetlenecek tamamlanmış görev veya yanıt yok.",
                )
                with session.lock:
                    session.status = "tamam"
                return

            lines: list[str] = []

            if recipe_verify:
                _v_ok, v_results = run_recipe_verifications(workdir, recipe_verify)
                for item in v_results:
                    passed = bool(item.get("passed", False))
                    label = f"{item.get('kind')}:{item.get('target')}"
                    detail = str(item.get("detail") or "")
                    session.add_hook_event(
                        "audit",
                        {
                            "step": session.state.step,
                            "subtask_id": 0,
                            "passed": passed,
                            "reason": f"[verify {label}] {detail}",
                            "conclusive": True,
                        },
                        time.time(),
                    )
                    lines.append(f"[verify {label}] pass={str(passed).lower()} · {detail}")
                m.hub.publish_snapshot(session)

            if done_tasks or fallback_reply:
                ctx = RunContext(run_id=session.id, goal=fallback_goal, workdir=workdir)
                reg = ToolRegistry()
                fs_policy = FilesystemPolicy.from_config(workdir, m.cfg.get("filesystem"))
                for spec in FsCoreExtension(policy=fs_policy).tools(ctx):
                    reg.add(spec)
                ro_names = set(
                    m.cfg.get("auditor", {}).get(
                        "readonly_tools",
                        [
                            "read_file",
                            "read_lines",
                            "search_in_file",
                            "list_files",
                            "list_dir",
                            "search_files",
                            "calculator",
                        ],
                    )
                )
                ro_reg = reg.subset(ro_names)
                aud_cfg = m.cfg.get("auditor", {})
                llm = self.make_llm(session.model)
                auditor = Auditor(
                    llm,
                    ro_reg,
                    max_steps=int(aud_cfg.get("max_steps", 4)),
                    fail_closed=bool(aud_cfg.get("fail_closed", True)),
                    structured_json=bool(aud_cfg.get("structured_json", True)),
                )

                targets: list[tuple[int, str, str]] = []
                if done_tasks:
                    for sub in done_tasks:
                        desc = f"{sub.description} (Odak: {focus})" if focus else sub.description
                        targets.append((sub.id, desc, sub.result))
                elif fallback_reply:
                    desc = fallback_goal or "Son görev yanıtını doğrula"
                    if focus:
                        desc = f"{desc} (Odak: {focus})"
                    targets.append((0, desc, fallback_reply))

                for tid, desc, claim in targets:
                    verdict = auditor.verify(desc, claim, subtask_id=tid)
                    session.add_hook_event(
                        "audit",
                        {
                            "step": session.state.step,
                            "subtask_id": tid,
                            "passed": verdict.passed,
                            "reason": verdict.reason,
                            "conclusive": verdict.conclusive,
                        },
                        time.time(),
                    )
                    prefix = f"#{tid} " if tid else ""
                    lines.append(
                        f"{prefix}{desc[:80]}: pass={str(verdict.passed).lower()} · {verdict.reason}"
                    )
                    m.hub.publish_snapshot(session)

            summary = "\n".join(lines) if lines else "Denetim tamamlandı."
            session.add_note(f"AuditorHook (/audit):\n{summary}")
            session.add_tui_entry("AuditorHook (/audit)", "emerald", summary)
            with session.lock:
                session.status = "tamam"
        except Exception as exc:
            with session.lock:
                session.status = "hata"
            session.add_note(f"⚠️ Denetim hatası: {exc}")
        finally:
            with session.lock:
                session.running = False
            m._save_index()
            session.run_lock.release()
            m.hub.publish_snapshot(session)

    def resolve_approval(self, session_id: str, request_id: str, decision: str) -> bool:
        session = self.manager.get_session(session_id)
        if decision not in ("approve_once", "approve_session", "once", "always", "deny"):
            raise ValueError(f"Geçersiz karar: {decision}")
        with session.lock:
            pending = session.pending_approval
            ev = session.approval_event
            if pending is None or pending.get("request_id") != request_id or ev is None:
                return False
            session.approval_decision = decision
            ev.set()
        return True

    def resolve_escalation(
        self, session_id: str, request_id: str, action: str, guidance: str = ""
    ) -> bool:
        session = self.manager.get_session(session_id)
        if action not in ("continue", "abort"):
            raise ValueError(f"Geçersiz eskalasyon aksiyonu: {action}")
        with session.lock:
            pending = session.pending_escalation
            ev = session.escalation_event
            if pending is None or pending.get("request_id") != request_id or ev is None:
                return False
            act: Literal["continue", "abort"] = "continue" if action == "continue" else "abort"
            session.escalation_result = (act, guidance)
            ev.set()
        return True

    def pause_session(self, session_id: str) -> dict[str, Any]:
        m = self.manager
        session = m.get_session(session_id)
        session.pause_event.set()
        if not session.running:
            with session.lock:
                session.status = "duraklatıldı"
                session.state.status = "paused"
            store = CheckpointStore(m.db_path)
            try:
                store.save(session.state)
            finally:
                store.close()
            m.hub.publish_snapshot(session)
        return {"ok": True, "session_id": session.id, "running": session.running}

    def resume_session(self, session_id: str, guidance: str = "") -> WebSession:
        m = self.manager
        session = m.get_session(session_id)
        if not session.run_lock.acquire(blocking=False):
            raise BusyError("Bu oturumda zaten bir ajan görevi çalışıyor.")

        try:
            store = CheckpointStore(m.db_path)
            try:
                loaded = store.load_latest(session.id)
            finally:
                store.close()

            with session.lock:
                if loaded is not None:
                    session.state = loaded
                resume_step = int(session.state.step)
                goal = (session.state.goal or "").strip()
                open_tasks = [t.description for t in session.state.plan if t.status != "done"]
                if not goal and not guidance.strip():
                    raise ValueError("Devam edilecek kayıtlı görev bulunamadı.")
                resume_prompt = guidance.strip() or (
                    f"Kaldığın {resume_step}. adımdan devam et. "
                    + (
                        f"Kalan alt görevler: {'; '.join(open_tasks)}"
                        if open_tasks
                        else f"Asıl hedef: {goal}"
                    )
                )
                session.running = True
                session.status = "çalışıyor"
                session.pause_event.clear()
        except Exception:
            session.run_lock.release()
            raise

        m._save_index()
        m.hub.publish_snapshot(session)
        t = threading.Thread(
            target=self._run_worker,
            args=(session, resume_prompt, guidance.strip()),
            kwargs={"resume": True, "resume_from_step": resume_step},
            daemon=True,
        )
        t.start()
        return session

    def list_checkpoints(self, session_id: str) -> dict[str, Any]:
        m = self.manager
        session = m.get_session(session_id)
        store = CheckpointStore(m.db_path)
        try:
            steps = store.list_steps(session.id)
            latest = store.load_latest(session.id)
        finally:
            store.close()
        return {
            "session_id": session.id,
            "steps": steps,
            "latest": latest.model_dump() if latest is not None else None,
        }

    def replay_session(
        self, session_id: str, up_to_step: int | None = None
    ) -> dict[str, Any]:
        m = self.manager
        session = m.get_session(session_id)
        trace_path = m.traces_dir / f"trace_{session.id}.jsonl"
        return replay_run(
            trace_path,
            session_path=session.session_path,
            up_to_step=up_to_step,
        )

    def run_tui_command(self, session_id: str, command: str) -> dict[str, Any]:
        m = self.manager
        session = m.get_session(session_id)
        cmd = command.strip()
        if not cmd:
            return m.build_snapshot(session)

        if cmd == "/plan":
            body = HTNPlanner(session.state).render_tree()
            session.add_tui_entry("HTN Görev Ağacı (/plan)", "cyan", body)
        elif cmd == "/ext":
            lines = [
                f"- {meta['name']} [{'AKTİF' if meta['id'] in session.active_exts else 'pasif'}] (+{meta['tokens']}t)"
                for meta in m._ext_catalog_meta
            ]
            session.add_tui_entry("Eklenti Kataloğu (/ext)", "cyan", "\n".join(lines))
        elif cmd == "/tree":
            snap = m.build_snapshot(session)
            if snap["nodes"]:
                lines = [
                    f"{n['parent'] or 'root'} -> {n['id']} ({n['branch']})"
                    for n in snap["nodes"]
                ]
                body = "\n".join(lines)
            else:
                body = "(oturum ağacı boş)"
            session.add_tui_entry("SessionTree (/tree)", "emerald", body)
        elif cmd == "/audit" or cmd.startswith("/audit "):
            focus = cmd[len("/audit") :].strip()
            try:
                self.start_audit(session_id, focus=focus)
                session.add_tui_entry(
                    "AuditorHook (/audit)",
                    "emerald",
                    f"Denetim başlatıldı{f' (odak: {focus})' if focus else ''} — sonuçlar canlı akışa düşecek.",
                )
            except BusyError:
                audits = [
                    e for e in session.hook_events if e["event"] in ("audit", "code_audit")
                ]
                if audits:
                    lines = [
                        f"[{e['event']}] pass={str(e['data'].get('passed', True)).lower()} · {e['data'].get('reason', '')}"
                        for e in audits[-5:]
                    ]
                    body = "\n".join(lines)
                else:
                    body = "Bu oturumda görev çalışıyor; mevcut denetim kaydı yok."
                session.add_tui_entry("AuditorHook (/audit)", "emerald", body)
        else:
            session.add_tui_entry("Kullanıcı", "blue", cmd)
            self.submit(session_id, cmd)

        m.hub.publish_snapshot(session)
        return m.build_snapshot(session)

    def undo_last_run(
        self, session_id: str, run_id: str | None = None
    ) -> dict[str, Any]:
        m = self.manager
        session = m.get_session(session_id)
        workdir = m.get_workspace_dir(session.id)
        trash = TrashManager(workdir)
        summary = trash.undo_last_run(run_id=run_id)
        session.add_note(summary.message)
        session.add_tui_entry(
            "Geri Alma (undo_last_run)",
            "emerald" if summary.ok else "amber",
            summary.message,
        )
        m.hub.publish_snapshot(session)
        return summary.to_dict()
