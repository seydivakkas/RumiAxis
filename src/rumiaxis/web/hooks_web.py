from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.interfaces import BaseHook, LLMResponse, RunContext, ToolCall, ToolResult
from rumiaxis.hooks.fault_injector import PROFILES, FaultInjectorHook
from rumiaxis.hooks.tracer import TracerHook

if TYPE_CHECKING:
    from rumiaxis.web.sessions import WebSession

TRACKED_HOOK_EVENTS = {
    "recovery",
    "audit",
    "code_audit",
    "branch_recovery",
    "escalation",
}


class Hub:
    """Oturum başına WebSocket yayın merkezi (thread-safe)."""

    def __init__(self, snapshot_builder: Callable[["WebSession"], dict[str, Any]]) -> None:
        self._snapshot_builder = snapshot_builder
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queues: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._lock = threading.Lock()

    def set_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        with self._lock:
            self._loop = loop

    def subscribe(self, session_id: str) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        with self._lock:
            self._queues.setdefault(session_id, set()).add(q)
        return q

    def unsubscribe(self, session_id: str, q: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            bucket = self._queues.get(session_id)
            if bucket is not None:
                bucket.discard(q)
                if not bucket:
                    self._queues.pop(session_id, None)

    def publish_event(self, session_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            loop = self._loop
            targets = list(self._queues.get(session_id, ()))
        if loop is None or not targets or loop.is_closed():
            return

        def _deliver() -> None:
            for q in targets:
                if q.full():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(payload)

        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(_deliver)

    def publish_snapshot(self, session: "WebSession") -> None:
        with self._lock:
            loop = self._loop
            targets = list(self._queues.get(session.id, ()))
        if loop is None or not targets or loop.is_closed():
            return
        try:
            snap = self._snapshot_builder(session)
        except Exception:
            return
        self.publish_event(session.id, {"type": "snapshot", "data": snap})


class ArmableFaultHook(FaultInjectorHook):
    """Tek oturum boyunca kalıcı, sonradan profil yüklenebilen hata enjektörü."""

    def __init__(self) -> None:
        super().__init__(profile={}, seed=0)

    def arm(self, name: str) -> None:
        if name not in PROFILES:
            raise ValueError(f"Bilinmeyen hata profili: {name}")
        self.profile = PROFILES[name]
        self.calls.clear()
        self._pending_corrupt = False


class WebTracerHook(TracerHook):
    """Yapılandırılmış telemetri olaylarını hem JSONL'ye hem WebSocket'e yayınlar."""

    def __init__(
        self,
        out_dir: Path | str,
        run_id: str,
        session: "WebSession",
        hub: Hub,
    ) -> None:
        self.session = session
        self.hub = hub
        super().__init__(
            out_dir=out_dir,
            run_id=run_id,
            on_emit=self._emit_ws,
        )

    def _emit_ws(self, rec: dict[str, Any]) -> None:
        self.session.add_telemetry_event(rec)
        self.hub.publish_event(
            self.session.id,
            {"type": "telemetry", "session_id": self.session.id, "data": rec},
        )
        ev_name = rec.get("event")
        if ev_name in TRACKED_HOOK_EVENTS:
            data = {
                k: v
                for k, v in rec.items()
                if k not in ("event", "run_id", "ts")
            }
            self.session.add_hook_event(str(ev_name), data, float(rec.get("ts", time.time())))
            self.hub.publish_snapshot(self.session)


class ExtensionSyncHook(BaseHook):
    """Çalışma sürerken gelen eklenti aç/kapa isteklerini before_llm'de uygular."""

    name = "extension_sync"

    def __init__(
        self,
        session: "WebSession",
        ext_mgr: ExtensionManager,
        hub: Hub,
    ) -> None:
        self.session = session
        self.ext_mgr = ext_mgr
        self.hub = hub

    def before_llm(
        self, ctx: RunContext, messages: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        toggles = self.session.drain_ext_toggles()
        if not toggles:
            return messages
        for ext_name, active in toggles:
            try:
                if active:
                    self.ext_mgr.activate(ext_name)
                else:
                    self.ext_mgr.deactivate(ext_name)
            except Exception as exc:
                self.session.add_note(f"Eklenti güncellenemedi ({ext_name}): {exc}")
        with self.session.lock:
            self.session.active_exts = set(self.ext_mgr.active_names())
        self.hub.publish_snapshot(self.session)
        return messages


class WebEventsHook(BaseHook):
    """Her LLM ve araç adımında canlı token/snapshot güncellemesi yayınlar."""

    name = "web_events"

    def __init__(self, session: "WebSession", hub: Hub) -> None:
        self.session = session
        self.hub = hub

    def after_llm(self, ctx: RunContext, response: LLMResponse) -> None:
        with self.session.lock:
            if response.prompt_tokens:
                self.session.last_prompt_tokens = response.prompt_tokens
            self.session.state.step = ctx.step
            self.session.state.prompt_tokens = ctx.prompt_tokens
            self.session.state.completion_tokens = ctx.completion_tokens
        self.hub.publish_snapshot(self.session)

    def after_tool(
        self, ctx: RunContext, call: ToolCall, result: ToolResult
    ) -> ToolResult:
        self.hub.publish_snapshot(self.session)
        return result
