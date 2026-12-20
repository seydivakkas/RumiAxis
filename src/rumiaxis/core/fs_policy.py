from __future__ import annotations

import fnmatch
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal

MountMode = Literal["ro", "rw"]
FsAction = Literal["read", "write", "list", "delete"]

# Varsayılan hassas dosya adları / kalıpları (küçük harf karşılaştırılır)
DEFAULT_SENSITIVE_FILE_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.kdbx",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "id_ecdsa",
    "id_dsa",
    "authorized_keys",
    "known_hosts",
    "credentials.json",
    "secrets.json",
    "client_secret*.json",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "kubeconfig",
    "login.keychain-db",
    "login data",
    "web data",
    "local state",
    "cookies",
    "cookies.sqlite",
    "key4.db",
    "logins.json",
    "cert9.db",
)

# Varsayılan hassas dizin parçaları (yol bileşeni bazında)
DEFAULT_SENSITIVE_DIR_SEGMENTS: tuple[str, ...] = (
    ".agent_trash",
    ".ssh",
    ".gnupg",
    ".aws",
    ".azure",
    ".kube",
    ".docker",
    ".password-store",
    "keychains",
    "keyrings",
)

# Çoklu segmentli hassas yol imzaları (tarayıcı profilleri, OS kimlik kasaları)
DEFAULT_SENSITIVE_PATH_SEQUENCES: tuple[tuple[str, ...], ...] = (
    ("google", "chrome", "user data"),
    ("microsoft", "edge", "user data"),
    ("bravesoftware", "brave-browser", "user data"),
    ("mozilla", "firefox", "profiles"),
    ("appdata", "local", "microsoft", "credentials"),
    ("appdata", "roaming", "microsoft", "protect"),
    ("appdata", "roaming", "microsoft", "vault"),
    ("library", "keychains"),
)


def hash_path(raw_path: str) -> str:
    """Ham dosya yolunu veya içeriğini telemetriye sızdırmadan kısa özet üretir."""
    normalized = (raw_path or "").strip().replace("\\", "/")
    return hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()[:12]


@dataclass(frozen=True)
class MountSpec:
    name: str
    root: Path
    mode: MountMode = "ro"

    @classmethod
    def create(cls, name: str, path: str | Path, mode: MountMode = "ro") -> "MountSpec":
        clean_name = name.strip().lower()
        if not clean_name or not re.fullmatch(r"[a-z0-9_-]+", clean_name):
            raise ValueError(f"Geçersiz mount adı: {name!r}")
        if mode not in ("ro", "rw"):
            raise ValueError(f"Geçersiz mount modu: {mode!r} ('ro' veya 'rw' olmalı)")
        resolved = Path(path).expanduser().resolve()
        return cls(name=clean_name, root=resolved, mode=mode)


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    resolved_path: Path | None
    mount: str
    mode: str
    action: FsAction
    reason: str
    path_hash: str
    message: str


def _path_parts_lower(raw_or_path: str | Path) -> list[str]:
    text = str(raw_or_path).replace("\\", "/")
    return [part.lower() for part in text.split("/") if part and part != "."]


def _contains_sequence(parts: list[str], seq: tuple[str, ...]) -> bool:
    n = len(seq)
    if n == 0 or len(parts) < n:
        return False
    for i in range(len(parts) - n + 1):
        if tuple(parts[i : i + n]) == seq:
            return True
    return False


class FilesystemPolicy:
    """Kapsamlı kök izin listesi, salt-okunur mount, traversal/symlink ve hassas dosya duvarı."""

    def __init__(
        self,
        workspace: Path,
        mounts: list[MountSpec] | None = None,
        *,
        block_sensitive: bool = True,
        extra_blocked_patterns: list[str] | None = None,
        on_decision: Callable[[PolicyDecision, str], None] | None = None,
    ) -> None:
        self.workspace_root = Path(workspace).expanduser().resolve()
        self.block_sensitive = block_sensitive
        self.extra_blocked_patterns = tuple(
            p.strip().lower() for p in (extra_blocked_patterns or []) if p and p.strip()
        )
        self.on_decision = on_decision

        all_mounts: list[MountSpec] = [
            MountSpec(name="workspace", root=self.workspace_root, mode="rw")
        ]
        seen_names = {"workspace"}
        for m in mounts or []:
            if m.name in seen_names:
                continue
            all_mounts.append(m)
            seen_names.add(m.name)
        self._mounts = all_mounts
        self._mounts_by_name: dict[str, MountSpec] = {m.name: m for m in all_mounts}

    @classmethod
    def for_workspace(cls, workspace: Path) -> "FilesystemPolicy":
        return cls(workspace=workspace)

    @classmethod
    def from_config(
        cls,
        workspace: Path,
        fs_cfg: dict[str, Any] | None = None,
        *,
        on_decision: Callable[[PolicyDecision, str], None] | None = None,
    ) -> "FilesystemPolicy":
        cfg = fs_cfg or {}
        mounts: list[MountSpec] = []
        for entry in cfg.get("mounts") or []:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name", "")).strip()
            raw_path = str(entry.get("path", "")).strip()
            mode = str(entry.get("mode", "ro")).strip().lower()
            if name and raw_path:
                mounts.append(
                    MountSpec.create(
                        name=name,
                        path=raw_path,
                        mode="rw" if mode == "rw" else "ro",
                    )
                )
        return cls(
            workspace=workspace,
            mounts=mounts,
            block_sensitive=bool(cfg.get("block_sensitive", True)),
            extra_blocked_patterns=list(cfg.get("extra_blocked_patterns") or []),
            on_decision=on_decision,
        )

    @property
    def mounts(self) -> tuple[MountSpec, ...]:
        return tuple(self._mounts)

    def describe_mounts(self) -> str:
        items = [f"{m.name} ({m.mode})" for m in self._mounts]
        return ", ".join(items)

    def is_sensitive_path(self, raw_path: str, resolved: Path | None = None) -> str | None:
        """Hassas dosya/dizin eşleşirse kural adını, aksi halde None döndürür."""
        if not self.block_sensitive:
            return None

        candidates = [_path_parts_lower(raw_path)]
        if resolved is not None:
            candidates.append(_path_parts_lower(resolved))

        for parts in candidates:
            if not parts:
                continue
            for seg in parts:
                if seg in DEFAULT_SENSITIVE_DIR_SEGMENTS:
                    return f"sensitive_dir:{seg}"
            for seq in DEFAULT_SENSITIVE_PATH_SEQUENCES:
                if _contains_sequence(parts, seq):
                    return f"sensitive_profile:{'/'.join(seq)}"
            basename = parts[-1]
            for pat in DEFAULT_SENSITIVE_FILE_PATTERNS + self.extra_blocked_patterns:
                if fnmatch.fnmatch(basename, pat):
                    return f"sensitive_file:{pat}"
            for seg in parts[:-1]:
                for pat in self.extra_blocked_patterns:
                    if fnmatch.fnmatch(seg, pat):
                        return f"sensitive_pattern:{pat}"
        return None

    @staticmethod
    def _is_within(path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    def _find_mount_for_absolute(self, abs_path: Path) -> MountSpec | None:
        # En derin (en spesifik) kök eşleşmesini seç
        matches = [m for m in self._mounts if self._is_within(abs_path, m.root)]
        if not matches:
            return None
        matches.sort(key=lambda m: len(m.root.parts), reverse=True)
        return matches[0]

    def _split_mount_ref(self, raw_path: str) -> tuple[MountSpec | None, str | None, bool]:
        """Kullanıcı yolunu (mount, alt_yol, is_absolute) üçlüsüne ayırır."""
        cleaned = (raw_path or "").strip()
        if cleaned in ("", "."):
            return self._mounts_by_name["workspace"], "", False

        # @mount veya @mount/alt/yol sözdizimi
        if cleaned.startswith("@"):
            norm = cleaned[1:].replace("\\", "/")
            if "/" in norm:
                m_name, rest = norm.split("/", 1)
            else:
                m_name, rest = norm, ""
            mount = self._mounts_by_name.get(m_name.lower())
            return mount, rest, False

        # mount:alt/yol sözdizimi (Windows sürücü harfi C:\ ile karışmaması için len > 1)
        if ":" in cleaned:
            prefix, rest = cleaned.split(":", 1)
            if len(prefix) > 1 and prefix.lower() in self._mounts_by_name:
                return self._mounts_by_name[prefix.lower()], rest.lstrip("/\\"), False

        # Mutlak yol veya ~ ile başlayan yol
        expanded = os.path.expanduser(cleaned)
        if Path(expanded).is_absolute():
            return None, expanded, True

        # Varsayılan: workspace göreli yolu
        # 4B/8B modeller bazen "workspace/foo.txt" önekini tekrarlar; aktif kök zaten
        # "workspace" ise ve içinde gerçek bir "workspace/" alt klasörü yoksa tekilleştir.
        ws_mount = self._mounts_by_name["workspace"]
        norm_rel = cleaned.replace("\\", "/")
        if (
            (norm_rel == "workspace" or norm_rel.startswith("workspace/"))
            and ws_mount.root.name.lower() == "workspace"
            and not (ws_mount.root / "workspace").exists()
        ):
            return ws_mount, norm_rel[len("workspace") :].lstrip("/"), False
        return ws_mount, cleaned, False

    @staticmethod
    def _has_traversal_segment(raw_subpath: str) -> bool:
        parts = [p for p in raw_subpath.replace("\\", "/").split("/") if p]
        return any(p == ".." for p in parts)

    def _check_symlink_escape(self, mount_root: Path, candidate: Path) -> bool:
        """Mount kökünden hedefe kadar herhangi bir symlink mount dışına çıkıyorsa True döndürür."""
        try:
            rel_parts = candidate.relative_to(mount_root).parts
        except ValueError:
            return True

        cur = mount_root
        for part in rel_parts:
            cur = cur / part
            try:
                if cur.is_symlink():
                    real_target = cur.resolve(strict=False)
                    if not self._is_within(real_target, mount_root):
                        return True
            except OSError:
                return True
        return False

    def evaluate(
        self,
        raw_path: str,
        *,
        action: FsAction = "read",
    ) -> PolicyDecision:
        p_hash = hash_path(raw_path)
        cleaned = (raw_path or "").strip()

        if "\x00" in cleaned:
            return PolicyDecision(
                allowed=False,
                resolved_path=None,
                mount="outside",
                mode="none",
                action=action,
                reason="invalid_path",
                path_hash=p_hash,
                message="Geçersiz dosya yolu (null bayt yasak).",
            )

        # Ham yolda açık traversal (..) kontrolü — mutlak yollarda bile reddet
        if self._has_traversal_segment(cleaned):
            return PolicyDecision(
                allowed=False,
                resolved_path=None,
                mount="outside",
                mode="none",
                action=action,
                reason="path_traversal",
                path_hash=p_hash,
                message="Path traversal ('..') ile workspace/izinli kök dışına erişim yasak.",
            )

        # Ham yolda hassas dosya/dizin ön kontrolü
        sens_raw = self.is_sensitive_path(cleaned)
        if sens_raw is not None:
            return PolicyDecision(
                allowed=False,
                resolved_path=None,
                mount="outside",
                mode="none",
                action=action,
                reason="sensitive_path",
                path_hash=p_hash,
                message=f"Hassas dosya/dizin erişimi engellendi ({sens_raw}).",
            )

        mount, sub_or_abs, is_abs = self._split_mount_ref(cleaned)

        if is_abs:
            assert sub_or_abs is not None
            raw_abs = Path(sub_or_abs)
            # Önce lexical (symlink çözmeden) olarak hangi mount'a düştüğüne bak
            lexical_abs = Path(os.path.abspath(str(raw_abs)))
            mount = self._find_mount_for_absolute(lexical_abs)
            if mount is None:
                return PolicyDecision(
                    allowed=False,
                    resolved_path=None,
                    mount="outside",
                    mode="none",
                    action=action,
                    reason="outside_allowed_roots",
                    path_hash=p_hash,
                    message="İzinli kök klasörler dışına erişim yasak.",
                )
            candidate = lexical_abs
        else:
            if mount is None:
                return PolicyDecision(
                    allowed=False,
                    resolved_path=None,
                    mount="outside",
                    mode="none",
                    action=action,
                    reason="outside_allowed_roots",
                    path_hash=p_hash,
                    message="Bilinmeyen veya izin verilmeyen mount kökü yasak.",
                )
            sub = (sub_or_abs or "").lstrip("/\\")
            candidate = mount.root / sub if sub else mount.root

        # Workspace kökünü yazma/okuma için hazırla (diğer mountlar zaten mevcut olmalı)
        if mount.name == "workspace":
            mount.root.mkdir(parents=True, exist_ok=True)

        # Symlink kaçış kontrolü (tüm ara bileşenler + hedef)
        if self._check_symlink_escape(mount.root, candidate):
            return PolicyDecision(
                allowed=False,
                resolved_path=None,
                mount=mount.name,
                mode=mount.mode,
                action=action,
                reason="symlink_escape",
                path_hash=p_hash,
                message=f"Symlink kaçışı engellendi: hedef '{mount.name}' kökü dışına çıkamaz (yasak).",
            )

        resolved = candidate.resolve(strict=False)
        if not self._is_within(resolved, mount.root):
            return PolicyDecision(
                allowed=False,
                resolved_path=None,
                mount=mount.name,
                mode=mount.mode,
                action=action,
                reason="outside_allowed_roots",
                path_hash=p_hash,
                message=f"'{mount.name}' izinli kökü dışına erişim yasak.",
            )

        # Çözümlenmiş gerçek yolda hassas dosya/dizin son kontrolü
        sens_resolved = self.is_sensitive_path(cleaned, resolved)
        if sens_resolved is not None:
            return PolicyDecision(
                allowed=False,
                resolved_path=None,
                mount=mount.name,
                mode=mount.mode,
                action=action,
                reason="sensitive_path",
                path_hash=p_hash,
                message=f"Hassas dosya/dizin erişimi engellendi ({sens_resolved}).",
            )

        # Yazma / silme işlemleri salt-okunur mountlarda yasak
        if action in ("write", "delete") and mount.mode != "rw":
            return PolicyDecision(
                allowed=False,
                resolved_path=None,
                mount=mount.name,
                mode=mount.mode,
                action=action,
                reason="read_only_mount",
                path_hash=p_hash,
                message=f"'{mount.name}' kökü salt okunur (ro); {action} işlemi yasak.",
            )

        return PolicyDecision(
            allowed=True,
            resolved_path=resolved,
            mount=mount.name,
            mode=mount.mode,
            action=action,
            reason="ok",
            path_hash=p_hash,
            message="ok",
        )

    def authorize(
        self,
        raw_path: str,
        *,
        action: FsAction = "read",
        tool: str = "fs",
        ctx: Any | None = None,
        tracer: Any | None = None,
    ) -> Path:
        decision = self.evaluate(raw_path, action=action)

        eff_tracer = tracer
        step = 0
        if ctx is not None:
            step = int(getattr(ctx, "step", 0) or 0)
            if eff_tracer is None:
                meta = getattr(ctx, "metadata", None)
                if isinstance(meta, dict):
                    eff_tracer = meta.get("tracer")

        if eff_tracer is not None:
            log_fn = getattr(eff_tracer, "log_path_policy_decision", None)
            if callable(log_fn):
                log_fn(
                    step=step,
                    tool=tool,
                    action=decision.action,
                    decision="allow" if decision.allowed else "deny",
                    mount=decision.mount,
                    mode=decision.mode,
                    reason=decision.reason,
                    path_hash=decision.path_hash,
                )
            else:
                log_generic = getattr(eff_tracer, "log", None)
                if callable(log_generic):
                    log_generic(
                        "path_policy_decision",
                        step=step,
                        tool=tool,
                        action=decision.action,
                        decision="allow" if decision.allowed else "deny",
                        mount=decision.mount,
                        mode=decision.mode,
                        reason=decision.reason,
                        path_hash=decision.path_hash,
                    )

        if self.on_decision is not None:
            self.on_decision(decision, tool)

        if not decision.allowed or decision.resolved_path is None:
            raise PermissionError(decision.message)
        return decision.resolved_path
