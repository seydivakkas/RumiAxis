from __future__ import annotations

import json
import threading
import uuid
from typing import TYPE_CHECKING, Literal

from rumiaxis.core.interfaces import RiskLevel, SessionNode, ToolCall

if TYPE_CHECKING:
    from rumiaxis.web.runtime import Hub, WebSession


class WebUIBridge:
    """AgentLoop UIBridge sözleşmesini canlı WebSocket oturumuna bağlar."""

    def __init__(
        self,
        session: WebSession,
        hub: Hub,
        approval_timeout_s: float = 600.0,
    ) -> None:
        self.session = session
        self.hub = hub
        self.approval_timeout_s = approval_timeout_s

    def on_event(self, node: SessionNode) -> None:
        self.hub.publish_snapshot(self.session)

    def confirm_action(self, call: ToolCall, risk: RiskLevel) -> bool:
        if self.session.perm == "auto":
            return True
        if risk in {"read_only", "workspace_write"}:
            return True
        if call.name in self.session.always_allowed:
            return True

        request_id = uuid.uuid4().hex[:8]
        args_str = ", ".join(
            f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in call.arguments.items()
        )
        text = f"{call.name}({args_str})"
        subtitle = (
            "Workspace içi bağımsız subprocess · zaman aşımı 20 sn"
            if call.name == "run_shell"
            else f"risk: {risk}"
        )

        ev = threading.Event()
        with self.session.lock:
            self.session.pending_approval = {
                "request_id": request_id,
                "tool": call.name,
                "args": dict(call.arguments),
                "risk": risk,
                "text": text,
                "subtitle": subtitle,
            }
            self.session.approval_event = ev
            self.session.approval_decision = None
            self.session.status = "onay bekliyor"

        self.hub.publish_snapshot(self.session)

        signaled = ev.wait(timeout=self.approval_timeout_s)
        with self.session.lock:
            decision = self.session.approval_decision if signaled else "deny"
            if decision == "always":
                self.session.always_allowed.add(call.name)
            allowed = decision in ("once", "always")
            self.session.pending_approval = None
            self.session.approval_event = None
            self.session.approval_decision = None
            self.session.status = "çalışıyor"

        self.hub.publish_snapshot(self.session)
        return allowed

    def escalate(self, summary: str) -> tuple[Literal["continue", "abort"], str]:
        request_id = uuid.uuid4().hex[:8]
        ev = threading.Event()
        with self.session.lock:
            self.session.pending_escalation = {
                "request_id": request_id,
                "summary": summary,
            }
            self.session.escalation_event = ev
            self.session.escalation_result = None
            self.session.status = "eskalasyon"

        self.hub.publish_snapshot(self.session)

        signaled = ev.wait(timeout=self.approval_timeout_s)
        with self.session.lock:
            result = self.session.escalation_result if signaled else ("abort", "")
            self.session.pending_escalation = None
            self.session.escalation_event = None
            self.session.escalation_result = None
            if result[0] == "continue":
                self.session.status = "çalışıyor"

        self.hub.publish_snapshot(self.session)
        return result
