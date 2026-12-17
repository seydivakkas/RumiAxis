from __future__ import annotations

from .interfaces import Extension, Hook, RunContext, ToolSpec
from .registry import ToolRegistry


class ExtensionManager:
    """Goose eklenti paketi + Pi aşamalı yükleme (progressive disclosure) yöneticisi."""

    def __init__(self, ctx: RunContext, registry: ToolRegistry) -> None:
        self.ctx = ctx
        self.registry = registry
        self._catalog: dict[str, Extension] = {}
        self._active: dict[str, Extension] = {}
        self._active_tool_names: dict[str, list[str]] = {}
        self._active_hooks: dict[str, list[Hook]] = {}

    def register(self, ext: Extension) -> None:
        self._catalog[ext.name] = ext
        if ext.always_active:
            self.activate(ext.name)

    def activate(self, name: str) -> str:
        if name in self._active:
            return f"'{name}' eklentisi zaten aktif."
        ext = self._catalog.get(name)
        if ext is None:
            raise KeyError(f"Bilinmeyen eklenti: {name}")
        tools = ext.tools(self.ctx)
        for spec in tools:
            self.registry.add(spec)
        self._active[name] = ext
        self._active_tool_names[name] = [t.name for t in tools]
        self._active_hooks[name] = list(ext.hooks(self.ctx))
        return f"'{name}' eklentisi etkinleştirildi (araçlar: {self._active_tool_names[name]})."

    def deactivate(self, name: str) -> str:
        if name not in self._active:
            return f"'{name}' eklentisi zaten pasif."
        for tool_name in self._active_tool_names.pop(name, []):
            self.registry.remove(tool_name)
        self._active_hooks.pop(name, None)
        self._active.pop(name, None)
        return f"'{name}' eklentisi devre dışı bırakıldı."

    def active_hooks(self) -> list[Hook]:
        hooks: list[Hook] = []
        for ext_hooks in self._active_hooks.values():
            hooks.extend(ext_hooks)
        return hooks

    def catalog(self) -> dict[str, Extension]:
        return dict(self._catalog)

    def is_active(self, name: str) -> bool:
        return name in self._active

    def active_names(self) -> list[str]:
        return list(self._active.keys())

    def install_loader_tool(self) -> None:
        """Pasif eklenti varsa modele tek bir activate_extension aracı sunar."""
        if not any(name not in self._active for name in self._catalog):
            return

        def activate_extension(name: str) -> str:
            return self.activate(name)

        self.registry.add(
            ToolSpec(
                name="activate_extension",
                description="İhtiyaç duyulan bir eklentiyi ve araçlarını bağlama yükler.",
                parameters={
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Etkinleştirilecek eklenti adı",
                        }
                    },
                    "required": ["name"],
                },
                fn=activate_extension,
                risk="read_only",
            )
        )

    def system_prompt_block(self) -> str:
        parts: list[str] = []
        for ext in self._active.values():
            frag = ext.prompt_fragment().strip()
            if frag:
                parts.append(frag)
        inactive = [e for n, e in self._catalog.items() if n not in self._active]
        if inactive:
            lines = ["İhtiyaç halinde activate_extension ile yüklenebilecek eklentiler:"]
            lines.extend(f"- {e.name}: {e.summary}" for e in inactive)
            parts.append("\n".join(lines))
        return "\n\n".join(parts)
