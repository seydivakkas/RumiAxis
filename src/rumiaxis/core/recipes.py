from __future__ import annotations

import py_compile
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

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
    max_tokens: int | None = None
    max_wall_s: float | None = None
    risk: str = "workspace_write"
    parameters: tuple[RecipeParam, ...] = ()
    plan: tuple[str, ...] = ()
    verify: tuple[dict[str, Any], ...] = ()
    user_created: bool = False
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
        raw_max_tokens = data.get("max_tokens")
        max_tokens = int(raw_max_tokens) if raw_max_tokens is not None and str(raw_max_tokens).strip() else None
        raw_max_wall_s = data.get("max_wall_s")
        max_wall_s = float(raw_max_wall_s) if raw_max_wall_s is not None and str(raw_max_wall_s).strip() else None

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
            max_tokens=max_tokens,
            max_wall_s=max_wall_s,
            risk=risk,
            parameters=tuple(params),
            plan=plan,
            verify=verify,
            user_created=bool(data.get("user_created", False)),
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
            "max_tokens": self.max_tokens,
            "max_wall_s": self.max_wall_s,
            "risk": self.risk,
            "estimated_tokens": self.estimated_tokens,
            "parameters": [p.to_dict() for p in self.parameters],
            "plan": list(self.plan),
            "verify": [dict(v) for v in self.verify],
            "user_created": self.user_created,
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


_TR_MAP = str.maketrans(
    {
        "ç": "c",
        "ğ": "g",
        "ı": "i",
        "ö": "o",
        "ş": "s",
        "ü": "u",
        "Ç": "c",
        "Ğ": "g",
        "İ": "i",
        "Ö": "o",
        "Ş": "s",
        "Ü": "u",
    }
)


def slugify_recipe_id(text: str) -> str:
    """Tarif adından güvenli dosya/kimlik slug'ı üretir (path traversal engelli)."""
    cleaned = (text or "").strip().translate(_TR_MAP).lower()
    slug = re.sub(r"[^a-z0-9]+", "_", cleaned).strip("_")[:48]
    if not slug:
        raise ValueError("Geçerli bir tarif adı girilmelidir")
    return slug


def save_recipe(root: Path, payload: dict[str, Any]) -> RecipeSpec:
    """Tarifi doğrular ve configs/recipes/<slug>.yaml olarak kaydeder."""
    recipes_dir = (Path(root) / "configs" / "recipes").resolve()
    recipes_dir.mkdir(parents=True, exist_ok=True)

    raw_id = str(payload.get("id") or "").strip()
    slug = slugify_recipe_id(raw_id or str(payload.get("name") or ""))
    target = (recipes_dir / f"{slug}.yaml").resolve()
    if recipes_dir not in target.parents:
        raise PermissionError("Tarif yalnızca configs/recipes/ dizinine kaydedilebilir")

    data = dict(payload)
    data["id"] = slug
    data["user_created"] = bool(data.get("user_created", True))
    spec = RecipeSpec.from_dict(data, default_id=slug, source_file=str(target))

    yaml_doc: dict[str, Any] = {
        "id": spec.id,
        "icon": spec.icon,
        "name": spec.name,
        "category": spec.category,
        "description": spec.description,
        "risk": spec.risk,
        "profile": spec.profile,
        "extensions": list(spec.extensions),
        "perm": spec.perm,
        "user_created": spec.user_created,
    }
    if spec.max_steps is not None:
        yaml_doc["max_steps"] = spec.max_steps
    if spec.max_tokens is not None:
        yaml_doc["max_tokens"] = spec.max_tokens
    if spec.max_wall_s is not None:
        yaml_doc["max_wall_s"] = spec.max_wall_s
    if spec.parameters:
        yaml_doc["parameters"] = [p.to_dict() for p in spec.parameters]
    if spec.plan:
        yaml_doc["plan"] = list(spec.plan)
    if spec.verify:
        yaml_doc["verify"] = [dict(v) for v in spec.verify]
    yaml_doc["prompt"] = spec.prompt

    target.write_text(
        yaml.safe_dump(yaml_doc, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return spec


def delete_recipe(root: Path, recipe_id: str) -> bool:
    """Belirtilen tarif YAML dosyasını configs/recipes/ içinden güvenli biçimde siler."""
    recipes_dir = (Path(root) / "configs" / "recipes").resolve()
    target_id = (recipe_id or "").strip()
    if not target_id or "/" in target_id or "\\" in target_id or ".." in target_id:
        raise ValueError("Geçersiz tarif kimliği")

    for spec in load_recipes(root):
        if spec.id == target_id and spec.source_file:
            fp = Path(spec.source_file).resolve()
            if recipes_dir in fp.parents and fp.is_file():
                fp.unlink()
                return True
    direct = (recipes_dir / f"{target_id}.yaml").resolve()
    if recipes_dir in direct.parents and direct.is_file():
        direct.unlink()
        return True
    return False


def _default_docker_available() -> bool:
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return proc.returncode == 0
    except Exception:
        return False


def run_recipe_preflight(
    recipe: RecipeSpec,
    *,
    workdir: Path,
    params: dict[str, Any] | None = None,
    shell_docker_image: str | None = None,
    allow_host_shell: bool = False,
    perm: str | None = None,
    docker_available_fn: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Tarif çalıştırılmadan önce Docker, izin, dosya varlığı ve parametre kontrollerini yapar."""
    checks: list[dict[str, str]] = []
    blockers: list[str] = []
    warnings: list[str] = []

    def _add(name: str, status: str, message: str) -> None:
        checks.append({"check": name, "status": status, "message": message})
        if status == "error":
            blockers.append(message)
        elif status == "warn":
            warnings.append(message)

    try:
        rendered = render_recipe(recipe, params)
        _add("parameters", "ok", "Tarif parametreleri geçerli.")
    except ValueError as exc:
        _add("parameters", "error", str(exc))
        return {"ok": False, "blockers": blockers, "warnings": warnings, "checks": checks}

    eff_perm = (perm or recipe.perm or "smart").strip().lower()
    if eff_perm == "chat":
        _add(
            "perm",
            "warn",
            "İzin modu 'Salt Sohbet (chat)'; tarif araçları çağrılmayacaktır.",
        )
    else:
        _add("perm", "ok", f"İzin modu uygun ({eff_perm}, profil: {recipe.profile}).")

    # Dosya varlığı kontrolleri
    base = Path(workdir).resolve()
    for p in recipe.parameters:
        if p.type != "workspace_file":
            continue
        val = rendered.params.get(p.name, "").strip()
        if not val:
            continue
        cand = (base / val).resolve()
        in_ws = base in cand.parents or cand == base
        exists = in_ws and cand.is_file()
        if exists:
            _add(f"file:{p.name}", "ok", f"'{val}' workspace içinde bulundu.")
        elif recipe.risk == "read_only":
            _add(
                f"file:{p.name}",
                "error",
                f"Salt-okunur tarif için gerekli dosya bulunamadı: '{val}'.",
            )
        else:
            _add(
                f"file:{p.name}",
                "warn",
                f"'{val}' henüz yok; görev sırasında oluşturulması gerekecek.",
            )

    # Sandbox / shell gereksinimi kontrolü
    if "shell_sandbox" in recipe.extensions:
        if shell_docker_image:
            check_fn = docker_available_fn or _default_docker_available
            if check_fn():
                _add(
                    "sandbox",
                    "ok",
                    f"Docker sandbox hazır ({shell_docker_image}).",
                )
            else:
                _add(
                    "sandbox",
                    "error",
                    f"Docker motoru kapalı veya erişilemiyor ({shell_docker_image}).",
                )
        elif allow_host_shell:
            _add(
                "sandbox",
                "warn",
                "shell_sandbox host execution modunda (sandbox değil; açık izin etkin).",
            )
        else:
            _add(
                "sandbox",
                "error",
                "Tarif shell_sandbox gerektiriyor ancak ne Docker imajı ne allow_host_shell etkin.",
            )

    return {
        "ok": len(blockers) == 0,
        "blockers": blockers,
        "warnings": warnings,
        "checks": checks,
    }


def run_recipe_verifications(
    workdir: Path,
    verify_specs: list[dict[str, Any]],
    *,
    timeout_s: int = 30,
) -> tuple[bool, list[dict[str, Any]]]:
    """Tarifin verify listesindeki deterministik doğrulamaları (file_exists, py_compile, pytest) çalıştırır."""
    if not verify_specs:
        return True, []

    base = Path(workdir).resolve()
    results: list[dict[str, Any]] = []
    all_ok = True

    for spec in verify_specs:
        kind = str(spec.get("kind", "")).strip().lower()
        rel_path = str(spec.get("path", "")).strip()

        if kind == "file_exists":
            cand = (base / rel_path).resolve()
            if not rel_path or (base not in cand.parents and cand != base):
                passed = False
                detail = f"Geçersiz dosya yolu: {rel_path!r}"
            elif not cand.is_file():
                passed = False
                detail = f"Beklenen dosya bulunamadı: {rel_path}"
            elif not bool(spec.get("allow_empty", False)) and cand.stat().st_size == 0:
                passed = False
                detail = f"Dosya boş: {rel_path}"
            else:
                passed = True
                detail = f"Dosya mevcut ({cand.stat().st_size} bayt)"
            results.append({"kind": kind, "target": rel_path, "passed": passed, "detail": detail})
            all_ok = all_ok and passed

        elif kind == "py_compile":
            cand = (base / rel_path).resolve()
            if not rel_path or (base not in cand.parents and cand != base) or not cand.is_file():
                passed = False
                detail = f"Derlenecek Python dosyası bulunamadı: {rel_path}"
            else:
                try:
                    py_compile.compile(str(cand), doraise=True)
                    passed = True
                    detail = "py_compile başarılı"
                except py_compile.PyCompileError as exc:
                    passed = False
                    detail = f"Sözdizimi hatası: {exc.msg}"
            results.append({"kind": kind, "target": rel_path, "passed": passed, "detail": detail})
            all_ok = all_ok and passed

        elif kind == "pytest":
            extra = [str(a) for a in (spec.get("args") or [])]
            target_arg = [rel_path] if rel_path else []
            argv = [sys.executable, "-m", "pytest", "-q", *target_arg, *extra]
            try:
                proc = subprocess.run(
                    argv,
                    cwd=str(base),
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                )
                passed = proc.returncode == 0
                tail = (proc.stdout or proc.stderr or "").strip().splitlines()
                detail = tail[-1][:200] if tail else f"exit={proc.returncode}"
            except subprocess.TimeoutExpired:
                passed = False
                detail = f"pytest zaman aşımı ({timeout_s}s)"
            results.append(
                {"kind": kind, "target": rel_path or "workspace", "passed": passed, "detail": detail}
            )
            all_ok = all_ok and passed

        else:
            results.append(
                {
                    "kind": kind or "unknown",
                    "target": rel_path,
                    "passed": False,
                    "detail": f"Desteklenmeyen doğrulama türü: {kind!r}",
                }
            )
            all_ok = False

    return all_ok, results
