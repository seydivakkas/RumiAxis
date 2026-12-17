from __future__ import annotations

from rumiaxis.core.interfaces import BaseHook, LLMResponse, RunContext, ToolCall, ToolResult
from rumiaxis.core.session import SessionTree
from rumiaxis.state.checkpoint import CheckpointStore
from rumiaxis.state.schema import TaskState


class CheckpointHook(BaseHook):
    """Her adımda TaskState ve SessionTree head_node_id'yi SQLite'a kaydeder."""

    name = "checkpoint"

    def __init__(
        self,
        store: CheckpointStore,
        state: TaskState,
        session: SessionTree,
    ) -> None:
        self.store = store
        self.state = state
        self.session = session

    def _sync_and_save(self, ctx: RunContext, status_override: str | None = None) -> None:
        self.state.step = ctx.step
        self.state.status = status_override or ctx.status
        self.state.prompt_tokens = ctx.prompt_tokens
        self.state.completion_tokens = ctx.completion_tokens
        self.state.head_node_id = self.session.head_id
        self.store.save(self.state)

    def after_llm(self, ctx: RunContext, response: LLMResponse) -> None:
        override = "done" if not response.tool_calls else None
        self._sync_and_save(ctx, status_override=override)

    def after_tool(
        self, ctx: RunContext, call: ToolCall, result: ToolResult
    ) -> ToolResult:
        self._sync_and_save(ctx)
        return result
