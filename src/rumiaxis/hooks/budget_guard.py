from __future__ import annotations

import time
from typing import Any

from rumiaxis.core.interfaces import BaseHook, LLMResponse, RunContext, ToolCall, ToolResult
from rumiaxis.memory.working import WorkingMemory


def build_handoff_summary(
    reason_title: str,
    detail: str,
    ctx: RunContext,
    wm: WorkingMemory | None = None,
) -> str:
    """Bütçe dolumu veya döngü kesintisinde yarım bulgularla dürüst kullanıcı devri üretir."""
    total_tok = int(ctx.prompt_tokens) + int(ctx.completion_tokens)
    lines = [
        f"[{reason_title}] Görev güvenli biçimde durduruldu: {detail}",
        f"İlerleme: {ctx.step} adım, {total_tok} token ({ctx.prompt_tokens} giriş / {ctx.completion_tokens} çıkış).",
    ]
    if wm is not None:
        done_tasks = [t.description for t in wm.state.plan if t.status == "done"]
        open_tasks = [t.description for t in wm.state.plan if t.status != "done"]
        if done_tasks:
            lines.append("Tamamlanan adımlar: " + "; ".join(done_tasks[:5]))
        if open_tasks:
            lines.append("Kalan adımlar: " + "; ".join(open_tasks[:5]))
        if wm.state.artifacts:
            arts = [
                f"{aid} ({m.get('path')})"
                for aid, m in list(wm.state.artifacts.items())[:6]
            ]
            lines.append("Korunan artifact'ler: " + ", ".join(arts))
        if wm.state.facts:
            lines.append(f"Toplanan gözlem sayısı: {len(wm.state.facts)}")
    lines.append("Kalan adımları daraltarak veya yeni yönerge vererek devam edebilirsiniz.")
    return "\n".join(lines)


class BudgetGuardHook(BaseHook):
    """Koşu ve tarif bazlı sert max_steps, max_tokens ve max_wall_s devre kesicisi."""

    name = "budget_guard"

    def __init__(
        self,
        *,
        max_steps: int | None = None,
        max_tokens: int | None = None,
        max_wall_s: float | None = None,
        wm: WorkingMemory | None = None,
        tracer: Any | None = None,
    ) -> None:
        self.max_steps = int(max_steps) if max_steps else None
        self.max_tokens = int(max_tokens) if max_tokens else None
        self.max_wall_s = float(max_wall_s) if max_wall_s else None
        self.wm = wm
        self.tracer = tracer
        self._start_ts: float = 0.0
        self.tripped_reason: str | None = None

    def on_run_start(self, ctx: RunContext, max_steps: int = 15) -> None:
        self._start_ts = time.perf_counter()
        self.tripped_reason = None

    def _elapsed_s(self) -> float:
        if self._start_ts <= 0.0:
            return 0.0
        return max(0.0, time.perf_counter() - self._start_ts)

    def _check_budget(self, ctx: RunContext) -> tuple[str, str] | None:
        total_tok = int(ctx.prompt_tokens) + int(ctx.completion_tokens)
        elapsed_s = self._elapsed_s()

        if self.max_tokens is not None and total_tok >= self.max_tokens:
            return (
                "max_tokens",
                f"Token bütçesi doldu ({total_tok} / {self.max_tokens} token).",
            )
        if self.max_wall_s is not None and elapsed_s >= self.max_wall_s:
            return (
                "max_wall_s",
                f"Süre bütçesi doldu ({elapsed_s:.1f}s / {self.max_wall_s:.1f}s).",
            )
        if self.max_steps is not None and ctx.step > self.max_steps:
            return (
                "max_steps",
                f"Adım bütçesi doldu ({ctx.step} / {self.max_steps} adım).",
            )
        return None

    def _trip(self, ctx: RunContext, limit_type: str, detail: str) -> None:
        if self.tripped_reason is not None:
            return
        self.tripped_reason = limit_type
        ctx.status = "budget_exhausted"
        ctx.metadata["handoff_summary"] = build_handoff_summary(
            "BÜTÇE DOLDU", detail, ctx, self.wm
        )
        eff_tracer = self.tracer or ctx.metadata.get("tracer")
        if eff_tracer is not None:
            log_fn = getattr(eff_tracer, "log", None)
            if callable(log_fn):
                log_fn(
                    "budget.exhausted",
                    step=ctx.step,
                    limit_type=limit_type,
                    used_tokens=int(ctx.prompt_tokens) + int(ctx.completion_tokens),
                    max_tokens=self.max_tokens or 0,
                    steps=ctx.step,
                    max_steps=self.max_steps or 0,
                    wall_ms=int(round(self._elapsed_s() * 1000)),
                    max_wall_ms=int(round((self.max_wall_s or 0.0) * 1000)),
                )

    def after_llm(self, ctx: RunContext, response: LLMResponse) -> None:
        if ctx.status != "running":
            return
        hit = self._check_budget(ctx)
        if hit is not None:
            self._trip(ctx, hit[0], hit[1])

    def before_tool(self, ctx: RunContext, call: ToolCall) -> ToolCall | ToolResult:
        if ctx.status == "budget_exhausted":
            return ToolResult(
                ok=False,
                error_type="budget_exhausted",
                error="Bütçe sınırı dolduğu için ek araç çağrısı iptal edildi.",
            )
        hit = self._check_budget(ctx)
        if hit is not None:
            self._trip(ctx, hit[0], hit[1])
            return ToolResult(
                ok=False,
                error_type="budget_exhausted",
                error=hit[1],
            )
        return call
