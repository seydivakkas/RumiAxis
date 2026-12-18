from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .classifier import ErrorType


class Action(str, Enum):
    RETRY_SAME = "retry_same"
    RETRY_WITH_HINT = "retry_with_hint"
    REPLAN = "replan"
    ESCALATE = "escalate"


@dataclass
class Policy:
    max_transient_retries: int = 3
    max_schema_retries: int = 2
    max_logic_retries: int = 2
    max_replans: int = 2
    backoff_base_s: float = 1.0


def decide(err: ErrorType, attempts: int, replans: int, policy: Policy) -> Action:
    """attempts: aynı (araç, hata türü) için önceki başarısız deneme sayısı."""
    if err == ErrorType.TRANSIENT:
        if attempts < policy.max_transient_retries:
            return Action.RETRY_SAME
        return Action.REPLAN if replans < policy.max_replans else Action.ESCALATE

    if err == ErrorType.POLICY_DENIED:
        return Action.REPLAN if replans < policy.max_replans else Action.ESCALATE

    if err in (ErrorType.SCHEMA, ErrorType.UNKNOWN_TOOL):
        if attempts < policy.max_schema_retries:
            return Action.RETRY_WITH_HINT
        return Action.REPLAN if replans < policy.max_replans else Action.ESCALATE

    if err == ErrorType.TOOL_LOGIC:
        if attempts < policy.max_logic_retries:
            return Action.RETRY_WITH_HINT
        return Action.REPLAN if replans < policy.max_replans else Action.ESCALATE

    # PLANNING ve SILENT_WRONG
    return Action.REPLAN if replans < policy.max_replans else Action.ESCALATE
