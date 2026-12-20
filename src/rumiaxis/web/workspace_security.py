from __future__ import annotations

from pathlib import Path
from typing import Any

from rumiaxis.core.fs_policy import FilesystemPolicy

_BLOCKED_SYSTEM_DIRS = frozenset(
    {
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
)


def workspace_display_label(root: Path, workspace_dir: Path) -> str:
    cur = workspace_dir.resolve()
    base_root = root.resolve()
    try:
        rel = cur.relative_to(base_root).as_posix()
        return f"./{rel}" if rel and rel != "." else "."
    except ValueError:
        pass
    home = Path.home().resolve()
    try:
        rel_home = cur.relative_to(home).as_posix()
        return f"~/{rel_home}" if rel_home else "~"
    except ValueError:
        return str(cur)


def validate_workspace_candidate(
    root: Path,
    cfg: dict[str, Any],
    raw_path: str,
    *,
    allow_create: bool = True,
) -> Path:
    """Seçilen workspace klasörünü path traversal, sistem kökleri ve hassas yol kurallarına göre doğrular."""
    cleaned = (raw_path or "").strip()
    if not cleaned:
        raise ValueError("Workspace klasör yolu boş olamaz")

    norm_parts = [p for p in cleaned.replace("\\", "/").split("/") if p]
    if ".." in norm_parts:
        raise PermissionError("Path traversal ('..') içeren workspace yolu reddedildi.")

    p = Path(cleaned).expanduser()
    base_root = root.resolve()
    if not p.is_absolute():
        candidate = (base_root / p).resolve()
        if base_root not in candidate.parents and candidate != base_root:
            raise PermissionError("Göreli workspace yolu proje kökü dışına çıkamaz.")
    else:
        candidate = p.resolve()

    if candidate == candidate.parent:
        raise PermissionError("Sistem kök dizini workspace olarak seçilemez.")

    lower_parts = [part.lower() for part in candidate.parts]
    for seg in lower_parts[1:3]:
        if seg in _BLOCKED_SYSTEM_DIRS:
            raise PermissionError(f"Sistem dizini workspace olarak seçilemez: {seg}")

    probe_policy = FilesystemPolicy.from_config(base_root, cfg.get("filesystem"))
    sens = probe_policy.is_sensitive_path(cleaned, candidate)
    if sens is not None:
        raise PermissionError(f"Hassas dizin workspace olarak seçilemez ({sens}).")

    if not candidate.exists():
        creatable = {
            (base_root / "workspace").resolve(),
            (base_root / "demo_workspace").resolve(),
        }
        if allow_create and candidate in creatable:
            candidate.mkdir(parents=True, exist_ok=True)
        else:
            raise ValueError(f"Seçilen klasör mevcut değil: {cleaned}")
    if not candidate.is_dir():
        raise ValueError(f"Seçilen yol bir klasör değil: {cleaned}")
    return candidate


def safe_workspace_file(workspace_dir: Path, rel: str) -> Path | None:
    base = workspace_dir.resolve()
    try:
        full = (base / rel).resolve()
    except Exception:
        return None
    if base not in full.parents or not full.is_file():
        return None
    return full


def list_workspace_files(workspace_dir: Path, limit: int = 300) -> list[str]:
    base = workspace_dir.resolve()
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


def save_uploaded_file(workspace_dir: Path, filename: str, content: bytes) -> str:
    raw_name = Path(filename or "upload.txt").name.strip()
    safe_name = "".join(
        ch for ch in raw_name if ch not in '<>:"/\\|?*\x00'
    ).strip(". ")
    if not safe_name:
        raise ValueError("Geçersiz dosya adı")
    base = workspace_dir.resolve()
    base.mkdir(parents=True, exist_ok=True)
    target = (base / safe_name).resolve()
    if base not in target.parents:
        raise ValueError("Geçersiz dosya yolu")
    target.write_bytes(content)
    return target.relative_to(base).as_posix()


def build_workspace_info(
    root: Path,
    cfg: dict[str, Any],
    active_workspace: Path,
    *,
    is_busy: bool,
    docker_image: str | None,
    session_id: str | None = None,
) -> dict[str, Any]:
    presets: list[dict[str, str]] = []
    seen: set[str] = set()
    base_root = root.resolve()

    def _add_preset(label: str, path: Path, kind: str) -> None:
        key = str(path.resolve()).lower()
        if key in seen:
            return
        seen.add(key)
        presets.append({"label": label, "path": str(path.resolve()), "kind": kind})

    _add_preset("./workspace", base_root / "workspace", "local")
    demo_dir = base_root / "demo_workspace"
    if demo_dir.is_dir():
        _add_preset("./demo_workspace", demo_dir, "demo")

    desktop = Path.home() / "Desktop"
    if desktop.is_dir():
        probe_policy = FilesystemPolicy.from_config(base_root, cfg.get("filesystem"))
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

    fs_cfg = cfg.get("filesystem") or {}
    return {
        "session_id": session_id,
        "path": str(active_workspace.resolve()),
        "label": workspace_display_label(base_root, active_workspace),
        "presets": presets,
        "files_count": len(list_workspace_files(active_workspace)),
        "is_busy": is_busy,
        "docker_image": docker_image,
        "mounts": [
            {"name": m.get("name"), "path": m.get("path"), "mode": m.get("mode", "ro")}
            for m in (fs_cfg.get("mounts") or [])
            if isinstance(m, dict)
        ],
    }
