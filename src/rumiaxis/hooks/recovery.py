from __future__ import annotations

import time
from collections import Counter

from rumiaxis.core.interfaces import BaseHook, RunContext, ToolCall, ToolResult, UIBridge
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.recovery.classifier import ErrorType, classify_tool_result
from rumiaxis.recovery.strategies import Action, Policy, decide


class RecoveryHook(BaseHook):
    """Hata sınıflandırma, geri çekilmeli yeniden deneme, ipucu, dallanmalı yeniden planlama
    (Faz 28 SessionTree.checkout) ve eskalasyon.
    """

    name = "recovery"

    def __init__(
        self,
        registry: ToolRegistry,
        wm: WorkingMemory,
        ui: UIBridge,
        policy: Policy | None = None,
        tracer: TracerHook | None = None,
        session: SessionTree | None = None,
        branch_on_replan: bool = True,
    ) -> None:
        self.registry = registry
        self.wm = wm
        self.ui = ui
        self.policy = policy or Policy()
        self.tracer = tracer
        self.session = session
        self.branch_on_replan = branch_on_replan
        self.attempts: Counter[tuple[str, str]] = Counter()
        self.replans: int = 0
        self.last_clean_node_id: str | None = None

    def _hint_for(self, name: str) -> str:
        spec = self.registry.get(name)
        if spec is not None:
            return f"Doğru şema: {spec.parameters}"
        return f"Mevcut araçlar: {self.registry.names()}"

    def after_tool(
        self, ctx: RunContext, call: ToolCall, result: ToolResult
    ) -> ToolResult:
        if result.ok:
            if self.session is not None and self.session.head_id is not None:
                self.last_clean_node_id = self.session.head_id
            return result
        if result.error_type in ("permission_denied", "policy_denied"):
            return result

        err = classify_tool_result(result)
        if err == ErrorType.POLICY_DENIED:
            if self.tracer:
                self.tracer.log(
                    "recovery",
                    step=ctx.step,
                    tool=call.name,
                    error_type=err.value,
                    action="policy_pass_through",
                    attempt=0,
                    replans=self.replans,
                )
            return ToolResult(
                ok=False,
                error_type="policy_denied",
                error=result.error,
                latency_s=result.latency_s,
            )
        key = (call.name, err.value)
        action = decide(err, self.attempts[key], self.replans, self.policy)
        self.attempts[key] += 1

        if self.tracer:
            self.tracer.log(
                "recovery",
                step=ctx.step,
                tool=call.name,
                error_type=err.value,
                action=action.value,
                attempt=self.attempts[key],
                replans=self.replans,
            )

        if action == Action.RETRY_SAME:
            delay = self.policy.backoff_base_s * (2 ** (self.attempts[key] - 1))
            if delay > 0:
                time.sleep(delay)
            retried = self.registry.call(call.name, call.arguments)
            if self.tracer:
                self.tracer.log_tool_completed(ctx.step, call, retried, retry=True)
            if retried.ok and self.session is not None and self.session.head_id is not None:
                self.last_clean_node_id = self.session.head_id
            return retried

        if action == Action.RETRY_WITH_HINT:
            if err in (ErrorType.SCHEMA, ErrorType.UNKNOWN_TOOL):
                msg = f"{result.error}. {self._hint_for(call.name)} Düzelterek tekrar dene."
            else:
                msg = (
                    f"{result.error}. Argümanları, dosya yolunu veya koşulu kontrol edip "
                    "farklı bir adımla devam et."
                )
            return ToolResult(
                ok=False,
                error_type=err.value,
                error=msg,
                latency_s=result.latency_s,
            )

        if action == Action.REPLAN:
            self.replans += 1
            branched_note = ""
            if self.branch_on_replan and self.session is not None:
                target_id = self.last_clean_node_id
                if target_id is None and self.session.active_path():
                    target_id = self.session.active_path()[0].node_id
                if target_id is not None and target_id in self.session.nodes:
                    summary = (
                        f"'{call.name}' çağrısı [{err.value}] hatasıyla başarısız oldu: "
                        f"{result.error[:200]}. Bu yaklaşımı tekrarlama."
                    )
                    self.session.checkout(target_id, branch_summary=summary)
                    branched_note = " Oturum temiz kontrol noktasına dallandırıldı."
                    if self.tracer:
                        self.tracer.log(
                            "branch_recovery",
                            step=ctx.step,
                            checkout_node_id=target_id,
                            reason=err.value,
                        )
            return ToolResult(
                ok=False,
                error_type=err.value,
                error=(
                    f"{result.error}. Bu yaklaşım işe yaramadı.{branched_note} "
                    "Aynısını tekrarlama; farklı bir araç veya yaklaşımla planı güncelle (set_plan)."
                ),
                latency_s=result.latency_s,
            )

        # Action.ESCALATE
        summary = (
            f"Görev: {ctx.goal}\n{self.wm.render()}\n"
            f"Son hata[{err.value}]: {result.error}"
        )
        decision, guidance = self.ui.escalate(summary)
        if self.tracer:
            self.tracer.log(
                "escalation",
                step=ctx.step,
                decision=decision,
            )
        if decision == "abort":
            ctx.status = "escalated"
            return ToolResult(
                ok=False,
                error_type="escalated",
                error="Görev eskalasyon sonucu durduruldu.",
                latency_s=result.latency_s,
            )

        self.replans = 0
        return ToolResult(
            ok=True,
            output=f"İnsan yönergesi: {guidance}",
            latency_s=result.latency_s,
        )
