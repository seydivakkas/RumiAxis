from __future__ import annotations

import asyncio
import contextlib
import csv
import json
import shutil
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

import yaml

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.fs_policy import FilesystemPolicy
from rumiaxis.core.profiles import get_profile, list_profiles
from rumiaxis.core.recipes import (
    delete_recipe,
    find_recipe,
    load_recipes,
    render_recipe,
    run_recipe_preflight,
    run_recipe_verifications,
    save_recipe,
)
from rumiaxis.core.replay import replay_run
from rumiaxis.core.trash import TrashManager
from rumiaxis.core.triggers import QueuedTriggerRun, TriggerManager
from rumiaxis.core.interfaces import (
    BaseHook,
    LLMClient,
    LLMResponse,
    RunContext,
    SessionNode,
    ToolCall,
    ToolResult,
)
from rumiaxis.core.loop import DEFAULT_SYSTEM, AgentLoop
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.session import SessionTree
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.mcp_bridge import McpBridgeExtension
from rumiaxis.extensions.memory_fts import MemoryExtension
from rumiaxis.extensions.shell_sandbox import (
    DEFAULT_DOCKER_IMAGE,
    ShellSandboxExtension,
    resolve_docker_image,
)
from rumiaxis.hooks.auditor import Auditor, AuditorHook
from rumiaxis.hooks.budget_guard import BudgetGuardHook
from rumiaxis.hooks.checkpoint import CheckpointHook
from rumiaxis.hooks.code_auditor import CodeVerifierHook
from rumiaxis.hooks.fault_injector import PROFILES, FaultInjectorHook
from rumiaxis.hooks.loop_guard import LoopGuardHook
from rumiaxis.hooks.recovery import RecoveryHook
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.hooks.working_memory import WorkingMemoryHook
from rumiaxis.llm.ollama_client import OllamaClient
from rumiaxis.memory.artifacts import ArtifactStore
from rumiaxis.memory.episodic import EpisodicMemory
from rumiaxis.memory.htn import HTNPlanner
from rumiaxis.memory.persistent import PersistentMemory
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.recovery.strategies import Policy
from rumiaxis.frontends.web_bridge import WebSocketBridge
from rumiaxis.state.checkpoint import CheckpointStore
from rumiaxis.state.schema import TaskState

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
    """Başka bir ajan görevi çalışırken yeni görev istendiğinde fırlatılır."""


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


class SessionManager:
    """RumiAxis web oturumlarını, ajan çalıştırmalarını ve snapshot üretimini yönetir."""

    def __init__(
        self,
        config_path: str | Path = "configs/full.yaml",
        llm_factory: Callable[[str], LLMClient] | None = None,
    ) -> None:
        self.config_path = Path(config_path).resolve()
        self.root = self.config_path.parent.parent
        self.cfg: dict[str, Any] = yaml.safe_load(
            self.config_path.read_text(encoding="utf-8")
        )
        self._llm_factory = llm_factory

        web_cfg = self.cfg.get("web", {})
        storage_cfg = self.cfg.get("storage", {})

        self.workspace_dir = (self.root / web_cfg.get("workspace_dir", "workspace")).resolve()
        self.state_dir = (self.root / web_cfg.get("state_dir", "experiments/results/web")).resolve()
        self.sessions_dir = self.state_dir / "sessions"
        self.index_path = self.state_dir / "sessions.json"
        self.workspace_state_path = self.state_dir / "workspace.json"
        self.db_path = (
            self.root / storage_cfg.get("db_path", "experiments/results/rumiaxis.db")
        ).resolve()
        self.traces_dir = (
            self.root / storage_cfg.get("traces_dir", "experiments/results/traces")
        ).resolve()
        self.approval_timeout_s = float(web_cfg.get("approval_timeout_s", 600))
        self.vram_label = str(web_cfg.get("vram_label", "8 GB VRAM"))
        self.run_pytest_on_write = bool(web_cfg.get("run_pytest_on_write", False))
        self.allow_host_shell = bool(web_cfg.get("allow_host_shell", False))
        raw_docker = web_cfg.get("shell_docker_image")
        self._raw_docker_cfg = str(raw_docker) if raw_docker is not None else None
        self._default_docker_image = str(
            (self.cfg.get("sandbox") or {}).get("default_docker_image") or DEFAULT_DOCKER_IMAGE
        )
        self._docker_probe_ts = 0.0
        self._cached_docker_image: str | None = resolve_docker_image(
            self._raw_docker_cfg,
            default_image=self._default_docker_image,
        )
        self._docker_probe_ts = time.time()
        self.mcp_configs: list[dict[str, Any]] = list(self.cfg.get("mcp_servers") or [])

        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.traces_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._load_saved_workspace()

        # SQLite tablolarını başlangıçta garanti et ve bağlantıları hemen kapat.
        CheckpointStore(self.db_path).close()
        PersistentMemory(self.db_path).close()
        EpisodicMemory(self.db_path).close()

        self.hub = Hub(self.build_snapshot)
        self._lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._sessions: dict[str, WebSession] = {}
        self._ext_catalog_meta = self._compute_ext_catalog_meta()
        self.triggers = TriggerManager(
            root=self.root,
            state_dir=self.state_dir,
            workspace_dir=self.workspace_dir,
            policy=FilesystemPolicy.from_config(
                self.workspace_dir, self.cfg.get("filesystem")
            ),
        )
        self._load_sessions()

    @property
    def shell_docker_image(self) -> str | None:
        if (
            self._raw_docker_cfg
            and self._raw_docker_cfg.strip().lower() == "auto"
            and (time.time() - self._docker_probe_ts) > 5.0
        ):
            prev = self._cached_docker_image
            self._cached_docker_image = resolve_docker_image(
                self._raw_docker_cfg,
                default_image=self._default_docker_image,
            )
            self._docker_probe_ts = time.time()
            if self._cached_docker_image != prev and hasattr(self, "_ext_catalog_meta"):
                self._ext_catalog_meta = self._compute_ext_catalog_meta()
        return self._cached_docker_image

    @shell_docker_image.setter
    def shell_docker_image(self, value: str | None) -> None:
        self._raw_docker_cfg = value
        self._cached_docker_image = resolve_docker_image(
            value,
            default_image=getattr(self, "_default_docker_image", DEFAULT_DOCKER_IMAGE),
        )
        self._docker_probe_ts = time.time()

    def _compute_ext_catalog_meta(self) -> list[dict[str, Any]]:
        dummy_ctx = RunContext(run_id="_meta", goal="", workdir=self.workspace_dir)
        dummy_state = TaskState(task_id="_meta", goal="")
        dummy_wm = WorkingMemory(dummy_state)
        dummy_pm = PersistentMemory(":memory:")
        try:
            fs_policy = FilesystemPolicy.from_config(
                self.workspace_dir, self.cfg.get("filesystem")
            )
            sbx_cfg = self.cfg.get("sandbox", {}) or {}
            builtins = [
                FsCoreExtension(policy=fs_policy),
                MemoryExtension(dummy_wm, dummy_pm),
                ShellSandboxExtension(
                    timeout_s=int(sbx_cfg.get("timeout_s", 20)),
                    docker_image=self.shell_docker_image,
                    allow_host_exec=self.allow_host_shell,
                    cpus=str(sbx_cfg.get("cpus", "1.0")),
                    memory=str(sbx_cfg.get("memory", "256m")),
                    pids_limit=int(sbx_cfg.get("pids_limit", 64)),
                    tmpfs_size=str(sbx_cfg.get("tmpfs_size", "64m")),
                ),
            ]
            items: list[dict[str, Any]] = []
            for ext in builtins:
                reg = ToolRegistry()
                for spec in ext.tools(dummy_ctx):
                    reg.add(spec)
                frag = ext.prompt_fragment()
                schemas_json = json.dumps(reg.schemas(), ensure_ascii=False)
                tokens = max(1, (len(frag) + len(schemas_json)) // 4)
                items.append(
                    {
                        "id": ext.name,
                        "name": ext.name,
                        "desc": ext.summary,
                        "tokens": tokens,
                        "locked": ext.name == "fs_core",
                    }
                )
        finally:
            dummy_pm.close()

        for mc in self.mcp_configs:
            name = str(mc["name"])
            items.append(
                {
                    "id": name,
                    "name": name,
                    "desc": str(mc.get("summary", "Harici stdio MCP sunucusu")),
                    "tokens": int(mc.get("tokens_estimate", 890)),
                    "locked": False,
                }
            )
        return items

    def _load_sessions(self) -> None:
        if not self.index_path.exists():
            return
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except Exception:
            return
        store = CheckpointStore(self.db_path)
        try:
            for item in raw:
                sid = str(item["id"])
                loaded_state = store.load_latest(sid)
                if loaded_state is None:
                    loaded_state = TaskState(task_id=sid, goal=str(item.get("title", "")))
                status = str(item.get("status", "hazır"))
                if status in ("çalışıyor", "onay bekliyor"):
                    status = "hazır"
                sess = WebSession(
                    id=sid,
                    title=str(item.get("title", DEFAULT_SESSION_TITLE)),
                    model=str(item.get("model", self.default_model)),
                    perm=str(item.get("perm", "smart")),
                    status=status,
                    created=float(item.get("created", time.time())),
                    session_path=self.sessions_dir / f"session_{sid}.jsonl",
                    state=loaded_state,
                    condition=str(item.get("condition", "full"))
                    if item.get("condition") in ABLATION_FLAGS
                    else "full",
                    active_exts=set(item.get("active_exts") or ["fs_core", "memory_fts"]),
                )
                sess.hook_events = self._load_trace_hook_events(sid)
                sess.telemetry_events = self._load_trace_telemetry_events(sid)
                self._sessions[sid] = sess
        finally:
            store.close()

    def _load_trace_telemetry_events(self, session_id: str) -> list[dict[str, Any]]:
        trace_path = self.traces_dir / f"trace_{session_id}.jsonl"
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
        trace_path = self.traces_dir / f"trace_{session_id}.jsonl"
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

    def _save_index(self) -> None:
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
                    "active_exts": sorted(s.active_exts),
                }
                for s in ordered
            ]
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        self.index_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    @property
    def default_model(self) -> str:
        return str(self.cfg.get("model", {}).get("name", "qwen3.5:4b"))

    @property
    def ollama_host(self) -> str:
        return str(self.cfg.get("model", {}).get("host", "http://localhost:11434")).rstrip("/")

    @property
    def num_ctx(self) -> int:
        return int(self.cfg.get("model", {}).get("num_ctx", 8192))

    def _make_llm(self, model_name: str) -> LLMClient:
        if self._llm_factory is not None:
            return self._llm_factory(model_name)
        m = self.cfg.get("model", {})
        return OllamaClient(
            model=model_name,
            host=self.ollama_host,
            num_ctx=int(m.get("num_ctx", 8192)),
            temperature=float(m.get("temperature", 0.2)),
            timeout=float(m.get("timeout", 300)),
            think=m.get("think"),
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
                }
                for s in ordered
            ]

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
    ) -> WebSession:
        sid = f"rumi_{uuid.uuid4().hex[:6]}"
        chosen_model = model or self.default_model
        chosen_perm = perm if perm in ("smart", "auto", "chat") else "smart"
        default_prof = str((self.cfg.get("profiles") or {}).get("default", "full"))
        cap_profile = get_profile(profile or default_prof)
        sess = WebSession(
            id=sid,
            title=DEFAULT_SESSION_TITLE,
            model=chosen_model,
            perm=chosen_perm,
            status="hazır",
            created=time.time(),
            session_path=self.sessions_dir / f"session_{sid}.jsonl",
            state=TaskState(task_id=sid, goal=""),
            profile=cap_profile.name,
            active_exts=set(cap_profile.default_extensions),
        )
        with self._lock:
            self._sessions[sid] = sess
        self._save_index()
        return sess

    def delete_session(self, session_id: str, *, archive: bool = False) -> bool:
        """Oturumu bellekten, sessions.json'dan, diskten ve SQLite checkpoint'ten temizler."""
        session = self.get_session(session_id)
        with session.lock:
            if session.running:
                raise BusyError("Çalışan oturum silinemez; önce duraklatın veya tamamlanmasını bekleyin.")

        with self._lock:
            removed = self._sessions.pop(session_id, None)
        if removed is None:
            return False

        self._save_index()

        art_dir = self.state_dir / "artifacts" / session_id
        trace_path = self.traces_dir / f"trace_{session_id}.jsonl"

        if archive:
            arch_dir = self.state_dir / "archived" / session_id
            arch_dir.mkdir(parents=True, exist_ok=True)
            if session.session_path.exists():
                with contextlib.suppress(OSError):
                    shutil.move(str(session.session_path), str(arch_dir / session.session_path.name))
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

        store = CheckpointStore(self.db_path)
        try:
            store.delete(session_id)
        finally:
            store.close()
        return True

    def _safe_workspace_file(self, rel: str) -> Path | None:
        base = self.workspace_dir.resolve()
        try:
            full = (base / rel).resolve()
        except Exception:
            return None
        if base not in full.parents or not full.is_file():
            return None
        return full

    def _load_saved_workspace(self) -> None:
        if not self.workspace_state_path.exists():
            return
        try:
            data = json.loads(self.workspace_state_path.read_text(encoding="utf-8"))
            saved_path = str(data.get("path") or "").strip()
            if saved_path:
                cand = self._validate_workspace_candidate(saved_path, allow_create=False)
                self.workspace_dir = cand
        except Exception:
            pass

    def workspace_display_label(self) -> str:
        cur = self.workspace_dir.resolve()
        root = self.root.resolve()
        try:
            rel = cur.relative_to(root).as_posix()
            return f"./{rel}" if rel and rel != "." else "."
        except ValueError:
            pass
        home = Path.home().resolve()
        try:
            rel_home = cur.relative_to(home).as_posix()
            return f"~/{rel_home}" if rel_home else "~"
        except ValueError:
            return str(cur)

    def _validate_workspace_candidate(
        self, raw_path: str, *, allow_create: bool = True
    ) -> Path:
        cleaned = (raw_path or "").strip()
        if not cleaned:
            raise ValueError("Workspace klasör yolu boş olamaz")

        norm_parts = [p for p in cleaned.replace("\\", "/").split("/") if p]
        if ".." in norm_parts:
            raise PermissionError("Path traversal ('..') içeren workspace yolu reddedildi.")

        p = Path(cleaned).expanduser()
        if not p.is_absolute():
            candidate = (self.root / p).resolve()
            if self.root.resolve() not in candidate.parents and candidate != self.root.resolve():
                raise PermissionError("Göreli workspace yolu proje kökü dışına çıkamaz.")
        else:
            candidate = p.resolve()

        # Kök dizin (C:\, /) veya sistem dizinleri engellenir
        if candidate == candidate.parent:
            raise PermissionError("Sistem kök dizini workspace olarak seçilemez.")
        blocked_sys = {
            "windows",
            "system32",
            "syswow64",
            "program files",
            "program files (x86)",
            "programdata",
            "etc",
            "usr",
            "bin",
            "sbin",
            "proc",
            "sys",
            "dev",
            "boot",
        }
        lower_parts = [part.lower() for part in candidate.parts]
        for seg in lower_parts[1:3]:
            if seg in blocked_sys:
                raise PermissionError(f"Sistem dizini workspace olarak seçilemez: {seg}")

        # Hassas dizin / tarayıcı profili / gizli anahtar koruması
        probe_policy = FilesystemPolicy.from_config(self.root, self.cfg.get("filesystem"))
        sens = probe_policy.is_sensitive_path(cleaned, candidate)
        if sens is not None:
            raise PermissionError(f"Hassas dizin workspace olarak seçilemez ({sens}).")

        if not candidate.exists():
            creatable = {
                (self.root / "workspace").resolve(),
                (self.root / "demo_workspace").resolve(),
            }
            if allow_create and candidate in creatable:
                candidate.mkdir(parents=True, exist_ok=True)
            else:
                raise ValueError(f"Seçilen klasör mevcut değil: {cleaned}")
        if not candidate.is_dir():
            raise ValueError(f"Seçilen yol bir klasör değil: {cleaned}")
        return candidate

    def get_workspace_info(self) -> dict[str, Any]:
        presets: list[dict[str, str]] = []
        seen: set[str] = set()

        def _add_preset(label: str, path: Path, kind: str) -> None:
            key = str(path.resolve()).lower()
            if key in seen:
                return
            seen.add(key)
            presets.append({"label": label, "path": str(path.resolve()), "kind": kind})

        _add_preset("./workspace", self.root / "workspace", "local")
        demo_dir = self.root / "demo_workspace"
        if demo_dir.is_dir():
            _add_preset("./demo_workspace", demo_dir, "demo")

        desktop = Path.home() / "Desktop"
        if desktop.is_dir():
            probe_policy = FilesystemPolicy.from_config(self.root, self.cfg.get("filesystem"))
            added = 0
            try:
                for sub in sorted(desktop.iterdir(), key=lambda x: x.name.lower()):
                    if added >= 8:
                        break
                    if not sub.is_dir() or sub.name.startswith("."):
                        continue
                    if probe_policy.is_sensitive_path(sub.name, sub) is not None:
                        continue
                    _add_preset(f"~/Desktop/{sub.name}", sub, "desktop")
                    added += 1
            except OSError:
                pass

        with self._lock:
            is_busy = any(s.running for s in self._sessions.values())

        fs_cfg = self.cfg.get("filesystem") or {}
        return {
            "path": str(self.workspace_dir.resolve()),
            "label": self.workspace_display_label(),
            "presets": presets,
            "files_count": len(self.list_workspace_files()),
            "is_busy": is_busy,
            "docker_image": self.shell_docker_image,
            "mounts": [
                {"name": m.get("name"), "path": m.get("path"), "mode": m.get("mode", "ro")}
                for m in (fs_cfg.get("mounts") or [])
                if isinstance(m, dict)
            ],
        }

    def select_workspace(self, raw_path: str) -> dict[str, Any]:
        with self._lock:
            if any(s.running for s in self._sessions.values()):
                raise BusyError("Aktif bir görev çalışırken workspace değiştirilemez.")
        target = self._validate_workspace_candidate(raw_path, allow_create=True)
        with self._lock:
            self.workspace_dir = target
            self._ext_catalog_meta = self._compute_ext_catalog_meta()
            self.triggers = TriggerManager(
                root=self.root,
                state_dir=self.state_dir,
                workspace_dir=self.workspace_dir,
                policy=FilesystemPolicy.from_config(
                    self.workspace_dir, self.cfg.get("filesystem")
                ),
            )
        self.workspace_state_path.parent.mkdir(parents=True, exist_ok=True)
        self.workspace_state_path.write_text(
            json.dumps({"path": str(target)}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        info = self.get_workspace_info()
        info["files"] = self.list_workspace_files()
        return info

    def list_workspace_files(self, limit: int = 300) -> list[str]:
        base = self.workspace_dir.resolve()
        base.mkdir(parents=True, exist_ok=True)
        out: list[str] = []
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            rel_parts = p.relative_to(base).parts
            if any(part.startswith(".") or part == "__pycache__" for part in rel_parts):
                continue
            out.append(p.relative_to(base).as_posix())
            if len(out) >= limit:
                break
        return out

    def submit(
        self,
        session_id: str,
        text: str,
        attachments: list[str] | None = None,
        model: str | None = None,
        perm: str | None = None,
    ) -> WebSession:
        session = self.get_session(session_id)
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("Boş görev gönderilemez")

        if cleaned == "/audit" or cleaned.startswith("/audit "):
            focus = cleaned[len("/audit") :].strip()
            return self.start_audit(session_id, model=model, focus=focus)

        if cleaned == "/plan":
            body = HTNPlanner(session.state).render_tree()
            session.add_note(f"HTN Görev Ağacı (/plan):\n{body}")
            session.add_tui_entry("HTN Görev Ağacı (/plan)", "cyan", body)
            self.hub.publish_snapshot(session)
            return session

        if not self._run_lock.acquire(blocking=False):
            raise BusyError("Başka bir görev çalışıyor")

        display_text = cleaned
        goal_body = cleaned
        force_planning = False
        if goal_body.startswith("/plan "):
            force_planning = True
            rest = goal_body[len("/plan ") :].strip()
            goal_body = (
                "Önce set_plan aracıyla görevi kısa alt görevlere ayır, "
                f"her alt görev bitince complete_subtask çağır. Görev: {rest}"
            )

        att_blocks: list[str] = []
        for rel in attachments or []:
            fp = self._safe_workspace_file(rel)
            if fp is None:
                continue
            try:
                snippet = fp.read_text(encoding="utf-8", errors="replace")[:2000]
            except Exception:
                continue
            att_blocks.append(f"--- {rel} ---\n{snippet}")

        full_goal = goal_body
        if att_blocks:
            full_goal = f"{goal_body}\n\nBağlam dosyaları:\n" + "\n\n".join(att_blocks)

        with session.lock:
            if model:
                session.model = model
            if perm in ("smart", "auto", "chat"):
                session.perm = perm
            if session.title == DEFAULT_SESSION_TITLE:
                session.title = display_text[:48]
            session.running = True
            session.status = "çalışıyor"

        self._save_index()
        self.hub.publish_snapshot(session)

        t = threading.Thread(
            target=self._run_worker,
            args=(session, full_goal, display_text),
            kwargs={"force_planning": force_planning},
            daemon=True,
            name=f"rumiaxis-run-{session.id}",
        )
        t.start()
        return session

    def _run_worker(
        self,
        session: WebSession,
        full_goal: str,
        display_text: str,
        *,
        resume: bool = False,
        resume_from_step: int = 0,
        force_planning: bool = False,
    ) -> None:
        store: CheckpointStore | None = None
        pm: PersistentMemory | None = None
        episodic: EpisodicMemory | None = None
        mcp_exts: list[McpBridgeExtension] = []
        try:
            session.pause_event.clear()
            tree = SessionTree(path=session.session_path)
            if resume and session.state.head_node_id:
                with contextlib.suppress(KeyError):
                    tree.head_id = session.state.head_node_id
            ui = WebSocketBridge(
                publish_fn=lambda msg: self.hub.publish_event(session.id, msg),
                approval_timeout_s=self.approval_timeout_s,
                session=session,
                on_state_change=lambda: self.hub.publish_snapshot(session),
                workdir=self.workspace_dir,
            )

            # Yeni görevlerde kullanıcı düğümünü ekle; resume sırasında yönerge varsa ekle
            if not resume or display_text:
                user_node = tree.append(
                    "user",
                    {"role": "user", "content": full_goal},
                    meta={"display": display_text or full_goal, "resumed": resume},
                )
                ui.on_event(user_node)

            ctx = RunContext(
                run_id=session.id,
                goal=full_goal,
                workdir=self.workspace_dir,
                step=resume_from_step if resume else session.state.step,
                prompt_tokens=session.state.prompt_tokens if resume else 0,
                completion_tokens=session.state.completion_tokens if resume else 0,
            )
            with session.lock:
                if not resume or not session.state.goal:
                    session.state.goal = full_goal
                session.state.status = "running"

            art_store = ArtifactStore(persist_dir=self.state_dir / "artifacts" / session.id)
            wm = WorkingMemory(session.state, artifacts=art_store)
            llm = self._make_llm(session.model)
            tracer = WebTracerHook(self.traces_dir, session.id, session, self.hub)
            if resume:
                tracer.log(
                    "run.resumed",
                    step=ctx.step,
                    from_step=ctx.step,
                    head_node_id=tree.head_id or "",
                    artifact_count=len(art_store.list_metadata()),
                )
            session.fault.set_tracer(tracer)
            events_hook = WebEventsHook(session, self.hub)
            default_steps = int(self.cfg.get("loop", {}).get("max_steps", 25))
            max_steps = (
                int(session.max_steps_override)
                if session.max_steps_override
                else default_steps
            )

            if session.perm == "chat":
                loop = AgentLoop(
                    llm=llm,
                    registry=ToolRegistry(),
                    session=tree,
                    ui=ui,
                    hooks=[tracer, events_hook],
                    ext_manager=None,
                )
                res = loop.run(ctx, max_steps=max_steps)
            else:
                flags = ABLATION_FLAGS.get(session.condition, ABLATION_FLAGS["full"])
                store = CheckpointStore(self.db_path) if flags["use_memory"] else None
                pm = PersistentMemory(self.db_path) if flags["use_memory"] else None
                episodic = (
                    EpisodicMemory(self.db_path)
                    if (flags["use_memory"] and session.condition == "full")
                    else None
                )

                fs_policy = FilesystemPolicy.from_config(
                    self.workspace_dir, self.cfg.get("filesystem")
                )
                ui.set_context(workdir=self.workspace_dir, policy=fs_policy, tracer=tracer)
                cap_profile = get_profile(session.profile)
                registry = ToolRegistry()
                ext_mgr = ExtensionManager(ctx, registry, profile=cap_profile)
                ext_mgr.register(FsCoreExtension(policy=fs_policy))
                if flags["use_memory"] and pm is not None:
                    ext_mgr.register(MemoryExtension(wm, pm))
                sbx_cfg = self.cfg.get("sandbox", {}) or {}
                ext_mgr.register(
                    ShellSandboxExtension(
                        timeout_s=int(sbx_cfg.get("timeout_s", 20)),
                        docker_image=self.shell_docker_image,
                        allow_host_exec=self.allow_host_shell,
                        cpus=str(sbx_cfg.get("cpus", "1.0")),
                        memory=str(sbx_cfg.get("memory", "256m")),
                        pids_limit=int(sbx_cfg.get("pids_limit", 64)),
                        tmpfs_size=str(sbx_cfg.get("tmpfs_size", "64m")),
                    )
                )

                for mc in self.mcp_configs:
                    mext = McpBridgeExtension(
                        name=str(mc["name"]),
                        command=[str(x) for x in mc.get("command", [])],
                        summary=str(mc.get("summary", "Harici stdio MCP sunucusu")),
                        always_active=False,
                    )
                    mcp_exts.append(mext)
                    ext_mgr.register(mext)

                desired_exts = set(session.active_exts)
                for ename in sorted(desired_exts):
                    if ename in ext_mgr.catalog() and not ext_mgr.is_active(ename):
                        try:
                            ext_mgr.activate(ename)
                        except Exception as exc:
                            session.add_note(f"Eklenti etkinleştirilemedi ({ename}): {exc}")

                # /plan komutu veya tariften gelen HTN planı varsa set_plan/complete_subtask (read_only) garanti et
                if force_planning or bool(session.state.plan):
                    plan_pm = pm if pm is not None else PersistentMemory(":memory:")
                    for spec in MemoryExtension(wm, plan_pm).tools(ctx):
                        if spec.name in ("set_plan", "complete_subtask") and spec.name not in registry.names():
                            registry.add(spec)

                ro_names = set(
                    self.cfg.get("auditor", {}).get(
                        "readonly_tools",
                        ["read_file", "read_lines", "search_in_file", "list_files", "list_dir", "search_files", "calculator"],
                    )
                )
                ro_reg = registry.subset(ro_names)

                rec_cfg = self.cfg.get("recovery", {})
                policy = Policy(
                    max_transient_retries=int(rec_cfg.get("max_transient_retries", 3)),
                    max_schema_retries=int(rec_cfg.get("max_schema_retries", 2)),
                    max_logic_retries=int(rec_cfg.get("max_logic_retries", 2)),
                    max_replans=int(rec_cfg.get("max_replans", 2)),
                    backoff_base_s=float(rec_cfg.get("backoff_base_s", 1.0)),
                )
                keep_turns = int(self.cfg.get("memory", {}).get("keep_last_turns", 4))
                aud_cfg = self.cfg.get("auditor", {})
                aud_max_steps = int(aud_cfg.get("max_steps", 4))
                aud_fail_closed = bool(aud_cfg.get("fail_closed", True))
                aud_structured = bool(aud_cfg.get("structured_json", True))

                bud_cfg = self.cfg.get("budgets", {}) or {}
                eff_max_tokens = session.max_tokens_override or bud_cfg.get("max_tokens")
                eff_max_wall_s = session.max_wall_s_override or bud_cfg.get("max_wall_s")
                hooks: list[Any] = [
                    session.fault,
                    BudgetGuardHook(
                        max_steps=max_steps,
                        max_tokens=int(eff_max_tokens) if eff_max_tokens else None,
                        max_wall_s=float(eff_max_wall_s) if eff_max_wall_s else None,
                        wm=wm,
                        tracer=tracer,
                    ),
                ]
                if flags["use_recovery"]:
                    hooks.append(
                        LoopGuardHook(
                            max_repeat=int(rec_cfg.get("max_repeat", 3)),
                            max_same_error=int(bud_cfg.get("max_same_error", 3)),
                            max_loop_breaks=int(bud_cfg.get("max_loop_breaks", 2)),
                            wm=wm,
                            tracer=tracer,
                        )
                    )
                if flags["use_auditor"]:
                    hooks.append(
                        CodeVerifierHook(
                            run_pytest=self.run_pytest_on_write,
                            tracer=tracer,
                        )
                    )
                    hooks.append(
                        AuditorHook(
                            Auditor(
                                llm,
                                ro_reg,
                                max_steps=aud_max_steps,
                                fail_closed=aud_fail_closed,
                                structured_json=aud_structured,
                            ),
                            wm,
                            tracer=tracer,
                            recipe_verify=list(session.recipe_verify),
                        )
                    )
                if flags["use_recovery"]:
                    hooks.append(
                        RecoveryHook(
                            registry,
                            wm,
                            ui,
                            policy=policy,
                            tracer=tracer,
                            session=tree,
                        )
                    )
                if flags["use_memory"] and store is not None:
                    compact_thr = int(
                        self.cfg.get("memory", {}).get("compact_threshold_tokens", 5200)
                    )
                    hooks.append(
                        WorkingMemoryHook(
                            wm,
                            keep_last_turns=keep_turns,
                            compact_threshold_tokens=compact_thr,
                            user_rules_provider=lambda: [
                                r["text"] for r in self.list_user_rules()
                            ],
                            tracer=tracer,
                        )
                    )
                    hooks.append(
                        CheckpointHook(
                            store,
                            session.state,
                            tree,
                            pause_event=session.pause_event,
                            tracer=tracer,
                        )
                    )
                hooks.extend(
                    [
                        tracer,
                        ExtensionSyncHook(session, ext_mgr, self.hub),
                        events_hook,
                    ]
                )

                system_prompt = DEFAULT_SYSTEM
                if episodic is not None:
                    similar = episodic.recall_similar(full_goal, k=2)
                    if similar:
                        hint_lines = ["Benzer geçmiş deneyimler:"]
                        for ep in similar:
                            hint_lines.append(
                                f"- [{ep.outcome}] {ep.goal[:80]} -> {ep.lesson[:140]}"
                            )
                        system_prompt = DEFAULT_SYSTEM + "\n\n" + "\n".join(hint_lines)

                loop = AgentLoop(
                    llm=llm,
                    registry=registry,
                    session=tree,
                    ui=ui,
                    hooks=hooks,
                    ext_manager=ext_mgr,
                    system_prompt=system_prompt,
                )
                res = loop.run(ctx, max_steps=max_steps)

                # Ders çıkarımı ve episodik kayıt
                if episodic is not None:
                    lesson = (res.final or "").strip()[:140]
                    for node in reversed(tree.active_path()):
                        if node.kind == "tool" and not node.meta.get("ok", True):
                            err_msg = str(
                                node.meta.get("error") or node.meta.get("error_type") or ""
                            )
                            if err_msg:
                                lesson = err_msg[:140]
                                break
                    if not lesson:
                        lesson = f"Durum: {res.stopped_by}"
                    episodic.record(
                        session.id,
                        display_text[:200],
                        res.stopped_by,
                        res.steps,
                        lesson,
                    )
                with session.lock:
                    session.active_exts = set(ext_mgr.active_names())

            status_map = {
                "done": "tamam",
                "paused": "duraklatıldı",
                "max_steps": "adım sınırı",
                "escalated": "eskalasyon",
                "budget_exhausted": "bütçe doldu",
                "loop_escalated": "döngü kesildi",
            }
            with session.lock:
                session.status = status_map.get(res.stopped_by, res.stopped_by)
                session.state.status = res.stopped_by
                session.state.head_node_id = res.head_node_id
        except Exception as exc:
            with session.lock:
                session.status = "hata"
            session.add_note(f"⚠️ LLM/çalışma hatası: {exc}")
        finally:
            session.fault.set_tracer(None)
            for mext in mcp_exts:
                with contextlib.suppress(Exception):
                    mext.close()
            if store is not None:
                with contextlib.suppress(Exception):
                    store.close()
            if pm is not None:
                with contextlib.suppress(Exception):
                    pm.close()
            if episodic is not None:
                with contextlib.suppress(Exception):
                    episodic.close()
            with session.lock:
                session.running = False
            self._save_index()
            self._run_lock.release()
            self.hub.publish_snapshot(session)

    def start_audit(
        self, session_id: str, model: str | None = None, focus: str = ""
    ) -> WebSession:
        session = self.get_session(session_id)
        if not self._run_lock.acquire(blocking=False):
            raise BusyError("Başka bir görev çalışıyor")

        with session.lock:
            if model:
                session.model = model
            session.running = True
            session.status = "çalışıyor"

        self.hub.publish_snapshot(session)
        t = threading.Thread(
            target=self._audit_worker,
            args=(session, focus),
            daemon=True,
            name=f"rumiaxis-audit-{session.id}",
        )
        t.start()
        return session

    def _audit_worker(self, session: WebSession, focus: str = "") -> None:
        try:
            done_tasks = [t for t in session.state.plan if t.status == "done"]
            recipe_verify = list(session.recipe_verify)

            # Plan yoksa son asistan yanıtını + hedefi denetim adayı olarak çıkar
            fallback_goal = (session.state.goal or "").strip()
            fallback_reply = ""
            if not done_tasks:
                tree = SessionTree(path=session.session_path)
                for node in reversed(tree.active_path()):
                    if node.kind == "assistant" and not fallback_reply:
                        fallback_reply = str(node.payload.get("content") or "").strip()
                    elif node.kind == "user" and not fallback_goal:
                        fallback_goal = str(
                            node.meta.get("display") or node.payload.get("content") or ""
                        ).strip()
                    if fallback_reply and fallback_goal:
                        break

            if not done_tasks and not fallback_reply and not recipe_verify:
                session.add_note("Denetlenecek tamamlanmış görev veya asistan yanıtı bulunamadı.")
                session.add_tui_entry(
                    "AuditorHook (/audit)",
                    "emerald",
                    "Denetlenecek tamamlanmış görev veya yanıt yok.",
                )
                with session.lock:
                    session.status = "tamam"
                return

            lines: list[str] = []

            # 1) Tarif kaynaklı deterministik verify kontrolleri (file_exists, py_compile, pytest)
            if recipe_verify:
                v_ok, v_results = run_recipe_verifications(self.workspace_dir, recipe_verify)
                for item in v_results:
                    passed = bool(item.get("passed", False))
                    label = f"{item.get('kind')}:{item.get('target')}"
                    detail = str(item.get("detail") or "")
                    session.add_hook_event(
                        "audit",
                        {
                            "step": session.state.step,
                            "subtask_id": 0,
                            "passed": passed,
                            "reason": f"[verify {label}] {detail}",
                            "conclusive": True,
                        },
                        time.time(),
                    )
                    lines.append(f"[verify {label}] pass={str(passed).lower()} · {detail}")
                self.hub.publish_snapshot(session)

            # 2) LLM tabanlı salt-okunur Auditor doğrulaması
            if done_tasks or fallback_reply:
                ctx = RunContext(run_id=session.id, goal=fallback_goal, workdir=self.workspace_dir)
                reg = ToolRegistry()
                fs_policy = FilesystemPolicy.from_config(
                    self.workspace_dir, self.cfg.get("filesystem")
                )
                for spec in FsCoreExtension(policy=fs_policy).tools(ctx):
                    reg.add(spec)
                ro_names = set(
                    self.cfg.get("auditor", {}).get(
                        "readonly_tools",
                        ["read_file", "read_lines", "search_in_file", "list_files", "list_dir", "search_files", "calculator"],
                    )
                )
                ro_reg = reg.subset(ro_names)
                aud_cfg = self.cfg.get("auditor", {})
                llm = self._make_llm(session.model)
                auditor = Auditor(
                    llm,
                    ro_reg,
                    max_steps=int(aud_cfg.get("max_steps", 4)),
                    fail_closed=bool(aud_cfg.get("fail_closed", True)),
                    structured_json=bool(aud_cfg.get("structured_json", True)),
                )

                targets: list[tuple[int, str, str]] = []
                if done_tasks:
                    for sub in done_tasks:
                        desc = f"{sub.description} (Odak: {focus})" if focus else sub.description
                        targets.append((sub.id, desc, sub.result))
                elif fallback_reply:
                    desc = fallback_goal or "Son görev yanıtını doğrula"
                    if focus:
                        desc = f"{desc} (Odak: {focus})"
                    targets.append((0, desc, fallback_reply))

                for tid, desc, claim in targets:
                    verdict = auditor.verify(desc, claim, subtask_id=tid)
                    session.add_hook_event(
                        "audit",
                        {
                            "step": session.state.step,
                            "subtask_id": tid,
                            "passed": verdict.passed,
                            "reason": verdict.reason,
                            "conclusive": verdict.conclusive,
                        },
                        time.time(),
                    )
                    prefix = f"#{tid} " if tid else ""
                    lines.append(
                        f"{prefix}{desc[:80]}: pass={str(verdict.passed).lower()} · {verdict.reason}"
                    )
                    self.hub.publish_snapshot(session)

            summary = "\n".join(lines) if lines else "Denetim tamamlandı."
            session.add_note(f"AuditorHook (/audit):\n{summary}")
            session.add_tui_entry("AuditorHook (/audit)", "emerald", summary)
            with session.lock:
                session.status = "tamam"
        except Exception as exc:
            with session.lock:
                session.status = "hata"
            session.add_note(f"⚠️ Denetim hatası: {exc}")
        finally:
            with session.lock:
                session.running = False
            self._save_index()
            self._run_lock.release()
            self.hub.publish_snapshot(session)

    def resolve_approval(self, session_id: str, request_id: str, decision: str) -> bool:
        session = self.get_session(session_id)
        if decision not in ("approve_once", "approve_session", "once", "always", "deny"):
            raise ValueError(f"Geçersiz karar: {decision}")
        with session.lock:
            pending = session.pending_approval
            ev = session.approval_event
            if pending is None or pending.get("request_id") != request_id or ev is None:
                return False
            session.approval_decision = decision
            ev.set()
        return True

    def resolve_escalation(
        self, session_id: str, request_id: str, action: str, guidance: str = ""
    ) -> bool:
        session = self.get_session(session_id)
        if action not in ("continue", "abort"):
            raise ValueError(f"Geçersiz eskalasyon aksiyonu: {action}")
        with session.lock:
            pending = session.pending_escalation
            ev = session.escalation_event
            if pending is None or pending.get("request_id") != request_id or ev is None:
                return False
            act: Literal["continue", "abort"] = "continue" if action == "continue" else "abort"
            session.escalation_result = (act, guidance)
            ev.set()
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
                store = CheckpointStore(self.db_path)
                try:
                    store.save(session.state)
                finally:
                    store.close()
        self.hub.publish_snapshot(session)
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
            for m in self._ext_catalog_meta
        ]

    def toggle_extension(
        self, session_id: str, name: str, active: bool | None = None
    ) -> WebSession:
        session = self.get_session(session_id)
        meta = next((m for m in self._ext_catalog_meta if m["id"] == name), None)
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
        self._save_index()
        self.hub.publish_snapshot(session)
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
        self.hub.publish_snapshot(session)
        return session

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
            pm = PersistentMemory(self.db_path)
            try:
                hits = pm.search(query, k=limit)
            finally:
                pm.close()
            return [{"kind": "fact", "text": h} for h in hits]
        if tier == "episodic":
            if not query:
                return self._read_episodic_memories(limit)
            ep_mem = EpisodicMemory(self.db_path)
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
        self._save_index()
        self.hub.publish_snapshot(session)
        return session

    def arm_fault(self, session_id: str, profile: str = "transient") -> WebSession:
        session = self.get_session(session_id)
        session.fault.arm(profile)
        session.add_tui_entry(
            "FaultInjectorHook",
            "amber",
            f"'{profile}' hata profili silahlandırıldı.",
        )
        self.hub.publish_snapshot(session)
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
                for mc in self.mcp_configs:
                    session.active_exts.discard(str(mc["name"]))
        self._save_index()
        self.hub.publish_snapshot(session)
        return session

    def save_uploaded_file(self, filename: str, content: bytes) -> str:
        raw_name = Path(filename or "upload.txt").name.strip()
        safe_name = "".join(
            ch for ch in raw_name if ch not in '<>:"/\\|?*\x00'
        ).strip(". ")
        if not safe_name:
            safe_name = f"upload_{uuid.uuid4().hex[:6]}.txt"
        base = self.workspace_dir.resolve()
        base.mkdir(parents=True, exist_ok=True)
        dest = (base / safe_name).resolve()
        if base not in dest.parents:
            raise ValueError("Geçersiz dosya adı")
        dest.write_bytes(content)
        return dest.relative_to(base).as_posix()

    def run_tui_command(self, session_id: str, command: str) -> dict[str, Any]:
        session = self.get_session(session_id)
        cmd = command.strip()
        if not cmd:
            return self.build_snapshot(session)

        if cmd == "/plan":
            body = HTNPlanner(session.state).render_tree()
            session.add_tui_entry("HTN Görev Ağacı (/plan)", "cyan", body)
        elif cmd == "/ext":
            lines = [
                f"- {m['name']} [{'AKTİF' if m['id'] in session.active_exts else 'pasif'}] (+{m['tokens']}t)"
                for m in self._ext_catalog_meta
            ]
            session.add_tui_entry("Eklenti Kataloğu (/ext)", "cyan", "\n".join(lines))
        elif cmd == "/tree":
            snap = self.build_snapshot(session)
            if snap["nodes"]:
                lines = [
                    f"{n['parent'] or 'root'} -> {n['id']} ({n['branch']})"
                    for n in snap["nodes"]
                ]
                body = "\n".join(lines)
            else:
                body = "(oturum ağacı boş)"
            session.add_tui_entry("SessionTree (/tree)", "emerald", body)
        elif cmd == "/audit" or cmd.startswith("/audit "):
            focus = cmd[len("/audit") :].strip()
            try:
                self.start_audit(session_id, focus=focus)
                session.add_tui_entry(
                    "AuditorHook (/audit)",
                    "emerald",
                    f"Denetim başlatıldı{f' (odak: {focus})' if focus else ''} — sonuçlar canlı akışa düşecek.",
                )
            except BusyError:
                audits = [e for e in session.hook_events if e["event"] in ("audit", "code_audit")]
                if audits:
                    lines = [
                        f"[{e['event']}] pass={str(e['data'].get('passed', True)).lower()} · {e['data'].get('reason', '')}"
                        for e in audits[-5:]
                    ]
                    body = "\n".join(lines)
                else:
                    body = "Başka bir görev çalışıyor; mevcut denetim kaydı yok."
                session.add_tui_entry("AuditorHook (/audit)", "emerald", body)
        else:
            session.add_tui_entry("Kullanıcı", "blue", cmd)
            self.submit(session_id, cmd)

        self.hub.publish_snapshot(session)
        return self.build_snapshot(session)

    def list_user_rules(self, limit: int = 50) -> list[dict[str, Any]]:
        pm = PersistentMemory(self.db_path)
        try:
            return pm.list_rules(limit=limit)
        finally:
            pm.close()

    def add_user_rule(self, text: str) -> dict[str, Any]:
        pm = PersistentMemory(self.db_path)
        try:
            return pm.add_rule(text)
        finally:
            pm.close()

    def update_user_rule(self, rule_id: int, text: str) -> dict[str, Any] | None:
        pm = PersistentMemory(self.db_path)
        try:
            return pm.update_rule(rule_id, text)
        finally:
            pm.close()

    def delete_user_rule(self, rule_id: int) -> bool:
        pm = PersistentMemory(self.db_path)
        try:
            return pm.delete_rule(rule_id)
        finally:
            pm.close()

    def _read_fts_memories(self, limit: int = 20) -> list[dict[str, str]]:
        try:
            with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
                rows = conn.execute(
                    "SELECT kind, text FROM memories ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [{"kind": str(r[0]), "text": str(r[1])} for r in rows]
        except sqlite3.OperationalError:
            return []

    def _read_episodic_memories(self, limit: int = 10) -> list[dict[str, Any]]:
        try:
            with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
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
                m["name"] for m in self._ext_catalog_meta if m["id"] not in session.active_exts
            )
            or "(yok)"
        )
        header = {
            "title": f"RumiAxis TUI · {session.model} (num_ctx={self.num_ctx})",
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
                    timed.append((n.ts, {"title": "Nihai Yanıt", "color": "emerald", "body": content}))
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

    def preflight_recipe(
        self,
        recipe_id: str,
        params: dict[str, Any] | None = None,
        perm: str | None = None,
    ) -> dict[str, Any]:
        recipe = find_recipe(self.root, recipe_id)
        if recipe is None:
            raise KeyError(f"Bilinmeyen tarif: {recipe_id}")
        return run_recipe_preflight(
            recipe,
            workdir=self.workspace_dir,
            params=params,
            shell_docker_image=self.shell_docker_image,
            allow_host_shell=self.allow_host_shell,
            perm=perm,
        )

    def create_recipe(self, payload: dict[str, Any]) -> dict[str, Any]:
        spec = save_recipe(self.root, payload)
        return spec.to_dict()

    def remove_recipe(self, recipe_id: str) -> bool:
        return delete_recipe(self.root, recipe_id)

    def save_session_as_recipe(
        self,
        session_id: str,
        *,
        name: str,
        description: str = "",
        icon: str = "bookmark",
    ) -> dict[str, Any]:
        session = self.get_session(session_id)
        with session.lock:
            prompt = (session.state.goal or "").strip()
            if not prompt:
                tree = SessionTree(path=session.session_path)
                for node in reversed(tree.active_path()):
                    if node.kind == "user":
                        prompt = str(
                            node.meta.get("display") or node.payload.get("content") or ""
                        ).strip()
                        if prompt:
                            break
            if not prompt:
                raise ValueError("Tarif kaydetmek için oturumda en az bir görev istemi olmalı")
            plan_steps = [t.description for t in session.state.plan if t.description]
            payload: dict[str, Any] = {
                "name": name.strip() or session.title,
                "description": description.strip() or f"'{session.title}' oturumundan kaydedildi.",
                "icon": icon,
                "category": "ozel",
                "profile": session.profile,
                "extensions": sorted(session.active_exts),
                "perm": session.perm,
                "max_steps": session.max_steps_override,
                "plan": plan_steps,
                "verify": list(session.recipe_verify),
                "prompt": prompt,
                "user_created": True,
            }
        spec = save_recipe(self.root, payload)
        session.add_note(f"Oturum tarif olarak kaydedildi: {spec.name} ({spec.id}.yaml)")
        self.hub.publish_snapshot(session)
        return spec.to_dict()

    def apply_recipe(
        self,
        session_id: str,
        recipe_id: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        session = self.get_session(session_id)
        recipe = find_recipe(self.root, recipe_id)
        if recipe is None:
            raise KeyError(f"Bilinmeyen tarif: {recipe_id}")
        rendered = render_recipe(recipe, params)

        known_exts = {m["id"] for m in self._ext_catalog_meta}
        next_exts = {"fs_core"}
        for ename in recipe.extensions:
            if ename in known_exts:
                next_exts.add(ename)

        with session.lock:
            session.profile = recipe.profile
            session.perm = recipe.perm
            session.active_exts = next_exts
            session.max_steps_override = recipe.max_steps
            session.max_tokens_override = recipe.max_tokens
            session.max_wall_s_override = recipe.max_wall_s
            session.active_recipe_id = recipe.id
            session.recipe_verify = list(rendered.verify)
            if rendered.plan:
                WorkingMemory(session.state).set_plan(rendered.plan)

        store = CheckpointStore(self.db_path)
        try:
            store.save(session.state)
        finally:
            store.close()

        session.add_note(
            f"Tarif bağlandı: {recipe.name} (profil: {recipe.profile}, ~{recipe.estimated_tokens}t)"
        )
        self._save_index()
        self.hub.publish_snapshot(session)
        return {
            "ok": True,
            "recipe_id": recipe.id,
            "name": recipe.name,
            "profile": recipe.profile,
            "extensions": sorted(next_exts),
            "perm": recipe.perm,
            "max_steps": recipe.max_steps,
            "risk": recipe.risk,
            "estimated_tokens": recipe.estimated_tokens,
            "prompt": rendered.prompt,
            "plan": rendered.plan,
            "snapshot": self.build_snapshot(session),
        }

    def _summarize_experiment_csv(self, csv_path: Path) -> dict[str, Any] | None:
        if not csv_path.is_file():
            return None
        try:
            with csv_path.open("r", encoding="utf-8", newline="") as f:
                rows = list(csv.DictReader(f))
        except Exception:
            return None
        if not rows:
            return None

        by_cond: dict[str, dict[str, Any]] = {}
        total_ok = 0
        total_fault_exp = 0
        total_fault_ok = 0

        for r in rows:
            cond = str(r.get("condition") or r.get("profile") or "default").strip()
            ok = str(r.get("success") or r.get("task_passed") or "0").strip() in ("1", "true", "True")
            faults = 0
            try:
                faults = int(float(r.get("faults_injected") or 0))
            except ValueError:
                faults = 0
            steps = 0.0
            try:
                steps = float(r.get("steps") or 0)
            except ValueError:
                steps = 0.0
            wall_s = 0.0
            try:
                wall_s = float(r.get("wall_s") or 0)
            except ValueError:
                wall_s = 0.0

            bucket = by_cond.setdefault(
                cond,
                {
                    "condition": cond,
                    "runs": 0,
                    "success": 0,
                    "fault_exposed": 0,
                    "fault_exposed_success": 0,
                    "_steps_sum": 0.0,
                    "_wall_sum": 0.0,
                },
            )
            bucket["runs"] += 1
            if ok:
                bucket["success"] += 1
                total_ok += 1
            if faults > 0:
                bucket["fault_exposed"] += 1
                total_fault_exp += 1
                if ok:
                    bucket["fault_exposed_success"] += 1
                    total_fault_ok += 1
            bucket["_steps_sum"] += steps
            bucket["_wall_sum"] += wall_s

        cond_list: list[dict[str, Any]] = []
        for b in by_cond.values():
            n = max(1, b["runs"])
            fe = b["fault_exposed"]
            cond_list.append(
                {
                    "condition": b["condition"],
                    "runs": b["runs"],
                    "success": b["success"],
                    "success_rate": round(b["success"] / n, 3),
                    "fault_exposed": fe,
                    "fault_exposed_success": b["fault_exposed_success"],
                    "fault_exposed_rate": round(b["fault_exposed_success"] / fe, 3) if fe else None,
                    "avg_steps": round(b["_steps_sum"] / n, 1),
                    "avg_wall_s": round(b["_wall_sum"] / n, 1),
                }
            )

        return {
            "file": csv_path.name,
            "total_runs": len(rows),
            "success": total_ok,
            "success_rate": round(total_ok / len(rows), 3),
            "fault_exposed": total_fault_exp,
            "fault_exposed_success": total_fault_ok,
            "conditions": cond_list,
        }

    def get_experiments_summary(self) -> dict[str, Any]:
        """experiments/results/ altındaki gerçek CSV ve manifest.json çıktıları ile canlı yetenekleri döner."""
        results_dir = (self.root / "experiments" / "results").resolve()
        manifests: list[dict[str, Any]] = []
        csv_reports: list[dict[str, Any]] = []

        if results_dir.is_dir():
            for fp in sorted(results_dir.glob("*.csv"), key=lambda p: p.stat().st_mtime, reverse=True):
                summary = self._summarize_experiment_csv(fp)
                if summary:
                    csv_reports.append(summary)

            for mpath in sorted(
                results_dir.glob("*/manifest.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            ):
                try:
                    raw = json.loads(mpath.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(raw, dict):
                    continue
                csv_rel = raw.get("output_csv") or raw.get("csv") or ""
                csv_summary = None
                if csv_rel:
                    cand = Path(str(csv_rel))
                    if not cand.is_absolute():
                        cand = (self.root / cand).resolve()
                    if not cand.is_file():
                        cand = (mpath.parent / Path(str(csv_rel)).name).resolve()
                    csv_summary = self._summarize_experiment_csv(cand)

                kind = "security" if raw.get("benchmark") else "ablation"
                manifests.append(
                    {
                        "name": mpath.parent.name,
                        "kind": kind,
                        "benchmark": raw.get("benchmark") or "",
                        "created_at": str(raw.get("created_at") or ""),
                        "git_commit": str(raw.get("git_commit") or "")[:10],
                        "model": str(raw.get("model") or ""),
                        "think": raw.get("think"),
                        "tasks": list(raw.get("tasks") or raw.get("scenarios") or []),
                        "conditions": list(raw.get("conditions") or raw.get("profiles") or []),
                        "release_gate_passed": raw.get("release_gate_passed"),
                        "summary": raw.get("summary"),
                        "csv_summary": csv_summary,
                    }
                )

        fs_cfg = self.cfg.get("filesystem") or {}
        mounts = list(fs_cfg.get("mounts") or [])
        sandbox_mode = (
            f"docker ({self.shell_docker_image})"
            if self.shell_docker_image
            else ("host (açık)" if self.allow_host_shell else "kapalı (güvenli varsayılan)")
        )
        live_caps = {
            "default_model": self.default_model,
            "num_ctx": self.num_ctx,
            "sandbox_mode": sandbox_mode,
            "docker_image": self.shell_docker_image,
            "allow_host_shell": self.allow_host_shell,
            "block_sensitive": bool(fs_cfg.get("block_sensitive", True)),
            "mounts": [
                {"name": m.get("name"), "path": m.get("path"), "mode": m.get("mode", "ro")}
                for m in mounts
                if isinstance(m, dict)
            ],
            "mcp_servers": [str(m.get("name", "")) for m in self.mcp_configs if m.get("name")],
            "profiles": [p["name"] for p in list_profiles()],
            "recipes_count": len(load_recipes(self.root)),
            "triggers_count": len(self.triggers.list_triggers()),
            "budgets": dict(self.cfg.get("budgets") or {}),
        }

        return {
            "live_capabilities": live_caps,
            "manifests": manifests,
            "csv_reports": csv_reports,
        }

    def pause_session(self, session_id: str) -> dict[str, Any]:
        session = self.get_session(session_id)
        session.pause_event.set()
        if not session.running:
            with session.lock:
                session.status = "duraklatıldı"
                session.state.status = "paused"
            store = CheckpointStore(self.db_path)
            try:
                store.save(session.state)
            finally:
                store.close()
            self.hub.publish_snapshot(session)
        return {"ok": True, "session_id": session.id, "running": session.running}

    def resume_session(self, session_id: str, guidance: str = "") -> WebSession:
        session = self.get_session(session_id)
        if not self._run_lock.acquire(blocking=False):
            raise BusyError("Başka bir ajan görevi şu anda çalışıyor.")

        try:
            store = CheckpointStore(self.db_path)
            try:
                loaded = store.load_latest(session.id)
            finally:
                store.close()

            with session.lock:
                if loaded is not None:
                    session.state = loaded
                resume_step = int(session.state.step)
                goal = (session.state.goal or "").strip()
                open_tasks = [t.description for t in session.state.plan if t.status != "done"]
                if not goal and not guidance.strip():
                    raise ValueError("Devam edilecek kayıtlı görev bulunamadı.")
                resume_prompt = guidance.strip() or (
                    f"Kaldığın {resume_step}. adımdan devam et. "
                    + (
                        f"Kalan alt görevler: {'; '.join(open_tasks)}"
                        if open_tasks
                        else f"Asıl hedef: {goal}"
                    )
                )
                session.running = True
                session.status = "çalışıyor"
                session.pause_event.clear()
        except Exception:
            self._run_lock.release()
            raise

        self._save_index()
        self.hub.publish_snapshot(session)
        t = threading.Thread(
            target=self._run_worker,
            args=(session, resume_prompt, guidance.strip()),
            kwargs={"resume": True, "resume_from_step": resume_step},
            daemon=True,
        )
        t.start()
        return session

    def list_checkpoints(self, session_id: str) -> dict[str, Any]:
        session = self.get_session(session_id)
        store = CheckpointStore(self.db_path)
        try:
            steps = store.list_steps(session.id)
            latest = store.load_latest(session.id)
        finally:
            store.close()
        return {
            "session_id": session.id,
            "steps": steps,
            "latest": latest.model_dump() if latest is not None else None,
        }

    def replay_session(
        self, session_id: str, up_to_step: int | None = None
    ) -> dict[str, Any]:
        session = self.get_session(session_id)
        trace_path = self.traces_dir / f"trace_{session.id}.jsonl"
        return replay_run(
            trace_path,
            session_path=session.session_path,
            up_to_step=up_to_step,
        )

    def _execute_triggered_item(self, item: QueuedTriggerRun) -> str:
        sess = self.create(profile=item.profile)
        applied = self.apply_recipe(sess.id, item.recipe_id, item.params)
        self.submit(sess.id, applied["prompt"])
        return sess.id

    def poll_triggers(self, now: float | None = None) -> list[dict[str, Any]]:
        fired = self.triggers.poll_once(now=now, executor=self._execute_triggered_item)
        return [q.to_dict() for q in fired]

    def approve_trigger_run(self, queue_id: str) -> dict[str, Any]:
        res = self.triggers.approve_queued(queue_id, executor=self._execute_triggered_item)
        return res.to_dict()

    def reject_trigger_run(self, queue_id: str) -> dict[str, Any]:
        res = self.triggers.reject_queued(queue_id)
        return res.to_dict()

    def undo_last_run(
        self, session_id: str, run_id: str | None = None
    ) -> dict[str, Any]:
        session = self.get_session(session_id)
        trash = TrashManager(self.workspace_dir)
        summary = trash.undo_last_run(run_id=run_id)
        session.add_note(summary.message)
        session.add_tui_entry(
            "Geri Alma (undo_last_run)",
            "emerald" if summary.ok else "amber",
            summary.message,
        )
        self.hub.publish_snapshot(session)
        return summary.to_dict()

    def build_snapshot(self, session: WebSession) -> dict[str, Any]:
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
                    "id": m["id"],
                    "name": m["name"],
                    "desc": m["desc"],
                    "tokens": m["tokens"],
                    "active": m["id"] in session.active_exts,
                    "locked": m["locked"],
                }
                for m in self._ext_catalog_meta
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
                "active_recipe_id": session.active_recipe_id,
                "max_steps": session.max_steps_override
                or int(self.cfg.get("loop", {}).get("max_steps", 25)),
                "steps": session.state.step,
                "running": session.running,
            }
            ablation_out = {
                "condition": session.condition,
                "components": [
                    {
                        "name": c["name"],
                        "desc": c["desc"],
                        "active": session.condition in c["in"],
                    }
                    for c in ABLATION_COMPONENTS
                ],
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
        undoable_runs = TrashManager(self.workspace_dir).pending_undo_runs()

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
            "budget": {"used": used_tokens, "limit": self.num_ctx},
            "pending_approval": pending_approval,
            "pending_escalation": pending_escalation,
            "trash": {"undoable_runs": undoable_runs, "count": len(undoable_runs)},
            "tui": tui,
            "notes": notes_copy,
            "ablation": ablation_out,
            "telemetry": telemetry_copy,
        }
