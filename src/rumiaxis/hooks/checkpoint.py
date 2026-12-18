from __future__ import annotations

import threading
from typing import Any

from rumiaxis.core.interfaces import BaseHook, LLMResponse, RunContext, ToolCall, ToolResult
from rumiaxis.core.session import SessionTree
from rumiaxis.state.checkpoint import CheckpointStore
from rumiaxis.state.schema import TaskState


class CheckpointHook(BaseHook):
    """Her HTN/araç adımında TaskState, artifact referansları ve araç geçmişini SQLite'a kaydeder.

    `pause_event` verildiğinde kooperatif duraklatmayı (`ctx.status = "paused"`)
    destekler; bağlantı kopması veya duraklatma sonrası kaldığı adımdan devam
    edilebilir.
    """

    name = "checkpoint"

    def __init__(
        self,
        store: CheckpointStore,
        state: TaskState,
        session: SessionTree,
        *,
        pause_event: threading.Event | None = None,
        tracer: Any | None = None,
    ) -> None:
        self.store = store
        self.state = state
        self.session = session
        self.pause_event = pause_event
        self.tracer = tracer

    def _sync_and_save(self, ctx: RunContext, status_override: str | None = None) -> None:
        self.state.step = ctx.step
        self.state.status = status_override or ctx.status
        self.state.prompt_tokens = ctx.prompt_tokens
        self.state.completion_tokens = ctx.completion_tokens
        self.state.head_node_id = self.session.head_id
        self.store.save(self.state)

    def _check_pause(self, ctx: RunContext) -> bool:
        if self.pause_event is None or not self.pause_event.is_set():
            return False
        if ctx.status == "paused":
            return True
        ctx.status = "paused"
        open_subs = sum(1 for t in self.state.plan if t.status != "done")
        ctx.metadata["handoff_summary"] = (
            f"[DURAKLATILDI] Oturum {ctx.step}. adımda kontrol noktasına kaydedildi "
            f"(kalan HTN adımı: {open_subs}). Devam et (resume) ile kaldığınız yerden sürdürebilirsiniz."
        )
        self._sync_and_save(ctx, status_override="paused")
        eff_tracer = self.tracer or ctx.metadata.get("tracer")
        if eff_tracer is not None:
            log_fn = getattr(eff_tracer, "log", None)
            if callable(log_fn):
                log_fn(
                    "run.paused",
                    step=ctx.step,
                    head_node_id=self.session.head_id or "",
                    open_subtasks=open_subs,
                    artifact_count=len(self.state.artifacts),
                )
        return True

    def before_llm(
        self, ctx: RunContext, messages: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        self._check_pause(ctx)
        return messages

    def after_llm(self, ctx: RunContext, response: LLMResponse) -> None:
        override = "done" if not response.tool_calls else None
        self._sync_and_save(ctx, status_override=override)

    def after_tool(
        self, ctx: RunContext, call: ToolCall, result: ToolResult
    ) -> ToolResult:
        # Ham argüman veya dosya içeriği saklamadan yalnızca kompakt araç geçmişi kaydet
        self.state.tool_history.append(
            {
                "step": ctx.step,
                "tool": call.name,
                "ok": bool(result.ok),
                "error_type": str(result.error_type or ""),
                "latency_ms": int(round(result.latency_s * 1000)),
            }
        )
        if len(self.state.tool_history) > 100:
            self.state.tool_history = self.state.tool_history[-100:]
        self._sync_and_save(ctx)
        self._check_pause(ctx)
        return result

    def on_run_end(self, ctx: RunContext, stopped_by: str, wall_s: float = 0.0) -> None:
        self._sync_and_save(ctx, status_override=stopped_by)
