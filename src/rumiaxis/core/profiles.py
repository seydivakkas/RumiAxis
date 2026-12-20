from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from rumiaxis.core.registry import ToolRegistry


@dataclass(frozen=True)
class CapabilityProfile:
    """Görev türüne göre yalnızca gerekli araçları açan yetenek profili."""

    name: str
    description: str
    allowed_tools: frozenset[str]  # Boş küme = kısıtlama yok (tam/geriye dönük uyumlu)
    default_extensions: tuple[str, ...]
    prompt_hint: str
    allow_destructive: bool = False

    def allows_tool(self, tool_name: str) -> bool:
        if not self.allowed_tools:
            return True
        return tool_name in self.allowed_tools

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "allowed_tools": sorted(self.allowed_tools),
            "default_extensions": list(self.default_extensions),
            "allow_destructive": self.allow_destructive,
        }


BUILTIN_PROFILES: dict[str, CapabilityProfile] = {
    "research-readonly": CapabilityProfile(
        name="research-readonly",
        description="Yalnızca salt okunur inceleme, arama ve hesaplama; yazma, silme ve kabuk kapalı.",
        allowed_tools=frozenset(
            {
                "read_file",
                "read_lines",
                "search_in_file",
                "list_files",
                "list_dir",
                "search_files",
                "calculator",
                "recall",
                "web_search",
                "wiki_summary",
            }
        ),
        default_extensions=("fs_core", "memory_fts"),
        prompt_hint=(
            "Aktif profil: research-readonly. Yalnızca salt okunur inceleme araçları açıktır; "
            "dosya değiştirme veya komut çalıştırma yetkisi yoktur."
        ),
        allow_destructive=False,
    ),
    "file-organizer": CapabilityProfile(
        name="file-organizer",
        description="Dosya inceleme, bağlam kontrollü yama (apply_patch), düzenleme, soft-delete ve geri alma; kabuk kapalı.",
        allowed_tools=frozenset(
            {
                "read_file",
                "read_lines",
                "search_in_file",
                "list_files",
                "list_dir",
                "search_files",
                "calculator",
                "apply_patch",
                "write_file",
                "delete_file",
                "undo_last_run",
            }
        ),
        default_extensions=("fs_core",),
        prompt_hint=(
            "Aktif profil: file-organizer. Mevcut dosyalarda küçük değişiklikler için "
            "write_file yerine apply_patch (hash ve bağlam kontrollü) tercih et; silme işlemleri insan onayı gerektirir."
        ),
        allow_destructive=True,
    ),
    "sandbox-coder": CapabilityProfile(
        name="sandbox-coder",
        description="Kod geliştirme ve test: yama düzenleme (apply_patch), yazma, geri alma ve izole shell_sandbox; kalıcı/yıkıcı silme kapalı.",
        allowed_tools=frozenset(
            {
                "read_file",
                "read_lines",
                "search_in_file",
                "list_files",
                "list_dir",
                "search_files",
                "calculator",
                "apply_patch",
                "write_file",
                "undo_last_run",
                "run_shell",
                "recall",
                "remember",
                "set_plan",
                "complete_subtask",
                "activate_extension",
            }
        ),
        default_extensions=("fs_core", "memory_fts", "shell_sandbox"),
        prompt_hint=(
            "Aktif profil: sandbox-coder. Kod değişikliklerinde tam üzerine yazma yerine "
            "apply_patch kullan ve testleri izole run_shell ile doğrula."
        ),
        allow_destructive=False,
    ),
    "full": CapabilityProfile(
        name="full",
        description="Tüm kayıtlı eklenti ve araçlara açık tam geliştirici profili (varsayılan).",
        allowed_tools=frozenset(),
        default_extensions=("fs_core", "memory_fts"),
        prompt_hint=(
            "Mevcut dosyalarda hedefli değişiklik için write_file yerine apply_patch tercih et."
        ),
        allow_destructive=True,
    ),
}


def get_profile(name: str | None) -> CapabilityProfile:
    key = (name or "full").strip().lower()
    if key not in BUILTIN_PROFILES:
        valid = ", ".join(sorted(BUILTIN_PROFILES.keys()))
        raise KeyError(f"Bilinmeyen yetenek profili: {name!r} (geçerli: {valid})")
    return BUILTIN_PROFILES[key]


def list_profiles() -> list[dict[str, Any]]:
    return [p.to_dict() for p in BUILTIN_PROFILES.values()]


def apply_profile_to_registry(
    registry: ToolRegistry, profile: CapabilityProfile
) -> list[str]:
    """Profilin izin vermediği araçları kayıt defterinden çıkarır."""
    if not profile.allowed_tools:
        return registry.names()
    for name in list(registry.names()):
        if not profile.allows_tool(name):
            registry.remove(name)
    return registry.names()


def estimate_schema_tokens(registry: ToolRegistry) -> int:
    """Kayıtlı araç şemalarının yaklaşık token yükünü (karakter / 4) hesaplar."""
    raw = json.dumps(registry.schemas(), ensure_ascii=False)
    return max(1, len(raw) // 4) if raw else 0
