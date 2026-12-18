from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from rumiaxis.core.extensions import ExtensionManager
from rumiaxis.core.interfaces import RunContext
from rumiaxis.core.profiles import BUILTIN_PROFILES, estimate_schema_tokens, get_profile
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.extensions.fs_core import FsCoreExtension
from rumiaxis.extensions.memory_fts import MemoryExtension
from rumiaxis.extensions.shell_sandbox import ShellSandboxExtension
from rumiaxis.memory.persistent import PersistentMemory
from rumiaxis.memory.working import WorkingMemory
from rumiaxis.state.schema import TaskState

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
_VALID_RISKS = {"read_only", "workspace_write", "exec_or_external", "destructive"}
_VALID_PERMS = {"smart", "auto", "chat"}
_PROFILE_TOKEN_CACHE: dict[str, int] = {}


def estimate_profile_tokens(profile_name: str) -> int:
    """Seçilen yetenek profilinin yaklaşık araç şeması token yükünü önbellekli hesaplar."""
    key = (profile_name or "full").strip().lower()
    if key not in BUILTIN_PROFILES:
        key = "full"
    if key in _PROFILE_TOKEN_CACHE:
        return _PROFILE_TOKEN_CACHE[key]

    prof = get_profile(key)
    ctx = RunContext(run_id=f"_est_{key}", goal="", workdir=Path("."))
    reg = ToolRegistry()
    mgr = ExtensionManager(ctx, reg, profile=prof)
    wm = WorkingMemory(TaskState(task_id=ctx.run_id, goal=""))
    pm = PersistentMemory(":memory:")
    mgr.register(FsCoreExtension())
    mgr.register(MemoryExtension(wm, pm))
    mgr.register(ShellSandboxExtension(docker_image="alpine:3.20"))
    for ext_name in prof.default_extensions:
        if ext_name in mgr.catalog() and not mgr.is_active(ext_name):
            mgr.activate(ext_name)
    if key == "full" and not mgr.is_active("shell_sandbox"):
        mgr.activate("shell_sandbox")
    mgr.install_loader_tool()
    tokens = estimate_schema_tokens(reg)
    _PROFILE_TOKEN_CACHE[key] = tokens
    return tokens


@dataclass(frozen=True)
class RecipeParam:
    name: str
    label: str
    type: str = "string"  # string | workspace_file | select
    default: str = ""
    required: bool = False
    options: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RecipeParam":
        name = str(raw.get("name", "")).strip()
        if not name:
            raise ValueError("Tarif parametresinde 'name' alanı zorunludur")
        ptype = str(raw.get("type", "string")).strip().lower()
        if ptype not in ("string", "workspace_file", "select"):
            ptype = "string"
        opts = tuple(str(o) for o in (raw.get("options") or []))
        return cls(
            name=name,
            label=str(raw.get("label") or name),
            type=ptype,
            default=str(raw.get("default", "")),
            required=bool(raw.get("required", False)),
            options=opts,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "type": self.type,
            "default": self.default,
            "required": self.required,
            "options": list(self.options),
        }


@dataclass(frozen=True)
class RecipeSpec:
    id: str
    name: str
    prompt: str
    icon: str = "sparkles"
    category: str = "genel"
    description: str = ""
    profile: str = "full"
    extensions: tuple[str, ...] = ()
    perm: str = "smart"
    max_steps: int | None = None
    risk: str = "workspace_write"
    parameters: tuple[RecipeParam, ...] = ()
    plan: tuple[str, ...] = ()
    verify: tuple[dict[str, Any], ...] = ()
    source_file: str = ""

    @property
    def estimated_tokens(self) -> int:
        return estimate_profile_tokens(self.profile)

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, default_id: str = "", source_file: str = "") -> "RecipeSpec":
        name = str(data.get("name", "")).strip()
        prompt = str(data.get("prompt", "")).strip()
        if not name or not prompt:
            raise ValueError("Tarifte 'name' ve 'prompt' zorunludur")

        rid = str(data.get("id") or default_id or re.sub(r"[^a-z0-9_]+", "_", name.lower())).strip()
        raw_profile = str(data.get("profile") or "full").strip().lower()
        profile = raw_profile if raw_profile in BUILTIN_PROFILES else "full"
        prof_obj = get_profile(profile)

        raw_exts = data.get("extensions")
        if isinstance(raw_exts, list) and raw_exts:
            exts = tuple(str(x).strip() for x in raw_exts if str(x).strip())
        else:
            exts = tuple(prof_obj.default_extensions)
        if "fs_core" not in exts:
            exts = ("fs_core",) + exts

        raw_perm = str(data.get("perm") or "smart").strip().lower()
        perm = raw_perm if raw_perm in _VALID_PERMS else "smart"

        raw_max_steps = data.get("max_steps")
        max_steps = int(raw_max_steps) if raw_max_steps is not None and str(raw_max_steps).strip() else None

        raw_risk = str(data.get("risk") or "").strip().lower()
        if raw_risk in _VALID_RISKS:
            risk = raw_risk
        elif profile == "research-readonly":
            risk = "read_only"
        elif "shell_sandbox" in exts:
            risk = "exec_or_external"
        else:
            risk = "workspace_write"

        params: list[RecipeParam] = []
        for item in data.get("parameters") or []:
            if isinstance(item, dict) and item.get("name"):
                params.append(RecipeParam.from_dict(item))

        plan = tuple(str(step).strip() for step in (data.get("plan") or []) if str(step).strip())
        verify = tuple(dict(v) for v in (data.get("verify") or []) if isinstance(v, dict))

        return cls(
            id=rid,
            name=name,
            prompt=prompt,
            icon=str(data.get("icon") or "sparkles"),
            category=str(data.get("category") or "genel"),
            description=str(data.get("description") or ""),
            profile=profile,
            extensions=exts,
            perm=perm,
            max_steps=max_steps,
            risk=risk,
            parameters=tuple(params),
            plan=plan,
            verify=verify,
            source_file=source_file,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "icon": self.icon,
            "name": self.name,
            "prompt": self.prompt,
            "category": self.category,
            "description": self.description,
            "profile": self.profile,
            "extensions": list(self.extensions),
            "perm": self.perm,
            "max_steps": self.max_steps,
            "risk": self.risk,
            "estimated_tokens": self.estimated_tokens,
            "parameters": [p.to_dict() for p in self.parameters],
            "plan": list(self.plan),
            "verify": [dict(v) for v in self.verify],
        }


@dataclass(frozen=True)
class RenderedRecipe:
    recipe: RecipeSpec
    params: dict[str, str]
    prompt: str
    plan: list[str]
    verify: list[dict[str, Any]] = field(default_factory=list)


def _substitute(template: str, values: dict[str, str]) -> str:
    def _repl(match: re.Match[str]) -> str:
        key = match.group(1)
        return values.get(key, match.group(0))

    return _PLACEHOLDER_RE.sub(_repl, template)


def render_recipe(
    recipe: RecipeSpec, params: dict[str, Any] | None = None
) -> RenderedRecipe:
    """Tarif parametrelerini doğrular ve prompt/plan/verify şablonlarına yerleştirir."""
    provided = params or {}
    resolved: dict[str, str] = {}
    for p in recipe.parameters:
        raw_val = provided.get(p.name)
        val = str(raw_val).strip() if raw_val is not None and str(raw_val).strip() else p.default
        if p.required and not val:
            raise ValueError(f"Zorunlu tarif parametresi eksik: {p.label} ({p.name})")
        resolved[p.name] = val

    # Tanımsız ama açıkça gönderilen ek anahtarları da destekle
    for k, v in provided.items():
        if k not in resolved and v is not None:
            resolved[str(k)] = str(v).strip()

    rendered_prompt = _substitute(recipe.prompt, resolved)
    rendered_plan = [_substitute(step, resolved) for step in recipe.plan]
    rendered_verify: list[dict[str, Any]] = []
    for check in recipe.verify:
        rendered_verify.append(
            {
                k: (_substitute(v, resolved) if isinstance(v, str) else v)
                for k, v in check.items()
            }
        )
    return RenderedRecipe(
        recipe=recipe,
        params=resolved,
        prompt=rendered_prompt,
        plan=rendered_plan,
        verify=rendered_verify,
    )


def load_recipes(root: Path) -> list[RecipeSpec]:
    """configs/recipes/*.yaml (yoksa configs/recipes.yaml) içindeki tüm tarifleri yükler."""
    recipes_dir = Path(root) / "configs" / "recipes"
    items: list[RecipeSpec] = []
    if recipes_dir.is_dir():
        for fp in sorted(recipes_dir.glob("*.yaml")):
            try:
                data = yaml.safe_load(fp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(data, dict) and data.get("name") and data.get("prompt"):
                try:
                    items.append(
                        RecipeSpec.from_dict(data, default_id=fp.stem, source_file=str(fp))
                    )
                except ValueError:
                    continue
            elif isinstance(data, dict) and isinstance(data.get("recipes"), list):
                for idx, entry in enumerate(data["recipes"]):
                    if isinstance(entry, dict) and entry.get("name") and entry.get("prompt"):
                        try:
                            items.append(
                                RecipeSpec.from_dict(
                                    entry, default_id=f"{fp.stem}_{idx}", source_file=str(fp)
                                )
                            )
                        except ValueError:
                            continue
    if items:
        return items

    single = Path(root) / "configs" / "recipes.yaml"
    if not single.exists():
        return []
    data = yaml.safe_load(single.read_text(encoding="utf-8")) or {}
    for idx, entry in enumerate(data.get("recipes") or []):
        if isinstance(entry, dict) and entry.get("name") and entry.get("prompt"):
            try:
                items.append(
                    RecipeSpec.from_dict(entry, default_id=f"r_{idx + 1}", source_file=str(single))
                )
            except ValueError:
                continue
    return items


def find_recipe(root: Path, recipe_id: str) -> RecipeSpec | None:
    target = (recipe_id or "").strip()
    for r in load_recipes(root):
        if r.id == target:
            return r
    return None
