from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

import yaml

from rumiaxis.core.fs_policy import FilesystemPolicy
from rumiaxis.core.interfaces import LLMClient, RunContext
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.core.triggers import TriggerManager
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.mcp_bridge import McpClientPool
from rumiaxis.extensions.memory_fts import MemoryExtension
from rumiaxis.extensions.shell_sandbox import (
    DEFAULT_DOCKER_IMAGE,
    ShellSandboxExtension,
    resolve_docker_image,
)
from rumiaxis.extensions.web_search import WebSearchExtension
from rumiaxis.memory.episodic import EpisodicMemory
from rumiaxis.memory.persistent import PersistentMemory
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.checkpoint import CheckpointStore
from rumiaxis.state.schema import TaskState
from rumiaxis.web.experiments_service import (
    get_experiments_summary as _get_experiments_summary,
    summarize_experiment_csv,
)
from rumiaxis.web.recipes_service import RecipesService
from rumiaxis.web.runner import TaskRunner
from rumiaxis.web.sessions import (
    ABLATION_FLAGS,
    DEFAULT_SESSION_TITLE,
    TRACKED_HOOK_EVENTS,
    ArmableFaultHook,
    BusyError,
    ExtensionSyncHook,
    Hub,
    SessionStoreService,
    WebEventsHook,
    WebSession,
    WebTracerHook,
)
from rumiaxis.web.workspace_security import (
    build_workspace_info,
    list_workspace_files as _list_ws_files,
    safe_workspace_file as _safe_ws_file,
    save_uploaded_file as _save_ws_upload,
    validate_workspace_candidate,
    workspace_display_label as _ws_display_label,
)

__all__ = [
    "ABLATION_FLAGS",
    "ArmableFaultHook",
    "BusyError",
    "DEFAULT_SESSION_TITLE",
    "ExtensionSyncHook",
    "Hub",
    "SessionManager",
    "TRACKED_HOOK_EVENTS",
    "WebEventsHook",
    "WebSession",
    "WebTracerHook",
    "summarize_experiment_csv",
]


class SessionManager:
    """RumiAxis web oturumları, görev yürütme, tarif ve deney servislerinin ince cephesi (facade)."""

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
        self.trigger_poll_interval_s = float(web_cfg.get("trigger_poll_interval_s", 15.0))
        self.trigger_scheduler_running: bool = False
        self.vram_label = str(web_cfg.get("vram_label", "8 GB VRAM"))
        self.run_pytest_on_write = bool(web_cfg.get("run_pytest_on_write", False))
        self.allow_host_shell = bool(web_cfg.get("allow_host_shell", False))
        raw_docker = web_cfg.get("shell_docker_image")
        self._raw_docker_cfg = str(raw_docker) if raw_docker is not None else None
        self._default_docker_image = str(
            (self.cfg.get("sandbox") or {}).get("default_docker_image") or DEFAULT_DOCKER_IMAGE
        )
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

        CheckpointStore(self.db_path).close()
        PersistentMemory(self.db_path).close()
        EpisodicMemory(self.db_path).close()

        self.sessions = SessionStoreService(self)
        self.runner = TaskRunner(self)
        self.recipes = RecipesService(self)
        self.mcp_pool = McpClientPool(
            default_timeout_s=float(web_cfg.get("mcp_timeout_s", 30.0))
        )
        self.hub = Hub(self.build_snapshot)
        self._ext_catalog_meta = self._compute_ext_catalog_meta()
        self.triggers = TriggerManager(
            root=self.root,
            state_dir=self.state_dir,
            workspace_dir=self.workspace_dir,
            policy=FilesystemPolicy.from_config(
                self.workspace_dir, self.cfg.get("filesystem")
            ),
        )
        self.sessions.load_sessions()

    def close_resources(self) -> None:
        """Sunucu kapanırken havuzdaki tüm sıcak MCP süreçlerini temizce kapatır."""
        self.mcp_pool.close_all()

    @property
    def _sessions(self) -> dict[str, WebSession]:
        return self.sessions._sessions

    @property
    def _lock(self):
        return self.sessions._lock

    @property
    def default_model(self) -> str:
        return str(self.cfg.get("model", {}).get("name", "qwen3.5:4b"))

    @property
    def ollama_host(self) -> str:
        return str(self.cfg.get("model", {}).get("host", "http://localhost:11434")).rstrip("/")

    @property
    def num_ctx(self) -> int:
        return int(self.cfg.get("model", {}).get("num_ctx", 8192))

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
                WebSearchExtension(),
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

    def _load_saved_workspace(self) -> None:
        if not self.workspace_state_path.exists():
            return
        try:
            data = json.loads(self.workspace_state_path.read_text(encoding="utf-8"))
            saved_path = str(data.get("path") or "").strip()
            if saved_path:
                self.workspace_dir = self._validate_workspace_candidate(
                    saved_path, allow_create=False
                )
        except Exception:
            pass

    def _validate_workspace_candidate(
        self, raw_path: str, *, allow_create: bool = True
    ) -> Path:
        return validate_workspace_candidate(
            self.root, self.cfg, raw_path, allow_create=allow_create
        )

    def _safe_workspace_file(
        self, rel: str, session_id: str | None = None
    ) -> Path | None:
        return _safe_ws_file(self.get_workspace_dir(session_id), rel)

    def _save_index(self) -> None:
        self.sessions.save_index()

    def _make_llm(self, model_name: str) -> LLMClient:
        return self.runner.make_llm(model_name)

    # --- Workspace (oturum bazlı izolasyon + varsayılan fallback) ---

    def get_workspace_dir(self, session_id: str | None = None) -> Path:
        if session_id:
            try:
                sess = self.sessions.get_session(session_id)
                if sess.workspace_dir is not None:
                    return sess.workspace_dir
            except KeyError:
                pass
        return self.workspace_dir

    def workspace_display_label(self, session_id: str | None = None) -> str:
        return _ws_display_label(self.root, self.get_workspace_dir(session_id))

    def get_workspace_info(self, session_id: str | None = None) -> dict[str, Any]:
        if session_id:
            sess = self.sessions.get_session(session_id)
            active_ws = sess.workspace_dir or self.workspace_dir
            is_busy = bool(sess.running)
        else:
            active_ws = self.workspace_dir
            is_busy = self.sessions.any_running()
        return build_workspace_info(
            self.root,
            self.cfg,
            active_ws,
            is_busy=is_busy,
            docker_image=self.shell_docker_image,
            session_id=session_id,
        )

    def select_workspace(
        self, raw_path: str, *, session_id: str | None = None
    ) -> dict[str, Any]:
        if session_id:
            sess = self.sessions.get_session(session_id)
            with sess.lock:
                if sess.running:
                    raise BusyError(
                        "Bu oturumda görev çalışırken workspace değiştirilemez."
                    )
            target = self._validate_workspace_candidate(raw_path, allow_create=True)
            with sess.lock:
                sess.workspace_dir = target
            self._save_index()
            self.hub.publish_snapshot(sess)
            info = self.get_workspace_info(session_id=session_id)
            info["files"] = self.list_workspace_files(session_id=session_id)
            return info

        if self.sessions.any_running():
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

    def list_workspace_files(
        self, limit: int = 300, session_id: str | None = None
    ) -> list[str]:
        return _list_ws_files(self.get_workspace_dir(session_id), limit=limit)

    def save_uploaded_file(
        self, filename: str, content: bytes, session_id: str | None = None
    ) -> str:
        return _save_ws_upload(self.get_workspace_dir(session_id), filename, content)

    # --- Oturum delegasyonu ---

    def list_sessions(self) -> list[dict[str, Any]]:
        return self.sessions.list_sessions()

    def get_session(self, session_id: str) -> WebSession:
        return self.sessions.get_session(session_id)

    def create(
        self,
        model: str | None = None,
        perm: str = "smart",
        profile: str | None = None,
        workspace_dir: Path | None = None,
    ) -> WebSession:
        return self.sessions.create(
            model=model, perm=perm, profile=profile, workspace_dir=workspace_dir
        )

    def delete_session(self, session_id: str, *, archive: bool = False) -> bool:
        return self.sessions.delete_session(session_id, archive=archive)

    def toggle_htn(self, session_id: str, task_id: int) -> WebSession:
        return self.sessions.toggle_htn(session_id, task_id)

    def list_extensions(self, session_id: str | None = None) -> list[dict[str, Any]]:
        return self.sessions.list_extensions(session_id)

    def toggle_extension(
        self, session_id: str, name: str, active: bool | None = None
    ) -> WebSession:
        return self.sessions.toggle_extension(session_id, name, active=active)

    def checkout(
        self,
        session_id: str,
        node_id: str,
        branch_summary: str | None = None,
    ) -> WebSession:
        return self.sessions.checkout(session_id, node_id, branch_summary=branch_summary)

    def query_memory(
        self,
        tier: str,
        q: str = "",
        session_id: str | None = None,
        limit: int = 20,
    ) -> list[Any]:
        return self.sessions.query_memory(tier, q=q, session_id=session_id, limit=limit)

    def reset(self, session_id: str) -> WebSession:
        return self.sessions.reset(session_id)

    def arm_fault(self, session_id: str, profile: str = "transient") -> WebSession:
        return self.sessions.arm_fault(session_id, profile=profile)

    def set_condition(self, session_id: str, condition: str) -> WebSession:
        return self.sessions.set_condition(session_id, condition)

    def set_session_profile(self, session_id: str, profile_name: str) -> dict[str, Any]:
        return self.sessions.set_session_profile(session_id, profile_name)

    def set_session_subagents(self, session_id: str, enabled: bool) -> dict[str, Any]:
        return self.sessions.set_session_subagents(session_id, enabled)

    def list_user_rules(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.sessions.list_user_rules(limit=limit)

    def add_user_rule(self, text: str) -> dict[str, Any]:
        return self.sessions.add_user_rule(text)

    def update_user_rule(self, rule_id: int, text: str) -> dict[str, Any] | None:
        return self.sessions.update_user_rule(rule_id, text)

    def delete_user_rule(self, rule_id: int) -> bool:
        return self.sessions.delete_user_rule(rule_id)

    def build_snapshot(self, session: WebSession) -> dict[str, Any]:
        return self.sessions.build_snapshot(session)

    # --- Görev yürütme delegasyonu ---

    def submit(
        self,
        session_id: str,
        text: str,
        attachments: list[str] | None = None,
        model: str | None = None,
        perm: str | None = None,
    ) -> WebSession:
        return self.runner.submit(
            session_id, text, attachments=attachments, model=model, perm=perm
        )

    def start_audit(
        self, session_id: str, model: str | None = None, focus: str = ""
    ) -> WebSession:
        return self.runner.start_audit(session_id, model=model, focus=focus)

    def resolve_approval(self, session_id: str, request_id: str, decision: str) -> bool:
        return self.runner.resolve_approval(session_id, request_id, decision)

    def resolve_escalation(
        self, session_id: str, request_id: str, action: str, guidance: str = ""
    ) -> bool:
        return self.runner.resolve_escalation(
            session_id, request_id, action, guidance=guidance
        )

    def pause_session(self, session_id: str) -> dict[str, Any]:
        return self.runner.pause_session(session_id)

    def resume_session(self, session_id: str, guidance: str = "") -> WebSession:
        return self.runner.resume_session(session_id, guidance=guidance)

    def list_checkpoints(self, session_id: str) -> dict[str, Any]:
        return self.runner.list_checkpoints(session_id)

    def replay_session(
        self, session_id: str, up_to_step: int | None = None
    ) -> dict[str, Any]:
        return self.runner.replay_session(session_id, up_to_step=up_to_step)

    def run_tui_command(self, session_id: str, command: str) -> dict[str, Any]:
        return self.runner.run_tui_command(session_id, command)

    def undo_last_run(
        self, session_id: str, run_id: str | None = None
    ) -> dict[str, Any]:
        return self.runner.undo_last_run(session_id, run_id=run_id)

    # --- Tarif & Tetikleyici delegasyonu ---

    def preflight_recipe(
        self,
        recipe_id: str,
        params: dict[str, Any] | None = None,
        perm: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        return self.recipes.preflight_recipe(
            recipe_id, params=params, perm=perm, session_id=session_id
        )

    def create_recipe(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.recipes.create_recipe(payload)

    def remove_recipe(self, recipe_id: str) -> bool:
        return self.recipes.remove_recipe(recipe_id)

    def save_session_as_recipe(
        self,
        session_id: str,
        *,
        name: str,
        description: str = "",
        icon: str = "bookmark",
    ) -> dict[str, Any]:
        return self.recipes.save_session_as_recipe(
            session_id, name=name, description=description, icon=icon
        )

    def apply_recipe(
        self,
        session_id: str,
        recipe_id: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.recipes.apply_recipe(session_id, recipe_id, params=params)

    def poll_triggers(self, now: float | None = None) -> list[dict[str, Any]]:
        return self.recipes.poll_triggers(now=now)

    def approve_trigger_run(self, queue_id: str) -> dict[str, Any]:
        return self.recipes.approve_trigger_run(queue_id)

    def reject_trigger_run(self, queue_id: str) -> dict[str, Any]:
        return self.recipes.reject_trigger_run(queue_id)

    # --- Deney & Ablasyon delegasyonu ---

    def get_experiments_summary(self) -> dict[str, Any]:
        return _get_experiments_summary(
            self.root,
            self.cfg,
            default_model=self.default_model,
            num_ctx=self.num_ctx,
            shell_docker_image=self.shell_docker_image,
            allow_host_shell=self.allow_host_shell,
            triggers_count=len(self.triggers.list_triggers()),
            trigger_scheduler_running=self.trigger_scheduler_running,
            trigger_poll_interval_s=self.trigger_poll_interval_s,
            mcp_configs=self.mcp_configs,
        )
