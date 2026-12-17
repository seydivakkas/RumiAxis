from __future__ import annotations

from rumiaxis.core.interfaces import Hook, RunContext, ToolSpec
from rumiaxis.memory.persistent import PersistentMemory
from rumiaxis.memory.working import WorkingMemory


class MemoryExtension:
    """Planlama (working memory) ve oturumlar arası FTS5 bellek araçları eklentisi."""

    name = "memory_fts"
    summary = "Görev planı oluşturma, alt görev tamamlama ve kalıcı bellek (remember/recall)."
    always_active = True

    def __init__(
        self,
        wm: WorkingMemory,
        pm: PersistentMemory,
        always_active: bool = True,
    ) -> None:
        self.wm = wm
        self.pm = pm
        self.always_active = always_active

    def tools(self, ctx: RunContext) -> list[ToolSpec]:
        task_id = ctx.run_id

        def set_plan(subtasks: list[str]) -> str:
            return self.wm.set_plan(subtasks)

        def complete_subtask(
            subtask_id: int, result: str = "", ok: bool = True
        ) -> str:
            return self.wm.complete(subtask_id, result=result, ok=ok)

        def remember(text: str) -> str:
            mid = self.pm.add(text, kind="fact", task_id=task_id)
            return f"hafıza id={mid}"

        def recall(query: str) -> list[str] | str:
            hits = self.pm.search(query)
            return hits if hits else "sonuç yok"

        return [
            ToolSpec(
                name="set_plan",
                description="Görev planını kaydet. Alt görev açıklamalarının listesini ver.",
                parameters={
                    "properties": {
                        "subtasks": {
                            "type": "array",
                            "items": {"type": "string"},
                        }
                    },
                    "required": ["subtasks"],
                },
                fn=set_plan,
                risk="read_only",
            ),
            ToolSpec(
                name="complete_subtask",
                description="Bir alt görevi tamamlandı veya başarısız olarak işaretle.",
                parameters={
                    "properties": {
                        "subtask_id": {"type": "integer"},
                        "result": {"type": "string"},
                        "ok": {"type": "boolean"},
                    },
                    "required": ["subtask_id"],
                },
                fn=complete_subtask,
                risk="read_only",
            ),
            ToolSpec(
                name="remember",
                description="Sonraki görevlerde de işe yarayacak kalıcı bilgi kaydet.",
                parameters={
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
                fn=remember,
                risk="workspace_write",
            ),
            ToolSpec(
                name="recall",
                description="Kalıcı bellekte anahtar kelimeyle ara.",
                parameters={
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
                fn=recall,
                risk="read_only",
            ),
        ]

    def hooks(self, ctx: RunContext) -> list[Hook]:
        return []

    def prompt_fragment(self) -> str:
        return (
            "Önce set_plan ile kısa bir plan oluştur, her alt görevi bitirince "
            "complete_subtask çağır. Önceki deneyim gerekirse recall, kalıcı "
            "değerli bilgileri kaydetmek için remember kullan."
        )
