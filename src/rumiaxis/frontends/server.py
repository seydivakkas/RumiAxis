from __future__ import annotations

import asyncio
import contextlib
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

import httpx
import uvicorn
import yaml
from fastapi import FastAPI, File, HTTPException, Query, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from rumiaxis.core.interfaces import LLMClient
from rumiaxis.core.profiles import list_profiles
from rumiaxis.core.recipes import load_recipes
from rumiaxis.web.runtime import BusyError, SessionManager

STATIC_DIR = Path(__file__).resolve().parent.parent / "web" / "static"


class CreateSessionReq(BaseModel):
    model: str | None = None
    perm: str = "smart"
    profile: str | None = None


class SendMessageReq(BaseModel):
    text: str
    attachments: list[str] = Field(default_factory=list)
    model: str | None = None
    perm: str | None = None


class ApprovalReq(BaseModel):
    decision: str


class EscalationReq(BaseModel):
    action: str
    guidance: str = ""


class ToggleExtReq(BaseModel):
    active: bool | None = None


class CheckoutReq(BaseModel):
    node_id: str
    summary: str | None = None


class FaultReq(BaseModel):
    profile: str = "transient"


class ConditionReq(BaseModel):
    condition: str


class TuiReq(BaseModel):
    session_id: str
    command: str


class ApplyRecipeReq(BaseModel):
    recipe_id: str
    params: dict[str, Any] = Field(default_factory=dict)


class CreateRecipeReq(BaseModel):
    id: str | None = None
    name: str
    prompt: str
    icon: str = "bookmark"
    category: str = "ozel"
    description: str = ""
    profile: str = "full"
    extensions: list[str] = Field(default_factory=list)
    perm: str = "smart"
    max_steps: int | None = None
    risk: str | None = None
    parameters: list[dict[str, Any]] = Field(default_factory=list)
    plan: list[str] = Field(default_factory=list)
    verify: list[dict[str, Any]] = Field(default_factory=list)


class SaveSessionRecipeReq(BaseModel):
    name: str
    description: str = ""
    icon: str = "bookmark"


class PreflightRecipeReq(BaseModel):
    params: dict[str, Any] = Field(default_factory=dict)
    perm: str | None = None


class ResumeSessionReq(BaseModel):
    guidance: str = ""


class MemoryRuleReq(BaseModel):
    text: str


class CreateTriggerReq(BaseModel):
    id: str | None = None
    name: str
    kind: str = "schedule"  # schedule | folder
    recipe_id: str
    params: dict[str, Any] = Field(default_factory=dict)
    interval_s: float = 3600.0
    watch_dir: str = ""
    glob_pattern: str = "*.csv"
    enabled: bool = True


class SelectWorkspaceReq(BaseModel):
    path: str


def _load_recipes(root: Path) -> list[dict[str, Any]]:
    return [r.to_dict() for r in load_recipes(root)]


def create_app(
    config_path: str | Path = "configs/full.yaml",
    llm_factory: Callable[[str], LLMClient] | None = None,
) -> FastAPI:
    manager = SessionManager(config_path=config_path, llm_factory=llm_factory)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        manager.hub.set_loop(asyncio.get_running_loop())
        try:
            yield
        finally:
            manager.hub.set_loop(None)

    app = FastAPI(title="RumiAxis v2 — Goose UX", lifespan=lifespan)
    app.state.manager = manager

    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        ollama_ok = False
        try:
            r = httpx.get(f"{manager.ollama_host}/api/tags", timeout=2.0)
            ollama_ok = r.status_code == 200
        except Exception:
            ollama_ok = False
        return {
            "ollama": ollama_ok,
            "uvx": shutil.which("uvx") is not None,
            "model": manager.default_model,
            "workspace": manager.workspace_display_label(),
            "workspace_path": str(manager.workspace_dir),
            "vram_label": manager.vram_label,
        }

    @app.get("/api/workspace")
    def get_workspace() -> dict[str, Any]:
        return manager.get_workspace_info()

    @app.post("/api/workspace/select")
    def select_workspace(req: SelectWorkspaceReq) -> dict[str, Any]:
        try:
            return {"ok": True, **manager.select_workspace(req.path)}
        except BusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/models")
    def models() -> dict[str, Any]:
        names: list[str] = []
        try:
            r = httpx.get(f"{manager.ollama_host}/api/tags", timeout=2.0)
            if r.status_code == 200:
                payload = r.json()
                names = [
                    str(m.get("name"))
                    for m in payload.get("models") or []
                    if m.get("name")
                ]
        except Exception:
            names = []
        if not names:
            names = [manager.default_model]
        elif manager.default_model not in names:
            names.insert(0, manager.default_model)
        return {"models": names, "default": manager.default_model}

    @app.get("/api/recipes")
    def recipes() -> dict[str, Any]:
        return {"recipes": _load_recipes(manager.root)}

    @app.post("/api/recipes")
    def create_recipe_endpoint(req: CreateRecipeReq) -> dict[str, Any]:
        try:
            saved = manager.create_recipe(req.model_dump(exclude_none=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {"ok": True, "recipe": saved, "recipes": _load_recipes(manager.root)}

    @app.delete("/api/recipes/{recipe_id}")
    def delete_recipe_endpoint(recipe_id: str) -> dict[str, Any]:
        try:
            removed = manager.remove_recipe(recipe_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not removed:
            raise HTTPException(status_code=404, detail=f"Tarif bulunamadı: {recipe_id}")
        return {"ok": True, "deleted": recipe_id, "recipes": _load_recipes(manager.root)}

    @app.post("/api/recipes/{recipe_id}/preflight")
    def preflight_recipe_endpoint(
        recipe_id: str, req: PreflightRecipeReq
    ) -> dict[str, Any]:
        try:
            return manager.preflight_recipe(recipe_id, params=req.params, perm=req.perm)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/extensions")
    def extensions(session_id: str | None = Query(default=None)) -> dict[str, Any]:
        try:
            items = manager.list_extensions(session_id=session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"extensions": items}

    @app.get("/api/memory/rules")
    def list_memory_rules() -> dict[str, Any]:
        return {"rules": manager.list_user_rules()}

    @app.post("/api/memory/rules")
    def create_memory_rule(req: MemoryRuleReq) -> dict[str, Any]:
        try:
            rule = manager.add_user_rule(req.text)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "rule": rule, "rules": manager.list_user_rules()}

    @app.put("/api/memory/rules/{rule_id}")
    def update_memory_rule(rule_id: int, req: MemoryRuleReq) -> dict[str, Any]:
        try:
            rule = manager.update_user_rule(rule_id, req.text)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if rule is None:
            raise HTTPException(status_code=404, detail=f"Kural bulunamadı: {rule_id}")
        return {"ok": True, "rule": rule, "rules": manager.list_user_rules()}

    @app.delete("/api/memory/rules/{rule_id}")
    def delete_memory_rule(rule_id: int) -> dict[str, Any]:
        ok = manager.delete_user_rule(rule_id)
        if not ok:
            raise HTTPException(status_code=404, detail=f"Kural bulunamadı: {rule_id}")
        return {"ok": True, "deleted": rule_id, "rules": manager.list_user_rules()}

    @app.get("/api/memory/{tier}")
    def memory_query(
        tier: str,
        q: str = Query(default=""),
        session_id: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        try:
            items = manager.query_memory(tier=tier, q=q, session_id=session_id, limit=limit)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"tier": tier, "q": q, "items": items}

    @app.get("/api/files")
    def files() -> dict[str, Any]:
        return {"files": manager.list_workspace_files()}

    @app.post("/api/files/upload")
    async def upload_files(files: list[UploadFile] = File(...)) -> dict[str, Any]:
        max_bytes = 10 * 1024 * 1024
        uploaded: list[str] = []
        for uf in files:
            data = await uf.read()
            if len(data) > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"Dosya çok büyük (en fazla 10 MB): {uf.filename}",
                )
            try:
                rel = manager.save_uploaded_file(uf.filename or "upload.txt", data)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            uploaded.append(rel)
        return {"uploaded": uploaded, "files": manager.list_workspace_files()}

    @app.get("/api/triggers")
    def list_triggers_ep() -> dict[str, Any]:
        return {
            "triggers": manager.triggers.list_triggers(),
            "queue": manager.triggers.list_queue(),
        }

    @app.post("/api/triggers")
    def create_trigger_ep(req: CreateTriggerReq) -> dict[str, Any]:
        try:
            spec = manager.triggers.add_trigger(req.model_dump(exclude_none=True))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, PermissionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "trigger": spec.to_dict()}

    @app.delete("/api/triggers/{trigger_id}")
    def delete_trigger_ep(trigger_id: str) -> dict[str, Any]:
        ok = manager.triggers.remove_trigger(trigger_id)
        if not ok:
            raise HTTPException(status_code=404, detail=f"Tetikleyici bulunamadı: {trigger_id}")
        return {"ok": True, "deleted": trigger_id}

    @app.post("/api/triggers/poll")
    def poll_triggers_ep() -> dict[str, Any]:
        fired = manager.poll_triggers()
        return {"ok": True, "fired": fired, "queue": manager.triggers.list_queue()}

    @app.get("/api/triggers/queue")
    def list_trigger_queue_ep(status: str | None = Query(default=None)) -> dict[str, Any]:
        return {"queue": manager.triggers.list_queue(status=status)}

    @app.post("/api/triggers/queue/{queue_id}/approve")
    def approve_trigger_ep(queue_id: str) -> dict[str, Any]:
        try:
            item = manager.approve_trigger_run(queue_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, BusyError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "item": item}

    @app.post("/api/triggers/queue/{queue_id}/reject")
    def reject_trigger_ep(queue_id: str) -> dict[str, Any]:
        try:
            item = manager.reject_trigger_run(queue_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "item": item}

    @app.get("/api/profiles")
    def get_profiles() -> dict[str, Any]:
        return {"profiles": list_profiles()}

    @app.get("/api/experiments/summary")
    def experiments_summary() -> dict[str, Any]:
        return manager.get_experiments_summary()

    @app.get("/api/sessions")
    def list_sessions() -> dict[str, Any]:
        return {"sessions": manager.list_sessions()}

    @app.post("/api/sessions")
    def create_session(req: CreateSessionReq) -> dict[str, Any]:
        try:
            sess = manager.create(model=req.model, perm=req.perm, profile=req.profile)
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return manager.build_snapshot(sess)

    @app.get("/api/sessions/{session_id}")
    def get_session(session_id: str) -> dict[str, Any]:
        try:
            sess = manager.get_session(session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return manager.build_snapshot(sess)

    @app.delete("/api/sessions/{session_id}")
    def delete_session(
        session_id: str, archive: bool = Query(default=False)
    ) -> dict[str, Any]:
        try:
            ok = manager.delete_session(session_id, archive=archive)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except BusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not ok:
            raise HTTPException(status_code=404, detail=f"Bilinmeyen oturum: {session_id}")
        return {"ok": True, "deleted": session_id, "sessions": manager.list_sessions()}

    @app.post("/api/sessions/{session_id}/messages")
    def send_message(session_id: str, req: SendMessageReq) -> dict[str, Any]:
        try:
            sess = manager.submit(
                session_id=session_id,
                text=req.text,
                attachments=req.attachments,
                model=req.model,
                perm=req.perm,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except BusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return manager.build_snapshot(sess)

    @app.post("/api/sessions/{session_id}/approvals/{request_id}")
    def approve(session_id: str, request_id: str, req: ApprovalReq) -> dict[str, Any]:
        try:
            ok = manager.resolve_approval(session_id, request_id, req.decision)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not ok:
            raise HTTPException(status_code=409, detail="Bekleyen onay bulunamadı")
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/undo")
    def undo_last(session_id: str, run_id: str | None = None) -> dict[str, Any]:
        try:
            return manager.undo_last_run(session_id, run_id=run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/sessions/{session_id}/pause")
    def pause_session(session_id: str) -> dict[str, Any]:
        try:
            return manager.pause_session(session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/sessions/{session_id}/resume")
    def resume_session(session_id: str, req: ResumeSessionReq) -> dict[str, Any]:
        try:
            sess = manager.resume_session(session_id, guidance=req.guidance)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except BusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return manager.build_snapshot(sess)

    @app.get("/api/sessions/{session_id}/checkpoints")
    def get_checkpoints(session_id: str) -> dict[str, Any]:
        try:
            return manager.list_checkpoints(session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/sessions/{session_id}/replay")
    def replay_session(
        session_id: str, up_to_step: int | None = Query(default=None, ge=0)
    ) -> dict[str, Any]:
        try:
            return manager.replay_session(session_id, up_to_step=up_to_step)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/sessions/{session_id}/apply-recipe")
    def apply_recipe(session_id: str, req: ApplyRecipeReq) -> dict[str, Any]:
        try:
            return manager.apply_recipe(session_id, req.recipe_id, req.params)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/sessions/{session_id}/save-recipe")
    def save_session_recipe(
        session_id: str, req: SaveSessionRecipeReq
    ) -> dict[str, Any]:
        try:
            saved = manager.save_session_as_recipe(
                session_id,
                name=req.name,
                description=req.description,
                icon=req.icon,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "recipe": saved, "recipes": _load_recipes(manager.root)}

    @app.post("/api/sessions/{session_id}/escalations/{request_id}")
    def escalate(session_id: str, request_id: str, req: EscalationReq) -> dict[str, Any]:
        try:
            ok = manager.resolve_escalation(
                session_id, request_id, req.action, req.guidance
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not ok:
            raise HTTPException(status_code=409, detail="Bekleyen eskalasyon bulunamadı")
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/htn/{task_id}/toggle")
    def toggle_htn(session_id: str, task_id: int) -> dict[str, Any]:
        try:
            sess = manager.toggle_htn(session_id, task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return manager.build_snapshot(sess)

    def _do_toggle_ext(session_id: str, name: str, active: bool | None) -> dict[str, Any]:
        try:
            sess = manager.toggle_extension(session_id, name, active)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        snap = manager.build_snapshot(sess)
        ext_item = next((e for e in snap["extensions"] if e["id"] == name), None)
        if ext_item is not None:
            snap["toggled"] = ext_item
        return snap

    @app.post("/api/sessions/{session_id}/extensions/{name}")
    def toggle_extension_legacy(
        session_id: str, name: str, req: ToggleExtReq
    ) -> dict[str, Any]:
        return _do_toggle_ext(session_id, name, req.active)

    @app.post("/api/sessions/{session_id}/extensions/{name}/toggle")
    def toggle_extension(
        session_id: str, name: str, req: ToggleExtReq | None = None
    ) -> dict[str, Any]:
        return _do_toggle_ext(session_id, name, req.active if req else None)

    @app.post("/api/sessions/{session_id}/checkout")
    def checkout(session_id: str, req: CheckoutReq) -> dict[str, Any]:
        try:
            sess = manager.checkout(session_id, req.node_id, branch_summary=req.summary)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except BusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return manager.build_snapshot(sess)

    @app.post("/api/sessions/{session_id}/reset")
    def reset(session_id: str) -> dict[str, Any]:
        try:
            sess = manager.reset(session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except BusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return manager.build_snapshot(sess)

    @app.post("/api/sessions/{session_id}/fault")
    def arm_fault(session_id: str, req: FaultReq) -> dict[str, Any]:
        try:
            sess = manager.arm_fault(session_id, req.profile)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return manager.build_snapshot(sess)

    @app.post("/api/sessions/{session_id}/condition")
    def set_condition(session_id: str, req: ConditionReq) -> dict[str, Any]:
        try:
            sess = manager.set_condition(session_id, req.condition)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return manager.build_snapshot(sess)

    @app.post("/api/tui")
    def tui_command(req: TuiReq) -> dict[str, Any]:
        try:
            return manager.run_tui_command(req.session_id, req.command)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except BusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def _handle_ws(websocket: WebSocket, session_id: str) -> None:
        try:
            sess = manager.get_session(session_id)
        except KeyError:
            await websocket.close(code=4404)
            return

        await websocket.accept()
        q = manager.hub.subscribe(session_id)

        async def _sender() -> None:
            await websocket.send_json(
                {"type": "snapshot", "data": manager.build_snapshot(sess)}
            )
            while True:
                msg = await q.get()
                await websocket.send_json(msg)

        async def _receiver() -> None:
            while True:
                data = await websocket.receive_json()
                mtype = str(data.get("type") or "")
                try:
                    if mtype == "message":
                        text = str(data.get("text") or "").strip()
                        if text in ("/ext", "/tree"):
                            manager.run_tui_command(session_id, text)
                        elif text:
                            manager.submit(
                                session_id=session_id,
                                text=text,
                                attachments=list(data.get("attachments") or []),
                                model=data.get("model"),
                                perm=data.get("perm"),
                            )
                    elif mtype == "command":
                        cmd = str(data.get("command") or "").strip()
                        if cmd:
                            manager.run_tui_command(session_id, cmd)
                    elif mtype == "approval":
                        rid = str(data.get("request_id") or "")
                        dec = str(data.get("decision") or "deny")
                        manager.resolve_approval(session_id, rid, dec)
                    elif mtype == "escalation":
                        rid = str(data.get("request_id") or "")
                        act = str(data.get("action") or "abort")
                        guid = str(data.get("guidance") or "")
                        manager.resolve_escalation(session_id, rid, act, guid)
                except Exception as exc:
                    await websocket.send_json({"type": "error", "detail": str(exc)})

        sender_task = asyncio.create_task(_sender())
        receiver_task = asyncio.create_task(_receiver())
        try:
            done, pending = await asyncio.wait(
                {sender_task, receiver_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for task in done:
                with contextlib.suppress(WebSocketDisconnect, asyncio.CancelledError):
                    task.result()
        finally:
            manager.hub.unsubscribe(session_id, q)

    @app.websocket("/ws/{session_id}")
    async def ws_root(websocket: WebSocket, session_id: str) -> None:
        await _handle_ws(websocket, session_id)

    @app.websocket("/ws/sessions/{session_id}")
    async def ws_sessions(websocket: WebSocket, session_id: str) -> None:
        await _handle_ws(websocket, session_id)

    return app


def main(
    config_path: str = "configs/full.yaml",
    host: str | None = None,
    port: int | None = None,
) -> None:
    cfg = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
    web_cfg = cfg.get("web", {})
    # Güvenlik: yalnızca localhost (127.0.0.1) dinlemesi varsayılan/zorunlu
    bind_host = host or str(web_cfg.get("host", "127.0.0.1"))
    if bind_host not in ("127.0.0.1", "localhost"):
        bind_host = "127.0.0.1"
    bind_port = int(port or web_cfg.get("port", 8765))
    app = create_app(config_path=config_path)
    uvicorn.run(app, host=bind_host, port=bind_port)
