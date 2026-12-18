from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Literal

from rumiaxis.core.interfaces import RiskLevel, SessionNode, ToolCall
from rumiaxis.core.trash import build_action_preview

ApprovalDecision = Literal[
    "approve_once", "approve_session", "deny", "once", "always"
]


class WebSocketBridge:
    """UIBridge protokolünü WebSocket yayın ve thread-safe onay/eskalasyon ile uygular.

    - on_event(node): Her SessionNode olayını JSON olarak yayınlar.
    - confirm_action(call, risk): Kullanıcıdan approve_once | approve_session | deny
      kararı gelene kadar threading.Event + timeout ile bekler; diff/dosya listesi
      önizlemesi üretir ve oturumu awaiting_approval durumuna alır.
    - escalate(summary): Kullanıcıdan continue | abort kararı gelene kadar bekler.
    """

    def __init__(
        self,
        publish_fn: Callable[[dict[str, Any]], None],
        auto_approve: set[RiskLevel] | None = None,
        approval_timeout_s: float = 600.0,
        session: Any | None = None,
        on_state_change: Callable[[], None] | None = None,
        workdir: Path | None = None,
        policy: Any | None = None,
        tracer: Any | None = None,
        confirm_critical_writes: bool = True,
    ) -> None:
        self._publish = publish_fn
        self.auto_approve: set[RiskLevel] = (
            set(auto_approve)
            if auto_approve is not None
            else {"read_only", "workspace_write"}
        )
        self.approval_timeout_s = approval_timeout_s
        self.session = session
        self._on_state_change = on_state_change
        self.workdir = workdir
        self.policy = policy
        self.tracer = tracer
        self.confirm_critical_writes = confirm_critical_writes

        self._lock = threading.RLock()
        self.always_allowed: set[str] = (
            session.always_allowed if session is not None else set()
        )
        self._pending_approval: dict[str, Any] | None = None
        self._approval_event: threading.Event | None = None
        self._approval_decision: str | None = None

        self._pending_escalation: dict[str, Any] | None = None
        self._escalation_event: threading.Event | None = None
        self._escalation_result: tuple[Literal["continue", "abort"], str] | None = None

    def set_context(
        self,
        *,
        workdir: Path | None = None,
        policy: Any | None = None,
        tracer: Any | None = None,
    ) -> None:
        if workdir is not None:
            self.workdir = workdir
        if policy is not None:
            self.policy = policy
        if tracer is not None:
            self.tracer = tracer

    @property
    def pending_approval(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._pending_approval) if self._pending_approval else None

    @property
    def pending_escalation(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._pending_escalation) if self._pending_escalation else None

    @staticmethod
    def serialize_node(node: SessionNode) -> dict[str, Any]:
        return {
            "node_id": node.node_id,
            "parent_id": node.parent_id,
            "kind": node.kind,
            "payload": node.payload,
            "ts": node.ts,
            "meta": node.meta,
        }

    def _emit(self, payload: dict[str, Any]) -> None:
        if self.session is not None and "session_id" not in payload:
            payload = {**payload, "session_id": self.session.id}
        self._publish(payload)

    def on_event(self, node: SessionNode) -> None:
        self._emit({"type": "event", "node": self.serialize_node(node)})
        if self._on_state_change is not None:
            self._on_state_change()

    def publish_telemetry(self, rec: dict[str, Any]) -> None:
        self._emit({"type": "telemetry", "data": dict(rec)})

    def confirm_action(self, call: ToolCall, risk: RiskLevel) -> bool:
        preview = build_action_preview(
            self.workdir,
            call.name,
            call.arguments,
            policy=self.policy,
        )
        is_destructive = risk == "destructive"
        is_critical_write = (
            self.confirm_critical_writes
            and call.name == "write_file"
            and bool(preview.get("critical_write"))
        )

        if not is_destructive:
            if self.session is not None and getattr(self.session, "perm", None) == "auto":
                return True
            if not is_critical_write and risk in self.auto_approve:
                return True
            with self._lock:
                if call.name in self.always_allowed:
                    return True

        request_id = uuid.uuid4().hex[:8]
        args_str = ", ".join(
            f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in call.arguments.items()
        )
        text = f"{call.name}({args_str})"
        if call.name == "run_shell":
            subtitle = "Workspace içi kabuk komutu · zaman aşımı 20 sn"
        elif is_destructive:
            subtitle = "Yıkıcı işlem (soft-delete → .agent_trash/) · insan onayı zorunlu"
        elif is_critical_write:
            subtitle = "Kritik dosya düzenleme (büyük üzerine yazma) · diff önizlemesini kontrol edin"
        else:
            subtitle = f"risk: {risk}"

        req_payload = {
            "request_id": request_id,
            "tool": call.name,
            "args": dict(call.arguments),
            "risk": risk,
            "state": "awaiting_approval",
            "text": text,
            "subtitle": subtitle,
            "diff": str(preview.get("diff") or ""),
            "affected_files": list(preview.get("affected_files") or []),
            "soft_delete": bool(preview.get("soft_delete")),
            "critical_write": is_critical_write,
            "allow_session_bypass": not is_destructive,
        }

        ev = threading.Event()
        with self._lock:
            self._pending_approval = req_payload
            self._approval_event = ev
            self._approval_decision = None
        if self.session is not None:
            with self.session.lock:
                self.session.pending_approval = dict(req_payload)
                self.session.approval_event = ev
                self.session.approval_decision = None
                self.session.status = "awaiting_approval"

        if self.tracer is not None:
            log_fn = getattr(self.tracer, "log", None)
            if callable(log_fn):
                log_fn(
                    "approval.requested",
                    step=int(getattr(getattr(self.session, "state", None), "step", 0) or 0),
                    tool=call.name,
                    risk=risk,
                    request_id=request_id,
                    state="awaiting_approval",
                    affected_count=len(req_payload["affected_files"]),
                    soft_delete=req_payload["soft_delete"],
                )

        self._emit({"type": "approval_required", "data": req_payload})
        if self._on_state_change is not None:
            self._on_state_change()

        signaled = ev.wait(timeout=self.approval_timeout_s)
        with self._lock:
            sess_dec = (
                getattr(self.session, "approval_decision", None)
                if self.session is not None
                else None
            )
            raw_decision = (
                (self._approval_decision or sess_dec) if signaled else "deny"
            )
            if raw_decision in ("approve_session", "always") and not is_destructive:
                self.always_allowed.add(call.name)
            allowed = raw_decision in (
                "approve_once",
                "approve_session",
                "once",
                "always",
            )
            self._pending_approval = None
            self._approval_event = None
            self._approval_decision = None

        if self.session is not None:
            with self.session.lock:
                self.session.pending_approval = None
                self.session.approval_event = None
                self.session.approval_decision = None
                self.session.status = "çalışıyor"

        if self.tracer is not None:
            log_fn = getattr(self.tracer, "log", None)
            if callable(log_fn):
                log_fn(
                    "approval.resolved",
                    step=int(getattr(getattr(self.session, "state", None), "step", 0) or 0),
                    tool=call.name,
                    risk=risk,
                    request_id=request_id,
                    decision=raw_decision,
                    allowed=allowed,
                )

        self._emit(
            {
                "type": "approval_resolved",
                "request_id": request_id,
                "decision": raw_decision,
                "allowed": allowed,
            }
        )
        if self._on_state_change is not None:
            self._on_state_change()
        return allowed

    def resolve_approval(self, request_id: str, decision: str) -> bool:
        if decision not in ("approve_once", "approve_session", "deny", "once", "always"):
            raise ValueError(f"Geçersiz onay kararı: {decision}")
        with self._lock:
            if (
                self._pending_approval is None
                or self._pending_approval.get("request_id") != request_id
                or self._approval_event is None
            ):
                return False
            self._approval_decision = decision
            if self.session is not None:
                with self.session.lock:
                    self.session.approval_decision = decision
            self._approval_event.set()
            return True

    def escalate(self, summary: str) -> tuple[Literal["continue", "abort"], str]:
        request_id = uuid.uuid4().hex[:8]
        req_payload = {"request_id": request_id, "summary": summary}
        ev = threading.Event()
        with self._lock:
            self._pending_escalation = req_payload
            self._escalation_event = ev
            self._escalation_result = None
        if self.session is not None:
            with self.session.lock:
                self.session.pending_escalation = dict(req_payload)
                self.session.escalation_event = ev
                self.session.escalation_result = None
                self.session.status = "eskalasyon"

        self._emit({"type": "escalation_required", "data": req_payload})
        if self._on_state_change is not None:
            self._on_state_change()

        signaled = ev.wait(timeout=self.approval_timeout_s)
        with self._lock:
            sess_res = (
                getattr(self.session, "escalation_result", None)
                if self.session is not None
                else None
            )
            result: tuple[Literal["continue", "abort"], str] = (
                (self._escalation_result or sess_res or ("abort", ""))
                if signaled
                else ("abort", "")
            )
            self._pending_escalation = None
            self._escalation_event = None
            self._escalation_result = None

        if self.session is not None:
            with self.session.lock:
                self.session.pending_escalation = None
                self.session.escalation_event = None
                self.session.escalation_result = None
                if result[0] == "continue":
                    self.session.status = "çalışıyor"

        self._emit(
            {
                "type": "escalation_resolved",
                "request_id": request_id,
                "action": result[0],
                "guidance": result[1],
            }
        )
        if self._on_state_change is not None:
            self._on_state_change()
        return result

    def resolve_escalation(
        self, request_id: str, action: str, guidance: str = ""
    ) -> bool:
        if action not in ("continue", "abort"):
            raise ValueError(f"Geçersiz eskalasyon aksiyonu: {action}")
        with self._lock:
            if (
                self._pending_escalation is None
                or self._pending_escalation.get("request_id") != request_id
                or self._escalation_event is None
            ):
                return False
            act: Literal["continue", "abort"] = (
                "continue" if action == "continue" else "abort"
            )
            self._escalation_result = (act, guidance)
            if self.session is not None:
                with self.session.lock:
                    self.session.escalation_result = (act, guidance)
            self._escalation_event.set()
            return True
