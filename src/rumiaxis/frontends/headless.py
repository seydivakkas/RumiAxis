from __future__ import annotations

from typing import Literal

from rumiaxis.core.interfaces import RiskLevel, SessionNode, ToolCall


class HeadlessBridge:
    """Toplu deney ve otomatik değerlendirme (eval) için sessiz UI köprüsü."""

    def __init__(self, auto_approve: set[RiskLevel] | None = None) -> None:
        self.auto_approve: set[RiskLevel] = auto_approve or {"read_only", "workspace_write"}
        self.events: list[SessionNode] = []

    def on_event(self, node: SessionNode) -> None:
        self.events.append(node)

    def confirm_action(self, call: ToolCall, risk: RiskLevel) -> bool:
        return risk in self.auto_approve

    def escalate(self, summary: str) -> tuple[Literal["continue", "abort"], str]:
        return ("abort", "")
