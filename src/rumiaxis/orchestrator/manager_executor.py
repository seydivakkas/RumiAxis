from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from rumiaxis.core.interfaces import Hook, LLMClient, RunContext, UIBridge
from rumiaxis.core.loop import DEFAULT_SYSTEM, AgentLoop
from rumiaxis.core.profiles import BUILTIN_PROFILES, CapabilityProfile, get_profile
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.hooks.auditor import Auditor
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.hooks.working_memory import WorkingMemoryHook
from rumiaxis.memory.artifacts import ArtifactStore
from rumiaxis.memory.episodic import EpisodicMemory
from rumiaxis.memory.htn import HTNPlanner
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.checkpoint import CheckpointStore
from rumiaxis.state.schema import Subtask, TaskState

_CODER_KEYWORDS = (
    "pytest",
    "py_compile",
    "test",
    "komut",
    "shell",
    "çalıştır",
    "derle",
    "kodla",
    "script",
    "sandbox",
    "lint",
    "run_shell",
)
_WRITE_KEYWORDS = (
    "yaz",
    "oluştur",
    "düzenle",
    "yama",
    "patch",
    "güncelle",
    "kaydet",
    "sil",
    "taşı",
    "değiştir",
    "write",
    "edit",
    "create",
    "update",
    "delete",
    "apply_patch",
)


def infer_step_profile(description: str, explicit_profile: str | None = None) -> str:
    """HTN alt adımı için en dar güvenli yetenek profilini seçer."""
    if explicit_profile:
        cand = explicit_profile.strip().lower()
        if cand in BUILTIN_PROFILES:
            return cand
    low = (description or "").lower()
    if any(kw in low for kw in _CODER_KEYWORDS):
        return "sandbox-coder"
    if any(kw in low for kw in _WRITE_KEYWORDS):
        return "file-organizer"
    return "research-readonly"


@dataclass
class SubagentOutcome:
    subtask_id: int
    profile: str
    tools_exposed: list[str]
    status: str
    passed: bool
    summary: str
    artifact_ids: list[str] = field(default_factory=list)
    steps: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass
class OrchestrationResult:
    status: str  # done | failed | max_subtasks
    completed_subtasks: int
    total_subtasks: int
    total_steps: int
    prompt_tokens: int
    completion_tokens: int
    summaries: list[str] = field(default_factory=list)
    subagent_outcomes: list[SubagentOutcome] = field(default_factory=list)


class ManagerExecutorOrchestrator:
    """Faz 41 + Commit 16: HTN adım bazlı dar profilli izole alt ajan orkestratörü.

    - Manager: HTN görev ağacından bağımlılıkları karşılanmış yaprak alt görevi seçer
      ve adım için en dar yetenek profilini (`research-readonly`, `file-organizer`,
      `sandbox-coder`) atar.
    - Executor (İzole Alt Ajan): Her alt görevi TEMİZ `SessionTree` ve profil
      filtrelenmiş `ToolRegistry` ile yürütür; ara sohbet gürültüsü ana ajana sızmaz.
    - Handoff: Ana ajana yalnızca doğrulanmış kısa özet ve `art_XXX` artifact ID'leri döner.
    - Auditor + EpisodicMemory: Salt okunur doğrulama ve 3. katman deneyim kaydı.
    """

    def __init__(
        self,
        llm: LLMClient,
        registry: ToolRegistry,
        ui: UIBridge,
        auditor: Auditor | None = None,
        store: CheckpointStore | None = None,
        episodic: EpisodicMemory | None = None,
        tracer: TracerHook | None = None,
        executor_hooks_factory: Callable[[Subtask], list[Hook]] | None = None,
        *,
        isolate_profiles: bool = True,
        artifacts: ArtifactStore | None = None,
    ) -> None:
        self.llm = llm
        self.registry = registry
        self.ui = ui
        self.auditor = auditor
        self.store = store
        self.episodic = episodic
        self.tracer = tracer
        self.executor_hooks_factory = executor_hooks_factory
        self.isolate_profiles = isolate_profiles
        self.artifacts = artifacts

    def _episodic_hint(self, goal: str) -> str:
        if self.episodic is None:
            return ""
        hits = self.episodic.recall_similar(goal, k=2)
        if not hits:
            return ""
        lines = ["Benzer geçmiş deneyimler:"]
        for ep in hits:
            lines.append(f"- [{ep.outcome}] {ep.goal[:80]} -> {ep.lesson[:140]}")
        return "\n".join(lines)

    def _scoped_registry(self, profile: CapabilityProfile) -> ToolRegistry:
        if not self.isolate_profiles or not profile.allowed_tools:
            return self.registry
        allowed_existing = {
            name for name in self.registry.names() if profile.allows_tool(name)
        }
        return self.registry.subset(allowed_existing)

    def run(
        self,
        state: TaskState,
        workdir: Path,
        max_steps_per_subtask: int = 8,
        max_total_subtasks: int = 20,
    ) -> OrchestrationResult:
        planner = HTNPlanner(state)
        completed = sum(1 for t in state.plan if t.status == "done")
        total_steps = 0
        pt = state.prompt_tokens
        ct = state.completion_tokens
        summaries: list[str] = []
        subagent_outcomes: list[SubagentOutcome] = []
        executed = 0

        shared_artifacts = self.artifacts if self.artifacts is not None else ArtifactStore()
        hint = self._episodic_hint(state.goal)

        while executed < max_total_subtasks:
            ready = planner.ready_tasks()
            if not ready:
                break

            sub = ready[0]
            executed += 1

            prof_name = (
                infer_step_profile(sub.description, sub.profile)
                if self.isolate_profiles
                else "full"
            )
            sub.profile = prof_name
            cap_profile = get_profile(prof_name)
            sub_reg = self._scoped_registry(cap_profile)

            # Taze bağlam: yalnızca genel hedef, doğrulanmış özetler, mevcut artifact ID'leri ve aktif alt görev
            facts_block = "\n".join(f"- {f}" for f in state.facts[-5:]) or "(henüz yok)"
            art_block = ""
            if state.artifacts:
                art_items = [
                    f"{aid} ({m.get('path')}, {m.get('kind')})"
                    for aid, m in state.artifacts.items()
                ]
                art_block = "MEVCUT ARTIFACT'LER: " + ", ".join(art_items) + "\n"

            sub_goal = (
                f"ANA HEDEF: {state.goal}\n"
                f"DOĞRULANMIŞ OLGULAR:\n{facts_block}\n"
                + art_block
                + (f"{hint}\n" if hint else "")
                + f"ŞİMDİKİ ALT GÖREV (#{sub.id}, profil={prof_name}): {sub.description}\n"
                "Yalnızca bu alt görevi tamamla ve kısa bir özet ver."
            )

            sub_ctx = RunContext(
                run_id=f"{state.task_id}_sub{sub.id}",
                goal=sub_goal,
                workdir=workdir,
            )
            sub_ctx.metadata["artifact_store"] = shared_artifacts

            before_art_ids = set(m["artifact_id"] for m in shared_artifacts.list_metadata())
            sub_state = TaskState(task_id=sub_ctx.run_id, goal=sub.description)
            sub_wm = WorkingMemory(sub_state, artifacts=shared_artifacts)

            fresh_session = SessionTree()
            hooks: list[Hook] = [WorkingMemoryHook(sub_wm, keep_last_turns=4)]
            if self.executor_hooks_factory:
                hooks.extend(self.executor_hooks_factory(sub))
            if self.tracer:
                hooks.append(self.tracer)

            sub_system = (
                f"{DEFAULT_SYSTEM}\n\n{cap_profile.prompt_hint}"
                if cap_profile.prompt_hint
                else DEFAULT_SYSTEM
            )
            loop = AgentLoop(
                llm=self.llm,
                registry=sub_reg,
                session=fresh_session,
                ui=self.ui,
                hooks=hooks,
                system_prompt=sub_system,
            )
            res = loop.run(sub_ctx, max_steps=max_steps_per_subtask)
            total_steps += res.steps
            pt += res.prompt_tokens
            ct += res.completion_tokens

            # Yeni üretilen veya güncellenen artifact ID'lerini üst duruma aktar
            after_meta = shared_artifacts.list_metadata()
            produced_ids: list[str] = []
            for m in after_meta:
                aid = m["artifact_id"]
                state.artifacts[aid] = m
                if aid not in before_art_ids or aid in sub_state.artifacts:
                    produced_ids.append(aid)
            sub.artifact_ids = produced_ids

            passed = res.stopped_by == "done"
            reason = res.final or res.stopped_by
            if passed and self.auditor is not None:
                verdict = self.auditor.verify(sub.description, res.final, subtask_id=sub.id)
                passed = verdict.passed
                reason = verdict.reason
                if self.tracer:
                    self.tracer.log(
                        "audit",
                        step=total_steps,
                        subtask_id=sub.id,
                        passed=verdict.passed,
                        reason=verdict.reason,
                        conclusive=verdict.conclusive,
                    )

            planner.mark_done(sub.id, result=reason, ok=passed)
            art_suffix = f" [artifacts: {', '.join(produced_ids)}]" if produced_ids else ""
            if passed:
                completed += 1
                state.facts.append(
                    f"#{sub.id} [{prof_name}] ({sub.description[:60]}): {reason[:120]}{art_suffix}"
                )
                summaries.append(f"#{sub.id} [{prof_name}] OK: {reason[:120]}{art_suffix}")
            else:
                summaries.append(f"#{sub.id} [{prof_name}] FAIL: {reason[:120]}{art_suffix}")

            outcome = SubagentOutcome(
                subtask_id=sub.id,
                profile=prof_name,
                tools_exposed=sub_reg.names(),
                status=res.stopped_by,
                passed=passed,
                summary=reason[:200],
                artifact_ids=produced_ids,
                steps=res.steps,
                prompt_tokens=res.prompt_tokens,
                completion_tokens=res.completion_tokens,
            )
            subagent_outcomes.append(outcome)

            if self.tracer:
                self.tracer.log(
                    "subagent.completed",
                    step=total_steps,
                    subtask_id=sub.id,
                    profile=prof_name,
                    tools_count=len(outcome.tools_exposed),
                    passed=passed,
                    steps=res.steps,
                    artifact_ids=produced_ids,
                    prompt_tokens=res.prompt_tokens,
                    completion_tokens=res.completion_tokens,
                )

            state.step = total_steps
            state.prompt_tokens = pt
            state.completion_tokens = ct
            if self.store:
                self.store.save(state)

            if not passed:
                break

        if planner.all_done():
            final_status = "done"
        elif executed >= max_total_subtasks:
            final_status = "max_subtasks"
        else:
            final_status = "failed"

        state.status = final_status
        if self.store:
            self.store.save(state)

        if self.episodic is not None:
            lesson = " | ".join(summaries[-3:]) or final_status
            self.episodic.record(
                task_id=state.task_id,
                goal=state.goal,
                outcome=final_status,
                steps=total_steps,
                lesson=lesson,
            )

        return OrchestrationResult(
            status=final_status,
            completed_subtasks=sum(1 for t in state.plan if t.status == "done"),
            total_subtasks=len(state.plan),
            total_steps=total_steps,
            prompt_tokens=pt,
            completion_tokens=ct,
            summaries=summaries,
            subagent_outcomes=subagent_outcomes,
        )
