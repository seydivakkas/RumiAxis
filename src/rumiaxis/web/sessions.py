from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.interfaces import (
    BaseHook,
    LLMResponse,
    RunContext,
    SessionNode,
    ToolCall,
    ToolResult,
)
from rumiaxis.core.loop import DEFAULT_SYSTEM
from rumiaxis.core.profiles import get_profile
from rumiaxis.core.session import SessionTree
from rumiaxis.core.trash import TrashManager
from rumiaxis.hooks.fault_injector import PROFILES, FaultInjectorHook
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.memory.episodic import EpisodicMemory
from rumiaxis.memory.htn import HTNPlanner
from rumiaxis.memory.persistent import PersistentMemory
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.checkpoint import CheckpointStore
from rumiaxis.state.schema import TaskState
from rumiaxis.web.workspace_security import workspace_display_label

if TYPE_CHECKING:
    from rumiaxis.web.runtime import SessionManager

TRACKED_HOOK_EVENTS = {
    "recovery",
    "audit",
    "code_audit",
    "branch_recovery",
    "escalation",
}

DEFAULT_SESSION_TITLE = "Yeni yerel görev"

ABLATION_FLAGS: dict[str, dict[str, bool]] = {
    "baseline": {"use_memory": False, "use_recovery": False, "use_auditor": False},
    "stateful": {"use_memory": True, "use_recovery": False, "use_auditor": False},
    "no_audit": {"use_memory": True, "use_recovery": True, "use_auditor": False},
    "full": {"use_memory": True, "use_recovery": True, "use_auditor": True},
}

ABLATION_COMPONENTS: list[dict[str, Any]] = [
    {
        "name": "AgentLoop + fs_core",
        "desc": "Yalın çekirdek, read_lines, search_in_file ve apply_patch (SHA-256 hash)",
        "in": ["baseline", "stateful", "no_audit", "full"],
    },
    {
        "name": "FilesystemPolicy + İzin Duvarı",
        "desc": "Kök mount (ro/rw), traversal/symlink engeli ve hassas dosya filtresi",
        "in": ["baseline", "stateful", "no_audit", "full"],
    },
    {
        "name": "WorkingMemory + ArtifactStore",
        "desc": "Tablo/CSV kesilmeden disk artifact deposu + otomatik bağlam sıkıştırma",
        "in": ["stateful", "no_audit", "full"],
    },
    {
        "name": "Checkpoint + Resume + Replay",
        "desc": "SQLite WAL kontrol noktası, duraklat/devam ve deterministik trace replay",
        "in": ["stateful", "no_audit", "full"],
    },
    {
        "name": "BudgetGuard + LoopGuard",
        "desc": "Sert adım/token/süre bütçesi, imza tabanlı döngü kırıcı ve devre kesici",
        "in": ["no_audit", "full"],
    },
    {
        "name": "RecoveryHook + SessionTree",
        "desc": "RETRY_SAME, ipucu enjeksiyonu ve dallanmış oturum geri sarma (checkout)",
        "in": ["no_audit", "full"],
    },
    {
        "name": "Approval Gate + .agent_trash",
        "desc": "3 kademeli risk, satır içi diff önizleme, soft-delete ve tek tık undo",
        "in": ["baseline", "stateful", "no_audit", "full"],
    },
    {
        "name": "Docker Ephemeral Sandbox",
        "desc": "--network=none, --read-only, CPU/RAM/PID kotası ve gizlilik filtresi",
        "in": ["stateful", "no_audit", "full"],
    },
    {
        "name": "AuditorHook + Recipe Verify",
        "desc": "Fail-closed yapılandırılmış JSON denetim + py_compile/pytest/file_exists",
        "in": ["full"],
    },
    {
        "name": "HTN + İzole Alt-Ajanlar",
        "desc": "Adım bazlı yetenek profili (CapabilityProfile) ile temiz bağlam delegasyonu",
        "in": ["full"],
    },
    {
        "name": "Episodic + Kullanıcı Kuralları",
        "desc": "FTS5 episodik geri çağırma ve arayüzden düzenlenebilir kalıcı kurallar",
        "in": ["full"],
    },
    {
        "name": "MCP Risk Köprüsü + Tetikleyiciler",
        "desc": "4 kademeli MCP politika duvarı, zamanlanmış tarifler ve klasör onay kuyruğu",
        "in": ["stateful", "no_audit", "full"],
    },
]


class BusyError(RuntimeError):
    """Aynı oturumda başka bir ajan görevi çalışırken yeni görev istendiğinde fırlatılır."""


class Hub:
    """Oturum başına WebSocket yayın merkezi (thread-safe)."""

    def __init__(self, snapshot_builder: Callable[[WebSession], dict[str, Any]]) -> None:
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

    def publish_snapshot(self, session: WebSession) -> None:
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
        session: WebSession,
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
        session: WebSession,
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

    def __init__(self, session: WebSession, hub: Hub) -> None:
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


@dataclass
class WebSession:
    id: str
    title: str
    model: str
    perm: str
    status: str
    created: float
    session_path: Path
    state: TaskState
    condition: str = "full"
    profile: str = "full"
    use_subagents: bool = False
    workspace_dir: Path | None = None
    max_steps_override: int | None = None
    max_tokens_override: int | None = None
    max_wall_s_override: float | None = None
    active_recipe_id: str | None = None
    recipe_verify: list[dict[str, Any]] = field(default_factory=list)
    active_exts: set[str] = field(default_factory=lambda: {"fs_core", "memory_fts"})
    always_allowed: set[str] = field(default_factory=set)
    hook_events: list[dict[str, Any]] = field(default_factory=list)
    telemetry_events: list[dict[str, Any]] = field(default_factory=list)
    notes: list[dict[str, Any]] = field(default_factory=list)
    tui_extra: list[dict[str, Any]] = field(default_factory=list)
    pending_approval: dict[str, Any] | None = None
    pending_escalation: dict[str, Any] | None = None
    running: bool = False
    fault: ArmableFaultHook = field(default_factory=ArmableFaultHook)
    pending_ext_toggles: list[tuple[str, bool]] = field(default_factory=list)
    last_prompt_tokens: int = 0
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    run_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    approval_event: threading.Event | None = field(default=None, repr=False)
    approval_decision: str | None = field(default=None, repr=False)
    escalation_event: threading.Event | None = field(default=None, repr=False)
    escalation_result: tuple[Literal["continue", "abort"], str] | None = field(
        default=None, repr=False
    )
    pause_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def add_hook_event(self, event: str, data: dict[str, Any], ts: float) -> None:
        with self.lock:
            self.hook_events.append(
                {
                    "id": f"hk_{uuid.uuid4().hex[:8]}",
                    "event": event,
                    "data": data,
                    "ts": ts,
                }
            )

    def add_telemetry_event(self, rec: dict[str, Any]) -> None:
        with self.lock:
            self.telemetry_events.append(dict(rec))
            if len(self.telemetry_events) > 500:
                self.telemetry_events = self.telemetry_events[-500:]

    def add_note(self, text: str) -> None:
        with self.lock:
            self.notes.append({"ts": time.time(), "text": text})

    def add_tui_entry(self, title: str, color: str, body: str) -> None:
        with self.lock:
            self.tui_extra.append(
                {"ts": time.time(), "title": title, "color": color, "body": body}
            )

    def queue_ext_toggle(self, name: str, active: bool) -> None:
        with self.lock:
            self.pending_ext_toggles.append((name, active))

    def drain_ext_toggles(self) -> list[tuple[str, bool]]:
        with self.lock:
            items = list(self.pending_ext_toggles)
            self.pending_ext_toggles.clear()
            return items


class SessionStoreService:
    """Oturum yaşam döngüsü, kalıcılık, bellek sorguları ve snapshot üretim servisi."""

    def __init__(self, manager: "SessionManager") -> None:
        self.manager = manager
        self._lock = threading.RLock()
        self._sessions: dict[str, WebSession] = {}

    @property
    def sessions(self) -> dict[str, WebSession]:
        return self._sessions

    def load_sessions(self) -> None:
        m = self.manager
        if not m.index_path.exists():
            return
        try:
            raw = json.loads(m.index_path.read_text(encoding="utf-8"))
        except Exception:
            return
        store = CheckpointStore(m.db_path)
        try:
            for item in raw:
                sid = str(item["id"])
                loaded_state = store.load_latest(sid)
                if loaded_state is None:
                    loaded_state = TaskState(task_id=sid, goal=str(item.get("title", "")))
                status = str(item.get("status", "hazır"))
                if status in ("çalışıyor", "onay bekliyor"):
                    status = "hazır"
                ws_dir: Path | None = None
                raw_ws = str(item.get("workspace_dir") or "").strip()
                if raw_ws:
                    try:
                        ws_dir = m._validate_workspace_candidate(raw_ws, allow_create=False)
                    except Exception:
                        ws_dir = None
                sess = WebSession(
                    id=sid,
                    title=str(item.get("title", DEFAULT_SESSION_TITLE)),
                    model=str(item.get("model", m.default_model)),
                    perm=str(item.get("perm", "smart")),
                    status=status,
                    created=float(item.get("created", time.time())),
                    session_path=m.sessions_dir / f"session_{sid}.jsonl",
                    state=loaded_state,
                    condition=str(item.get("condition", "full"))
                    if item.get("condition") in ABLATION_FLAGS
                    else "full",
                    profile=str(item.get("profile") or "full"),
                    use_subagents=bool(item.get("use_subagents", False)),
                    workspace_dir=ws_dir,
                    active_exts=set(item.get("active_exts") or ["fs_core", "memory_fts"]),
                )
                sess.hook_events = self._load_trace_hook_events(sid)
                sess.telemetry_events = self._load_trace_telemetry_events(sid)
                self._sessions[sid] = sess
        finally:
            store.close()

    def _load_trace_telemetry_events(self, session_id: str) -> list[dict[str, Any]]:
        trace_path = self.manager.traces_dir / f"trace_{session_id}.jsonl"
        if not trace_path.exists():
            return []
        events: list[dict[str, Any]] = []
        for line in trace_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "event" in rec:
                events.append(rec)
        return events[-500:]

    def _load_trace_hook_events(self, session_id: str) -> list[dict[str, Any]]:
        trace_path = self.manager.traces_dir / f"trace_{session_id}.jsonl"
        if not trace_path.exists():
            return []
        events: list[dict[str, Any]] = []
        for idx, line in enumerate(trace_path.read_text(encoding="utf-8").splitlines()):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            ev = rec.get("event")
            if ev in TRACKED_HOOK_EVENTS:
                data = {
                    k: v
                    for k, v in rec.items()
                    if k not in ("run_id", "ts", "event")
                }
                events.append(
                    {
                        "id": f"hk_{session_id}_{idx}",
                        "event": ev,
                        "data": data,
                        "ts": float(rec.get("ts", 0.0)),
                    }
                )
        return events

    def save_index(self) -> None:
        with self._lock:
            ordered = sorted(
                self._sessions.values(), key=lambda s: s.created, reverse=True
            )
            data = [
                {
                    "id": s.id,
                    "title": s.title,
                    "model": s.model,
                    "perm": s.perm,
                    "status": s.status,
                    "created": s.created,
                    "condition": s.condition,
                    "profile": s.profile,
                    "use_subagents": s.use_subagents,
                    "workspace_dir": str(s.workspace_dir.resolve()) if s.workspace_dir else None,
                    "active_exts": sorted(s.active_exts),
                }
                for s in ordered
            ]
        self.manager.index_path.parent.mkdir(parents=True, exist_ok=True)
        self.manager.index_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            ordered = sorted(
                self._sessions.values(), key=lambda s: s.created, reverse=True
            )
            return [
                {
                    "id": s.id,
                    "title": s.title,
                    "status": s.status,
                    "model": s.model,
                    "steps": s.state.step,
                    "workspace_label": workspace_display_label(
                        self.manager.root, s.workspace_dir or self.manager.workspace_dir
                    ),
                }
                for s in ordered
            ]

    def any_running(self) -> bool:
        with self._lock:
            return any(s.running for s in self._sessions.values())

    def get_session(self, session_id: str) -> WebSession:
        with self._lock:
            sess = self._sessions.get(session_id)
        if sess is None:
            raise KeyError(f"Bilinmeyen oturum: {session_id}")
        return sess

    def create(
        self,
        model: str | None = None,
        perm: str = "smart",
        profile: str | None = None,
        workspace_dir: Path | None = None,
    ) -> WebSession:
        m = self.manager
        sid = f"rumi_{uuid.uuid4().hex[:6]}"
        chosen_model = model or m.default_model
        chosen_perm = perm if perm in ("smart", "auto", "chat") else "smart"
        default_prof = str((m.cfg.get("profiles") or {}).get("default", "full"))
        cap_profile = get_profile(profile or default_prof)
        sess = WebSession(
            id=sid,
            title=DEFAULT_SESSION_TITLE,
            model=chosen_model,
            perm=chosen_perm,
            status="hazır",
            created=time.time(),
            session_path=m.sessions_dir / f"session_{sid}.jsonl",
            state=TaskState(task_id=sid, goal=""),
            profile=cap_profile.name,
            workspace_dir=workspace_dir.resolve() if workspace_dir is not None else None,
            active_exts=set(cap_profile.default_extensions),
        )
        with self._lock:
            self._sessions[sid] = sess
        self.save_index()
        return sess

    def delete_session(self, session_id: str, *, archive: bool = False) -> bool:
        """Oturumu bellekten, sessions.json'dan, diskten ve SQLite checkpoint'ten temizler."""
        m = self.manager
        session = self.get_session(session_id)
        with session.lock:
            if session.running:
                raise BusyError(
                    "Çalışan oturum silinemez; önce duraklatın veya tamamlanmasını bekleyin."
                )

        with self._lock:
            removed = self._sessions.pop(session_id, None)
        if removed is None:
            return False

        self.save_index()

        art_dir = m.state_dir / "artifacts" / session_id
        trace_path = m.traces_dir / f"trace_{session_id}.jsonl"

        if archive:
            arch_dir = m.state_dir / "archived" / session_id
            arch_dir.mkdir(parents=True, exist_ok=True)
            if session.session_path.exists():
                with contextlib.suppress(OSError):
                    shutil.move(
                        str(session.session_path), str(arch_dir / session.session_path.name)
                    )
            if trace_path.exists():
                with contextlib.suppress(OSError):
                    shutil.move(str(trace_path), str(arch_dir / trace_path.name))
            if art_dir.exists():
                with contextlib.suppress(OSError):
                    shutil.move(str(art_dir), str(arch_dir / "artifacts"))
        else:
            if session.session_path.exists():
                with contextlib.suppress(OSError):
                    session.session_path.unlink()
            if trace_path.exists():
                with contextlib.suppress(OSError):
                    trace_path.unlink()
            if art_dir.exists():
                with contextlib.suppress(OSError):
                    shutil.rmtree(art_dir, ignore_errors=True)

        store = CheckpointStore(m.db_path)
        try:
            store.delete(session_id)
        finally:
            store.close()
        return True

    def toggle_htn(self, session_id: str, task_id: int) -> WebSession:
        session = self.get_session(session_id)
        if task_id == 0:
            return session
        with session.lock:
            planner = HTNPlanner(session.state)
            sub = planner.get(task_id)
            if sub is not None:
                sub.status = "open" if sub.status == "done" else "done"
                planner._rollup_parents(sub.parent_id)
                store = CheckpointStore(self.manager.db_path)
                try:
                    store.save(session.state)
                finally:
                    store.close()
        self.manager.hub.publish_snapshot(session)
        return session

    def list_extensions(self, session_id: str | None = None) -> list[dict[str, Any]]:
        active_set: set[str] | None = None
        if session_id is not None:
            active_set = set(self.get_session(session_id).active_exts)
        return [
            {
                "id": m["id"],
                "name": m["name"],
                "desc": m["desc"],
                "tokens": m["tokens"],
                "active": (m["id"] in active_set)
                if active_set is not None
                else (m["id"] in {"fs_core", "memory_fts"}),
                "locked": m["locked"],
            }
            for m in self.manager._ext_catalog_meta
        ]

    def toggle_extension(
        self, session_id: str, name: str, active: bool | None = None
    ) -> WebSession:
        session = self.get_session(session_id)
        meta = next((m for m in self.manager._ext_catalog_meta if m["id"] == name), None)
        if meta is None:
            raise KeyError(f"Bilinmeyen eklenti: {name}")
        if meta["locked"]:
            raise ValueError(f"'{name}' eklentisi kilitli ve değiştirilemez.")
        with session.lock:
            next_active = (name not in session.active_exts) if active is None else active
            if next_active:
                session.active_exts.add(name)
            else:
                session.active_exts.discard(name)
            if session.running:
                session.queue_ext_toggle(name, next_active)
        self.save_index()
        self.manager.hub.publish_snapshot(session)
        return session

    def checkout(
        self,
        session_id: str,
        node_id: str,
        branch_summary: str | None = None,
    ) -> WebSession:
        session = self.get_session(session_id)
        summary = (branch_summary or "").strip() or "Kullanıcı bu düğüme geri sardı"
        with session.lock:
            if session.running:
                raise BusyError("Görev çalışırken dallanma yapılamaz")
            tree = SessionTree(path=session.session_path)
            node = tree.checkout(node_id, branch_summary=summary)
            session.state.head_node_id = node.node_id
        self.manager.hub.publish_snapshot(session)
        return session

    def reset(self, session_id: str) -> WebSession:
        session = self.get_session(session_id)
        with session.lock:
            if session.running:
                raise BusyError("Görev çalışırken oturum sıfırlanamaz")
            if session.session_path.exists():
                bak = session.session_path.with_name(
                    f"{session.session_path.name}.bak.{int(time.time())}"
                )
                session.session_path.rename(bak)
            session.state = TaskState(task_id=session.id, goal="")
            session.hook_events.clear()
            session.telemetry_events.clear()
            session.notes.clear()
            session.tui_extra.clear()
            session.always_allowed.clear()
            session.last_prompt_tokens = 0
            session.status = "hazır"
        self.save_index()
        self.manager.hub.publish_snapshot(session)
        return session

    def arm_fault(self, session_id: str, profile: str = "transient") -> WebSession:
        session = self.get_session(session_id)
        session.fault.arm(profile)
        session.add_tui_entry(
            "FaultInjectorHook",
            "amber",
            f"'{profile}' hata profili silahlandırıldı.",
        )
        self.manager.hub.publish_snapshot(session)
        return session

    def set_condition(self, session_id: str, condition: str) -> WebSession:
        if condition not in ABLATION_FLAGS:
            raise ValueError(f"Geçersiz ablasyon koşulu: {condition}")
        session = self.get_session(session_id)
        flags = ABLATION_FLAGS[condition]
        with session.lock:
            session.condition = condition
            if flags["use_memory"]:
                session.active_exts.add("memory_fts")
            else:
                session.active_exts.discard("memory_fts")
                session.active_exts.discard("shell_sandbox")
                for mc in self.manager.mcp_configs:
                    session.active_exts.discard(str(mc["name"]))
        self.save_index()
        self.manager.hub.publish_snapshot(session)
        return session

    def set_session_profile(self, session_id: str, profile_name: str) -> dict[str, Any]:
        session = self.get_session(session_id)
        prof = get_profile(profile_name)
        known_exts = {m["id"] for m in self.manager._ext_catalog_meta}
        next_exts = {"fs_core"}
        for ename in prof.default_extensions:
            if ename in known_exts:
                next_exts.add(ename)
        with session.lock:
            session.profile = prof.name
            session.active_exts = next_exts
        session.add_note(f"Yetenek profili değiştirildi: {prof.name}")
        self.save_index()
        self.manager.hub.publish_snapshot(session)
        return self.build_snapshot(session)

    def set_session_subagents(self, session_id: str, enabled: bool) -> dict[str, Any]:
        session = self.get_session(session_id)
        with session.lock:
            session.use_subagents = bool(enabled)
        session.add_note(
            f"HTN İzole Alt-Ajan Orkestratörü: {'AÇIK' if enabled else 'KAPALI'}"
        )
        self.save_index()
        self.manager.hub.publish_snapshot(session)
        return self.build_snapshot(session)

    def query_memory(
        self,
        tier: str,
        q: str = "",
        session_id: str | None = None,
        limit: int = 20,
    ) -> list[Any]:
        query = (q or "").strip()
        if tier == "working":
            if session_id:
                sess = self.get_session(session_id)
                lines = WorkingMemory(sess.state).render().splitlines()
            else:
                sessions = self.list_sessions()
                if not sessions:
                    return []
                sess = self.get_session(sessions[0]["id"])
                lines = WorkingMemory(sess.state).render().splitlines()
            if query:
                ql = query.lower()
                lines = [ln for ln in lines if ql in ln.lower()]
            return lines
        if tier == "fts":
            if not query:
                return self._read_fts_memories(limit)
            pm = PersistentMemory(self.manager.db_path)
            try:
                hits = pm.search(query, k=limit)
            finally:
                pm.close()
            return [{"kind": "fact", "text": h} for h in hits]
        if tier == "episodic":
            if not query:
                return self._read_episodic_memories(limit)
            ep_mem = EpisodicMemory(self.manager.db_path)
            try:
                hits = ep_mem.recall_similar(query, k=limit)
            finally:
                ep_mem.close()
            return [
                {
                    "outcome": ep.outcome,
                    "steps": ep.steps,
                    "goal": ep.goal,
                    "lesson": ep.lesson,
                }
                for ep in hits
            ]
        raise ValueError(f"Geçersiz bellek katmanı: {tier}")

    def list_user_rules(self, limit: int = 50) -> list[dict[str, Any]]:
        pm = PersistentMemory(self.manager.db_path)
        try:
            return pm.list_rules(limit=limit)
        finally:
            pm.close()

    def add_user_rule(self, text: str) -> dict[str, Any]:
        pm = PersistentMemory(self.manager.db_path)
        try:
            return pm.add_rule(text)
        finally:
            pm.close()

    def update_user_rule(self, rule_id: int, text: str) -> dict[str, Any] | None:
        pm = PersistentMemory(self.manager.db_path)
        try:
            return pm.update_rule(rule_id, text)
        finally:
            pm.close()

    def delete_user_rule(self, rule_id: int) -> bool:
        pm = PersistentMemory(self.manager.db_path)
        try:
            return pm.delete_rule(rule_id)
        finally:
            pm.close()

    def _read_fts_memories(self, limit: int = 20) -> list[dict[str, str]]:
        try:
            with contextlib.closing(sqlite3.connect(str(self.manager.db_path))) as conn:
                rows = conn.execute(
                    "SELECT kind, text FROM memories ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [{"kind": str(r[0]), "text": str(r[1])} for r in rows]
        except sqlite3.OperationalError:
            return []

    def _read_episodic_memories(self, limit: int = 10) -> list[dict[str, Any]]:
        try:
            with contextlib.closing(sqlite3.connect(str(self.manager.db_path))) as conn:
                rows = conn.execute(
                    "SELECT outcome, steps, goal, lesson FROM episodes ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [
                {
                    "outcome": str(r[0]),
                    "steps": int(r[1]),
                    "goal": str(r[2]),
                    "lesson": str(r[3]),
                }
                for r in rows
            ]
        except sqlite3.OperationalError:
            return []

    def _build_feed(
        self,
        nodes: list[SessionNode],
        hook_events: list[dict[str, Any]],
        notes: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []

        for n in nodes:
            if n.kind == "user":
                text = str(n.meta.get("display") or n.payload.get("content") or "")
                items.append({"type": "user", "text": text, "ts": n.ts})
            elif n.kind == "assistant":
                text = str(n.payload.get("content") or "").strip()
                if text:
                    items.append({"type": "assistant", "text": text, "ts": n.ts})
            elif n.kind == "tool":
                ok = bool(n.meta.get("ok", True))
                err_type = str(n.meta.get("error_type") or "")
                err_msg = str(n.meta.get("error") or "")
                out_text = str(n.meta.get("output") or n.payload.get("content") or "")
                if ok:
                    status = "ok"
                    raw_summary = out_text
                elif err_type in ("permission_denied", "silent_wrong", "escalated"):
                    status = "warn"
                    raw_summary = f"{err_type}: {err_msg}" if err_msg else err_type
                else:
                    status = "error"
                    raw_summary = f"{err_type}: {err_msg}" if err_msg else err_type

                summary = " ".join(raw_summary.splitlines()).strip()[:90] or "(çıktı yok)"
                latency_s = float(n.meta.get("latency_s", 0.0))
                args_str = json.dumps(n.meta.get("arguments", {}), ensure_ascii=False)
                full_out = (out_text if ok else f"{err_type}: {err_msg}".strip(": "))[:2000]
                items.append(
                    {
                        "type": "tool",
                        "id": n.node_id,
                        "name": str(n.meta.get("tool_name", "tool")),
                        "status": status,
                        "duration": f"{latency_s:.1f}s",
                        "summary": summary,
                        "args": args_str,
                        "output": full_out,
                        "ts": n.ts,
                    }
                )
            elif n.kind == "branch_summary":
                content = str(n.payload.get("content") or "")
                items.append(
                    {
                        "type": "tool",
                        "id": n.node_id,
                        "name": "branch_summary (checkout)",
                        "status": "warn",
                        "duration": "0.0s",
                        "summary": " ".join(content.splitlines()).strip()[:90],
                        "args": "{}",
                        "output": content[:2000],
                        "ts": n.ts,
                    }
                )

        for ev in hook_events:
            ename = ev["event"]
            data = ev["data"]
            ts = float(ev["ts"])
            if ename == "recovery":
                err_t = str(data.get("error_type", ""))
                act = str(data.get("action", "")).upper()
                items.append(
                    {
                        "type": "tool",
                        "id": ev["id"],
                        "name": "RecoveryHook",
                        "status": "warn",
                        "duration": "0.0s",
                        "summary": f"{err_t} -> {act}",
                        "args": json.dumps(
                            {"tool": data.get("tool"), "attempt": data.get("attempt")},
                            ensure_ascii=False,
                        ),
                        "output": f"Aksiyon: {act} (replans={data.get('replans', 0)})",
                        "ts": ts,
                    }
                )
            elif ename == "audit":
                passed = bool(data.get("passed", True))
                reason = str(data.get("reason", ""))
                items.append(
                    {
                        "type": "tool",
                        "id": ev["id"],
                        "name": "AuditorHook",
                        "status": "ok" if passed else "error",
                        "duration": "0.0s",
                        "summary": f"pass={str(passed).lower()} · {reason}"[:90],
                        "args": json.dumps(
                            {"subtask_id": data.get("subtask_id")}, ensure_ascii=False
                        ),
                        "output": reason or f"pass={passed}",
                        "ts": ts,
                    }
                )
            elif ename == "code_audit":
                passed = bool(data.get("passed", True))
                reason = str(data.get("reason", ""))
                items.append(
                    {
                        "type": "tool",
                        "id": ev["id"],
                        "name": "CodeVerifierHook",
                        "status": "ok" if passed else "error",
                        "duration": "0.0s",
                        "summary": f"{data.get('path', '')} · {reason}"[:90],
                        "args": json.dumps({"path": data.get("path")}, ensure_ascii=False),
                        "output": reason,
                        "ts": ts,
                    }
                )
            elif ename == "branch_recovery":
                items.append(
                    {
                        "type": "tool",
                        "id": ev["id"],
                        "name": "SessionTree.checkout",
                        "status": "warn",
                        "duration": "0.0s",
                        "summary": f"-> {data.get('checkout_node_id', '')} ({data.get('reason', '')})"[:90],
                        "args": json.dumps(
                            {"checkout_node_id": data.get("checkout_node_id")},
                            ensure_ascii=False,
                        ),
                        "output": f"Temiz kontrol noktasına dallanıldı ({data.get('reason', '')}).",
                        "ts": ts,
                    }
                )
            elif ename == "escalation":
                items.append(
                    {
                        "type": "tool",
                        "id": ev["id"],
                        "name": "Eskalasyon",
                        "status": "warn",
                        "duration": "0.0s",
                        "summary": str(data.get("decision", "escalated"))[:90],
                        "args": json.dumps(data, ensure_ascii=False),
                        "output": str(data.get("summary") or data.get("guidance") or ""),
                        "ts": ts,
                    }
                )

        for note in notes:
            items.append({"type": "assistant", "text": note["text"], "ts": note["ts"]})

        items.sort(key=lambda x: x["ts"])
        return items

    def _build_htn(self, state: TaskState) -> list[dict[str, Any]]:
        if not state.plan:
            return []
        all_root = all(t.parent_id is None for t in state.plan)
        out: list[dict[str, Any]] = []
        if all_root:
            root_status = "done" if all(t.status == "done" for t in state.plan) else "open"
            out.append(
                {
                    "id": 0,
                    "parent": None,
                    "title": (state.goal or "Görev planı")[:80],
                    "status": root_status,
                    "deps": [],
                }
            )
            for t in state.plan:
                out.append(
                    {
                        "id": t.id,
                        "parent": 0,
                        "title": t.description,
                        "status": t.status,
                        "deps": list(t.depends_on),
                    }
                )
        else:
            for t in state.plan:
                out.append(
                    {
                        "id": t.id,
                        "parent": t.parent_id,
                        "title": t.description,
                        "status": t.status,
                        "deps": list(t.depends_on),
                    }
                )
        return out

    def _build_tui(
        self,
        session: WebSession,
        nodes: list[SessionNode],
    ) -> list[dict[str, Any]]:
        active_list = ", ".join(sorted(session.active_exts)) or "(yok)"
        passive_list = (
            ", ".join(
                m["name"]
                for m in self.manager._ext_catalog_meta
                if m["id"] not in session.active_exts
            )
            or "(yok)"
        )
        header = {
            "title": f"RumiAxis TUI · {session.model} (num_ctx={self.manager.num_ctx})",
            "color": "cyan",
            "body": f"Oturum: {session.id} | Aktif: {active_list} | Pasif: {passive_list}",
        }

        timed: list[tuple[float, dict[str, Any]]] = []
        for n in nodes:
            if n.kind == "user":
                text = str(n.meta.get("display") or n.payload.get("content") or "")
                timed.append((n.ts, {"title": "Kullanıcı", "color": "blue", "body": text}))
            elif n.kind == "assistant":
                calls = n.payload.get("tool_calls") or []
                content = str(n.payload.get("content") or "").strip()
                if calls:
                    names = ", ".join(c["function"]["name"] for c in calls if "function" in c)
                    body = f"{content}\nAraç çağrıları: {names}".strip()
                    timed.append((n.ts, {"title": "Ajan", "color": "violet", "body": body}))
                elif content:
                    timed.append(
                        (n.ts, {"title": "Nihai Yanıt", "color": "emerald", "body": content})
                    )
            elif n.kind == "tool":
                ok = bool(n.meta.get("ok", True))
                name = str(n.meta.get("tool_name", "tool"))
                body = str(n.payload.get("content") or "")[:500]
                timed.append(
                    (
                        n.ts,
                        {
                            "title": f"Araç: {name}",
                            "color": "emerald" if ok else "rose",
                            "body": body,
                        },
                    )
                )
            elif n.kind == "branch_summary":
                timed.append(
                    (
                        n.ts,
                        {
                            "title": "Dal Özeti",
                            "color": "amber",
                            "body": str(n.payload.get("content") or ""),
                        },
                    )
                )

        for extra in session.tui_extra:
            timed.append(
                (
                    float(extra["ts"]),
                    {
                        "title": extra["title"],
                        "color": extra["color"],
                        "body": extra["body"],
                    },
                )
            )

        timed.sort(key=lambda pair: pair[0])
        return [header, *[entry for _, entry in timed]]

    def build_snapshot(self, session: WebSession) -> dict[str, Any]:
        m = self.manager
        workdir = m.get_workspace_dir(session.id)
        ws_label = workspace_display_label(m.root, workdir)
        with session.lock:
            tree = SessionTree(path=session.session_path)
            all_nodes = sorted(tree.nodes.values(), key=lambda x: x.ts)
            active_ids = {n.node_id for n in tree.active_path()}
            head_id = tree.head_id

            feed = self._build_feed(all_nodes, list(session.hook_events), list(session.notes))
            htn = self._build_htn(session.state)

            nodes_out: list[dict[str, Any]] = []
            for n in all_nodes:
                branch = "main" if n.node_id in active_ids else "failed"
                label = f"{n.node_id} · {n.kind}"
                if n.kind == "tool":
                    label += f" · {n.meta.get('tool_name', 'tool')}"
                tok = int(n.meta.get("prompt_tokens", 0)) + int(
                    n.meta.get("completion_tokens", 0)
                )
                content_str = str(n.payload.get("content") or "")
                if tok == 0:
                    tok = max(1, len(content_str) // 4) if content_str else 0
                lat = float(n.meta.get("latency_s", 0.0))
                detail = content_str[:300]
                if not detail and n.payload.get("tool_calls"):
                    detail = json.dumps(n.payload["tool_calls"], ensure_ascii=False)[:300]
                nodes_out.append(
                    {
                        "id": n.node_id,
                        "parent": n.parent_id,
                        "branch": branch,
                        "label": label,
                        "tokens": tok,
                        "latency": f"{lat:.1f}s",
                        "detail": detail,
                        "kind": n.kind,
                    }
                )

            working_lines = WorkingMemory(session.state).render().splitlines()
            exts_out = [
                {
                    "id": meta["id"],
                    "name": meta["name"],
                    "desc": meta["desc"],
                    "tokens": meta["tokens"],
                    "active": meta["id"] in session.active_exts,
                    "locked": meta["locked"],
                }
                for meta in m._ext_catalog_meta
            ]
            ext_tokens = sum(e["tokens"] for e in exts_out if e["active"])
            base_tokens = max(1, len(DEFAULT_SYSTEM) // 4)
            used_tokens = max(session.last_prompt_tokens, base_tokens + ext_tokens)

            tui = self._build_tui(session, all_nodes)

            sess_info = {
                "id": session.id,
                "title": session.title,
                "status": session.status,
                "model": session.model,
                "perm": session.perm,
                "condition": session.condition,
                "profile": session.profile,
                "use_subagents": session.use_subagents,
                "workspace_dir": str(workdir.resolve()),
                "workspace_label": ws_label,
                "active_recipe_id": session.active_recipe_id,
                "max_steps": session.max_steps_override
                or int(m.cfg.get("loop", {}).get("max_steps", 25)),
                "steps": session.state.step,
                "running": session.running,
            }
            flags = ABLATION_FLAGS.get(session.condition, ABLATION_FLAGS["full"])
            aud_cfg = m.cfg.get("auditor", {}) or {}
            det_only = bool(aud_cfg.get("deterministic_only", True))
            fs_cfg = m.cfg.get("filesystem") or {}
            docker_live = bool(m.shell_docker_image)
            subagent_live = bool(session.use_subagents and flags["use_memory"])
            mcp_or_trig_live = bool(m.mcp_configs) or bool(m.trigger_scheduler_running)

            runtime_components = [
                {
                    "name": "AgentLoop + fs_core",
                    "desc": f"Aktif profil: {session.profile} (read_lines, list_dir, search_files, apply_patch)",
                    "active": session.perm != "chat",
                },
                {
                    "name": "FilesystemPolicy + İzin Duvarı",
                    "desc": (
                        "Hassas yol engeli AÇIK"
                        if fs_cfg.get("block_sensitive", True)
                        else "Hassas yol engeli KAPALI"
                    ),
                    "active": bool(fs_cfg.get("block_sensitive", True)),
                },
                {
                    "name": "WorkingMemory + ArtifactStore",
                    "desc": "Kesilmeden disk artifact deposu + otomatik bağlam sıkıştırma",
                    "active": bool(flags["use_memory"]),
                },
                {
                    "name": "Checkpoint + Resume + Replay",
                    "desc": "SQLite WAL kontrol noktası, duraklat/devam ve deterministik replay",
                    "active": bool(flags["use_memory"]),
                },
                {
                    "name": "BudgetGuard + LoopGuard",
                    "desc": "Adım/token/süre bütçesi + imza tabanlı döngü devre kesicisi",
                    "active": bool(flags["use_recovery"]) or session.perm != "chat",
                },
                {
                    "name": "RecoveryHook + SessionTree",
                    "desc": "RETRY_SAME, politika reddi ayrımı ve dallanmış geri sarma",
                    "active": bool(flags["use_recovery"]),
                },
                {
                    "name": "Approval Gate + .agent_trash",
                    "desc": f"İzin modu: {session.perm} · soft-delete ve tek tık geri alma",
                    "active": session.perm == "smart",
                },
                {
                    "name": "Docker Ephemeral Sandbox",
                    "desc": (
                        f"Canlı konteyner: {m.shell_docker_image} (--network=none, --read-only)"
                        if docker_live
                        else "Docker kapalı — konteyner sandbox şu an devre dışı"
                    ),
                    "active": docker_live,
                },
                {
                    "name": "AuditorHook + Recipe Verify",
                    "desc": (
                        "Deterministik JSON/verify modu aktif (0-token)"
                        if det_only
                        else "LLM + deterministik doğrulama aktif"
                    ),
                    "active": bool(flags["use_auditor"]),
                },
                {
                    "name": "HTN + İzole Alt-Ajanlar",
                    "desc": (
                        "ManagerExecutorOrchestrator bu oturumda etkin"
                        if subagent_live
                        else "Kapalı — HTN panelinden 'Alt-Ajan' açıldığında devreye girer"
                    ),
                    "active": subagent_live,
                },
                {
                    "name": "Episodic + Kullanıcı Kuralları",
                    "desc": "FTS5 episodik geri çağırma ve düzenlenebilir kalıcı kurallar",
                    "active": bool(flags["use_memory"] and session.condition == "full"),
                },
                {
                    "name": "MCP Köprüsü + Arka Plan Tetikleyici",
                    "desc": (
                        f"Zamanlayıcı: {'çalışıyor' if m.trigger_scheduler_running else 'kapalı'} · "
                        f"MCP: {len(m.mcp_configs)}"
                    ),
                    "active": mcp_or_trig_live,
                },
            ]
            ablation_out = {
                "condition": session.condition,
                "components": runtime_components,
            }
            pending_approval = (
                dict(session.pending_approval) if session.pending_approval else None
            )
            pending_escalation = (
                dict(session.pending_escalation) if session.pending_escalation else None
            )
            notes_copy = list(session.notes)
            telemetry_copy = list(session.telemetry_events)

        fts_rows = self._read_fts_memories(20)
        episodic_rows = self._read_episodic_memories(10)
        user_rules = self.list_user_rules(50)
        undoable_runs = TrashManager(workdir).pending_undo_runs()

        return {
            "session": sess_info,
            "feed": feed,
            "htn": htn,
            "nodes": nodes_out,
            "head_id": head_id,
            "memory": {
                "working": working_lines,
                "fts": fts_rows,
                "rules": user_rules,
                "episodic": episodic_rows,
            },
            "extensions": exts_out,
            "budget": {"used": used_tokens, "limit": m.num_ctx},
            "pending_approval": pending_approval,
            "pending_escalation": pending_escalation,
            "trash": {"undoable_runs": undoable_runs, "count": len(undoable_runs)},
            "tui": tui,
            "notes": notes_copy,
            "ablation": ablation_out,
            "telemetry": telemetry_copy,
        }
