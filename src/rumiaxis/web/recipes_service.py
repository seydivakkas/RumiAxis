from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rumiaxis.core.recipes import (
    delete_recipe,
    find_recipe,
    render_recipe,
    run_recipe_preflight,
    save_recipe,
)
from rumiaxis.core.session import SessionTree
from rumiaxis.core.triggers import QueuedTriggerRun
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.checkpoint import CheckpointStore

if TYPE_CHECKING:
    from rumiaxis.web.runtime import SessionManager


class RecipesService:
    """Tarif ön kontrolü, CRUD, oturuma bağlama ve tetikleyici yürütme servisi."""

    def __init__(self, manager: "SessionManager") -> None:
        self.manager = manager

    def preflight_recipe(
        self,
        recipe_id: str,
        params: dict[str, Any] | None = None,
        perm: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        recipe = find_recipe(self.manager.root, recipe_id)
        if recipe is None:
            raise KeyError(f"Bilinmeyen tarif: {recipe_id}")
        workdir = self.manager.get_workspace_dir(session_id)
        return run_recipe_preflight(
            recipe,
            workdir=workdir,
            params=params,
            shell_docker_image=self.manager.shell_docker_image,
            allow_host_shell=self.manager.allow_host_shell,
            perm=perm,
        )

    def create_recipe(self, payload: dict[str, Any]) -> dict[str, Any]:
        spec = save_recipe(self.manager.root, payload)
        return spec.to_dict()

    def remove_recipe(self, recipe_id: str) -> bool:
        return delete_recipe(self.manager.root, recipe_id)

    def save_session_as_recipe(
        self,
        session_id: str,
        *,
        name: str,
        description: str = "",
        icon: str = "bookmark",
    ) -> dict[str, Any]:
        session = self.manager.get_session(session_id)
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
        spec = save_recipe(self.manager.root, payload)
        session.add_note(f"Oturum tarif olarak kaydedildi: {spec.name} ({spec.id}.yaml)")
        self.manager.hub.publish_snapshot(session)
        return spec.to_dict()

    def apply_recipe(
        self,
        session_id: str,
        recipe_id: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        session = self.manager.get_session(session_id)
        recipe = find_recipe(self.manager.root, recipe_id)
        if recipe is None:
            raise KeyError(f"Bilinmeyen tarif: {recipe_id}")
        rendered = render_recipe(recipe, params)

        known_exts = {m["id"] for m in self.manager._ext_catalog_meta}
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

        store = CheckpointStore(self.manager.db_path)
        try:
            store.save(session.state)
        finally:
            store.close()

        session.add_note(
            f"Tarif bağlandı: {recipe.name} (profil: {recipe.profile}, ~{recipe.estimated_tokens}t)"
        )
        self.manager._save_index()
        self.manager.hub.publish_snapshot(session)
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
            "snapshot": self.manager.build_snapshot(session),
        }

    def execute_triggered_item(self, item: QueuedTriggerRun) -> str:
        sess = self.manager.create(profile=item.profile)
        applied = self.apply_recipe(sess.id, item.recipe_id, item.params)
        self.manager.submit(sess.id, applied["prompt"])
        return sess.id

    def poll_triggers(self, now: float | None = None) -> list[dict[str, Any]]:
        fired = self.manager.triggers.poll_once(now=now, executor=self.execute_triggered_item)
        return [q.to_dict() for q in fired]

    def approve_trigger_run(self, queue_id: str) -> dict[str, Any]:
        res = self.manager.triggers.approve_queued(queue_id, executor=self.execute_triggered_item)
        return res.to_dict()

    def reject_trigger_run(self, queue_id: str) -> dict[str, Any]:
        res = self.manager.triggers.reject_queued(queue_id)
        return res.to_dict()
