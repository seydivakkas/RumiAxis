from __future__ import annotations

import fnmatch
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from rumiaxis.core.fs_policy import FilesystemPolicy
from rumiaxis.core.recipes import find_recipe, render_recipe

TriggerKind = Literal["schedule", "folder"]
QueueStatus = Literal["awaiting_approval", "executed", "rejected", "failed"]


@dataclass
class TriggerSpec:
    id: str
    name: str
    kind: TriggerKind
    recipe_id: str
    params: dict[str, Any] = field(default_factory=dict)
    interval_s: float = 3600.0
    watch_dir: str = ""
    glob_pattern: str = "*.csv"
    enabled: bool = True
    last_run_ts: float = 0.0
    seen_files: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "recipe_id": self.recipe_id,
            "params": dict(self.params),
            "interval_s": self.interval_s,
            "watch_dir": self.watch_dir,
            "glob_pattern": self.glob_pattern,
            "enabled": self.enabled,
            "last_run_ts": self.last_run_ts,
            "seen_files": dict(self.seen_files),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TriggerSpec":
        kind = str(raw.get("kind", "schedule")).strip().lower()
        if kind not in ("schedule", "folder"):
            raise ValueError(f"Geçersiz tetikleyici türü: {kind!r} ('schedule' veya 'folder' olmalı)")
        return cls(
            id=str(raw.get("id") or f"trg_{uuid.uuid4().hex[:8]}"),
            name=str(raw.get("name") or "Adsız tetikleyici").strip(),
            kind=kind,  # type: ignore[arg-type]
            recipe_id=str(raw.get("recipe_id") or "").strip(),
            params=dict(raw.get("params") or {}),
            interval_s=max(1.0, float(raw.get("interval_s", 3600.0))),
            watch_dir=str(raw.get("watch_dir") or "").strip(),
            glob_pattern=str(raw.get("glob_pattern") or "*.csv").strip() or "*",
            enabled=bool(raw.get("enabled", True)),
            last_run_ts=float(raw.get("last_run_ts", 0.0)),
            seen_files=dict(raw.get("seen_files") or {}),
        )


@dataclass
class QueuedTriggerRun:
    queue_id: str
    trigger_id: str
    trigger_name: str
    recipe_id: str
    recipe_name: str
    risk: str
    profile: str
    prompt: str
    params: dict[str, str]
    plan: list[str]
    trigger_file: str = ""
    status: QueueStatus = "awaiting_approval"
    session_id: str = ""
    error: str = ""
    created_ts: float = field(default_factory=time.time)
    resolved_ts: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "queue_id": self.queue_id,
            "trigger_id": self.trigger_id,
            "trigger_name": self.trigger_name,
            "recipe_id": self.recipe_id,
            "recipe_name": self.recipe_name,
            "risk": self.risk,
            "profile": self.profile,
            "prompt": self.prompt,
            "params": dict(self.params),
            "plan": list(self.plan),
            "trigger_file": self.trigger_file,
            "status": self.status,
            "session_id": self.session_id,
            "error": self.error,
            "created_ts": self.created_ts,
            "resolved_ts": self.resolved_ts,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "QueuedTriggerRun":
        return cls(
            queue_id=str(raw["queue_id"]),
            trigger_id=str(raw["trigger_id"]),
            trigger_name=str(raw.get("trigger_name", "")),
            recipe_id=str(raw["recipe_id"]),
            recipe_name=str(raw.get("recipe_name", "")),
            risk=str(raw.get("risk", "workspace_write")),
            profile=str(raw.get("profile", "full")),
            prompt=str(raw.get("prompt", "")),
            params=dict(raw.get("params") or {}),
            plan=list(raw.get("plan") or []),
            trigger_file=str(raw.get("trigger_file", "")),
            status=str(raw.get("status", "awaiting_approval")),  # type: ignore[arg-type]
            session_id=str(raw.get("session_id", "")),
            error=str(raw.get("error", "")),
            created_ts=float(raw.get("created_ts", 0.0)),
            resolved_ts=float(raw.get("resolved_ts", 0.0)),
        )


class TriggerManager:
    """Zamanlanmış tarifler ve yerel klasör olay tetikleyicileri yöneticisi.

    Güvenlik ilkesi:
    - Salt okunur (`risk == "read_only"`) tarifler tetiklendiğinde otomatik çalışır.
    - Yazma, kabuk veya yıkıcı (`workspace_write`, `exec_or_external`, `destructive`)
      tarifler asla kendiliğinden çalıştırılmaz; onay kuyruğunda (`awaiting_approval`) bekler.
    """

    def __init__(
        self,
        *,
        root: Path,
        state_dir: Path,
        workspace_dir: Path,
        policy: FilesystemPolicy | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.state_dir = Path(state_dir).resolve()
        self.workspace_dir = Path(workspace_dir).resolve()
        self.policy = policy or FilesystemPolicy.for_workspace(self.workspace_dir)
        self.triggers_path = self.state_dir / "triggers.json"
        self.queue_path = self.state_dir / "trigger_queue.json"
        self._lock = threading.RLock()
        self._triggers: dict[str, TriggerSpec] = {}
        self._queue: list[QueuedTriggerRun] = []
        self._load()

    def _load(self) -> None:
        if self.triggers_path.is_file():
            try:
                rows = json.loads(self.triggers_path.read_text(encoding="utf-8"))
                for item in rows:
                    spec = TriggerSpec.from_dict(item)
                    self._triggers[spec.id] = spec
            except Exception:
                pass
        if self.queue_path.is_file():
            try:
                rows = json.loads(self.queue_path.read_text(encoding="utf-8"))
                self._queue = [QueuedTriggerRun.from_dict(r) for r in rows]
            except Exception:
                pass

    def _save(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.triggers_path.write_text(
            json.dumps([t.to_dict() for t in self._triggers.values()], indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        self.queue_path.write_text(
            json.dumps([q.to_dict() for q in self._queue[-200:]], indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def _resolve_watch_dir(self, watch_dir: str) -> Path:
        req = (watch_dir or "").strip() or "."
        return self.policy.authorize(req, action="list", tool="folder_trigger")

    def add_trigger(self, payload: dict[str, Any]) -> TriggerSpec:
        spec = TriggerSpec.from_dict(payload)
        if not spec.recipe_id:
            raise ValueError("Tetikleyici için 'recipe_id' zorunludur")
        if find_recipe(self.root, spec.recipe_id) is None:
            raise KeyError(f"Bilinmeyen tarif: {spec.recipe_id}")
        if spec.kind == "folder":
            # İzlenecek klasör mutlaka FilesystemPolicy sınırları içinde olmalı
            self._resolve_watch_dir(spec.watch_dir)
        with self._lock:
            self._triggers[spec.id] = spec
            self._save()
        return spec

    def remove_trigger(self, trigger_id: str) -> bool:
        with self._lock:
            existed = self._triggers.pop(trigger_id, None) is not None
            if existed:
                self._save()
            return existed

    def list_triggers(self) -> list[dict[str, Any]]:
        with self._lock:
            return [t.to_dict() for t in self._triggers.values()]

    def list_queue(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = self._queue
            if status:
                items = [q for q in items if q.status == status]
            return [q.to_dict() for q in items]

    def _dispatch_trigger(
        self,
        spec: TriggerSpec,
        *,
        trigger_file: str = "",
        executor: Callable[[QueuedTriggerRun], str] | None = None,
    ) -> QueuedTriggerRun | None:
        recipe = find_recipe(self.root, spec.recipe_id)
        if recipe is None:
            return None

        eff_params = dict(spec.params)
        if trigger_file:
            eff_params["trigger_file"] = trigger_file
            # Tarifin ilk workspace_file parametresini açıkça verilmemişse otomatik doldur
            for p in recipe.parameters:
                if p.type == "workspace_file" and not eff_params.get(p.name):
                    eff_params[p.name] = trigger_file
                    break

        rendered = render_recipe(recipe, eff_params)
        item = QueuedTriggerRun(
            queue_id=f"q_{uuid.uuid4().hex[:8]}",
            trigger_id=spec.id,
            trigger_name=spec.name,
            recipe_id=recipe.id,
            recipe_name=recipe.name,
            risk=recipe.risk,
            profile=recipe.profile,
            prompt=rendered.prompt,
            params=dict(rendered.params),
            plan=list(rendered.plan),
            trigger_file=trigger_file,
            status="awaiting_approval",
        )

        # Salt okunur tarifler otomatik çalışır; yazma/kabuk/silme onay kuyruğunda bekler!
        if recipe.risk == "read_only" and executor is not None:
            try:
                item.session_id = str(executor(item) or "")
                item.status = "executed"
                item.resolved_ts = time.time()
            except Exception as exc:
                item.status = "failed"
                item.error = str(exc)
                item.resolved_ts = time.time()
        elif recipe.risk == "read_only" and executor is None:
            item.status = "executed"
            item.resolved_ts = time.time()

        self._queue.append(item)
        return item

    def poll_once(
        self,
        *,
        now: float | None = None,
        executor: Callable[[QueuedTriggerRun], str] | None = None,
    ) -> list[QueuedTriggerRun]:
        """Vadesi gelen zamanlayıcıları ve klasörlere düşen yeni dosyaları tarar."""
        ts = time.time() if now is None else float(now)
        fired: list[QueuedTriggerRun] = []

        with self._lock:
            changed = False
            for spec in self._triggers.values():
                if not spec.enabled:
                    continue

                if spec.kind == "schedule":
                    if spec.last_run_ts == 0.0 or (ts - spec.last_run_ts) >= spec.interval_s:
                        item = self._dispatch_trigger(spec, executor=executor)
                        spec.last_run_ts = ts
                        changed = True
                        if item is not None:
                            fired.append(item)

                elif spec.kind == "folder":
                    try:
                        watch_path = self._resolve_watch_dir(spec.watch_dir)
                    except PermissionError:
                        continue
                    if not watch_path.is_dir():
                        continue
                    for fp in sorted(watch_path.iterdir()):
                        if not fp.is_file():
                            continue
                        if not fnmatch.fnmatch(fp.name, spec.glob_pattern):
                            continue
                        if self.policy.is_sensitive_path(fp.name, fp) is not None:
                            continue
                        try:
                            st = fp.stat()
                        except OSError:
                            continue
                        sig = f"{st.st_mtime_ns}:{st.st_size}"
                        try:
                            rel_ws = str(fp.resolve().relative_to(self.workspace_dir)).replace("\\", "/")
                        except ValueError:
                            dec = self.policy.evaluate(str(fp), action="read")
                            if dec.allowed and dec.mount not in ("workspace", "outside"):
                                rel_ws = f"@{dec.mount}/{fp.name}"
                            else:
                                continue
                        if spec.seen_files.get(rel_ws) == sig:
                            continue
                        spec.seen_files[rel_ws] = sig
                        spec.last_run_ts = ts
                        changed = True
                        item = self._dispatch_trigger(
                            spec, trigger_file=rel_ws, executor=executor
                        )
                        if item is not None:
                            fired.append(item)

            if changed:
                self._save()
        return fired

    def approve_queued(
        self,
        queue_id: str,
        *,
        executor: Callable[[QueuedTriggerRun], str] | None = None,
    ) -> QueuedTriggerRun:
        with self._lock:
            target = next((q for q in self._queue if q.queue_id == queue_id), None)
            if target is None:
                raise KeyError(f"Kuyruk kaydı bulunamadı: {queue_id}")
            if target.status != "awaiting_approval":
                raise ValueError(f"Kayıt onay beklemiyor (durum: {target.status})")
            if executor is not None:
                try:
                    target.session_id = str(executor(target) or "")
                    target.status = "executed"
                except Exception as exc:
                    target.status = "failed"
                    target.error = str(exc)
            else:
                target.status = "executed"
            target.resolved_ts = time.time()
            self._save()
            return target

    def reject_queued(self, queue_id: str) -> QueuedTriggerRun:
        with self._lock:
            target = next((q for q in self._queue if q.queue_id == queue_id), None)
            if target is None:
                raise KeyError(f"Kuyruk kaydı bulunamadı: {queue_id}")
            if target.status != "awaiting_approval":
                raise ValueError(f"Kayıt onay beklemiyor (durum: {target.status})")
            target.status = "rejected"
            target.resolved_ts = time.time()
            self._save()
            return target
