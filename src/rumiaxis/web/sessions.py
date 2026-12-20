from __future__ import annotations

import contextlib
import json
import shutil
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from rumiaxis.core.profiles import get_profile
from rumiaxis.core.session import SessionTree
from rumiaxis.memory.episodic import EpisodicMemory
from rumiaxis.memory.htn import HTNPlanner
from rumiaxis.memory.persistent import PersistentMemory
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.checkpoint import CheckpointStore
from rumiaxis.state.schema import TaskState
from rumiaxis.web.hooks_web import (
    TRACKED_HOOK_EVENTS,
    ArmableFaultHook,
    ExtensionSyncHook,
    Hub,
    WebEventsHook,
    WebTracerHook,
)
from rumiaxis.web.snapshot_builder import build_session_snapshot
from rumiaxis.web.workspace_security import workspace_display_label

if TYPE_CHECKING:
    from rumiaxis.web.runtime import SessionManager

__all__ = [
    "ABLATION_FLAGS",
    "ArmableFaultHook",
    "BusyError",
    "DEFAULT_SESSION_TITLE",
    "ExtensionSyncHook",
    "Hub",
    "SessionStoreService",
    "TRACKED_HOOK_EVENTS",
    "WebEventsHook",
    "WebSession",
    "WebTracerHook",
]

DEFAULT_SESSION_TITLE = "Yeni yerel görev"

ABLATION_FLAGS: dict[str, dict[str, bool]] = {
    "baseline": {"use_memory": False, "use_recovery": False, "use_auditor": False},
    "stateful": {"use_memory": True, "use_recovery": False, "use_auditor": False},
    "no_audit": {"use_memory": True, "use_recovery": True, "use_auditor": False},
    "full": {"use_memory": True, "use_recovery": True, "use_auditor": True},
}


class BusyError(RuntimeError):
    """Aynı oturumda başka bir ajan görevi çalışırken yeni görev istendiğinde fırlatılır."""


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
    """Oturum yaşam döngüsü, kalıcılık ve bellek sorgu servisi."""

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
                raw_exts = set(item.get("active_exts") or ["fs_core", "memory_fts"])
                if "mcp_web_search" in raw_exts:
                    raw_exts.discard("mcp_web_search")
                    raw_exts.add("web_search")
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
                    active_exts=raw_exts,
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
        initial_exts = set(cap_profile.default_extensions)
        if cap_profile.name == "full":
            initial_exts.add("web_search")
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
            active_exts=initial_exts,
        )
        with self._lock:
            self._sessions[sid] = sess
        self.save_index()
        return sess

    def delete_session(self, session_id: str, *, archive: bool = False) -> bool:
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

    def build_snapshot(self, session: WebSession) -> dict[str, Any]:
        return build_session_snapshot(
            self.manager,
            session,
            ablation_flags=ABLATION_FLAGS,
            fts_rows=self._read_fts_memories(20),
            episodic_rows=self._read_episodic_memories(10),
            user_rules=self.list_user_rules(50),
        )
