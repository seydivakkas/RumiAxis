from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class Subtask(BaseModel):
    id: int
    description: str
    status: str = "open"  # open | done | failed
    result: str = ""
    parent_id: int | None = None
    depends_on: list[int] = Field(default_factory=list)


class TaskState(BaseModel):
    task_id: str
    goal: str
    step: int = 0
    head_node_id: str | None = None
    plan: list[Subtask] = Field(default_factory=list)
    facts: list[str] = Field(default_factory=list)
    recent_results: list[str] = Field(default_factory=list)
    artifacts: dict[str, dict[str, Any]] = Field(default_factory=dict)
    status: str = "running"  # running | done | max_steps | escalated
    prompt_tokens: int = 0
    completion_tokens: int = 0
