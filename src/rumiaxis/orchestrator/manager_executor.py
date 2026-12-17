from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from rumiaxis.core.interfaces import Hook, LLMClient, RunContext, UIBridge
from rumiaxis.core.loop import AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.hooks.auditor import Auditor
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.memory.episodic import EpisodicMemory
from rumiaxis.memory.htn import HTNPlanner
from rumiaxis.state.checkpoint import CheckpointStore
from rumiaxis.state.schema import Subtask, TaskState


@dataclass
class OrchestrationResult:
    status: str  # done | failed | max_subtasks
    completed_subtasks: int
    total_subtasks: int
    total_steps: int
    prompt_tokens: int
    completion_tokens: int
    summaries: list[str] = field(default_factory=list)


class ManagerExecutorOrchestrator:
    """Faz 41: Tek yerel model üzerinde taze bağlamlı Manager-Executor-Auditor döngüsü.

    - Manager: HTN görev ağacından bağımlılıkları karşılanmış bir sonraki yaprak alt görevi seçer.
    - Executor: Her alt görevi TEMİZ bir SessionTree ile yürütür (8 GB VRAM bağlam kontrolü).
    - Auditor: İsteğe bağlı salt okunur doğrulama ile sonucu onaylar veya reddeder.
    - EpisodicMemory: Görev bitiminde deneyimi 3. bellek katmanına kaydeder.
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
    ) -> None:
        self.llm = llm
        self.registry = registry
        self.ui = ui
        self.auditor = auditor
        self.store = store
        self.episodic = episodic
        self.tracer = tracer
        self.executor_hooks_factory = executor_hooks_factory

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
        executed = 0

        hint = self._episodic_hint(state.goal)

        while executed < max_total_subtasks:
            ready = planner.ready_tasks()
            if not ready:
                break

            sub = ready[0]
            executed += 1

            # Taze bağlam: yalnızca genel hedef, tamamlanmış olgular ve aktif alt görev gider
            facts_block = "\n".join(f"- {f}" for f in state.facts[-5:]) or "(henüz yok)"
            sub_goal = (
                f"ANA HEDEF: {state.goal}\n"
                f"DOĞRULANMIŞ OLGULAR:\n{facts_block}\n"
                + (f"{hint}\n" if hint else "")
                + f"ŞİMDİKİ ALT GÖREV (#{sub.id}): {sub.description}\n"
                "Yalnızca bu alt görevi tamamla ve kısa bir özet ver."
            )

            sub_ctx = RunContext(
                run_id=f"{state.task_id}_sub{sub.id}",
                goal=sub_goal,
                workdir=workdir,
            )
            fresh_session = SessionTree()
            hooks = list(self.executor_hooks_factory(sub)) if self.executor_hooks_factory else []
            if self.tracer:
                hooks.append(self.tracer)

            loop = AgentLoop(
                llm=self.llm,
                registry=self.registry,
                session=fresh_session,
                ui=self.ui,
                hooks=hooks,
            )
            res = loop.run(sub_ctx, max_steps=max_steps_per_subtask)
            total_steps += res.steps
            pt += res.prompt_tokens
            ct += res.completion_tokens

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
            if passed:
                completed += 1
                state.facts.append(f"#{sub.id} ({sub.description[:60]}): {reason[:120]}")
                summaries.append(f"#{sub.id} OK: {reason[:120]}")
            else:
                summaries.append(f"#{sub.id} FAIL: {reason[:120]}")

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
        )
