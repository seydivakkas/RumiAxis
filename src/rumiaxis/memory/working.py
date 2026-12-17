from __future__ import annotations

from rumiaxis.state.schema import Subtask, TaskState

MAX_RECENT = 3
MAX_RESULT_CHARS = 300


class WorkingMemory:
    """Görev içi plan, doğrulanmış olgular ve son araç çıktıları."""

    def __init__(self, state: TaskState) -> None:
        self.state = state

    def set_plan(self, descriptions: list[str]) -> str:
        self.state.plan = [
            Subtask(id=i + 1, description=str(d)) for i, d in enumerate(descriptions)
        ]
        return f"{len(self.state.plan)} alt görevli plan kaydedildi"

    def complete(self, subtask_id: int, result: str = "", ok: bool = True) -> str:
        for item in self.state.plan:
            if item.id == subtask_id:
                item.status = "done" if ok else "failed"
                item.result = result[:MAX_RESULT_CHARS]
                return f"alt görev {subtask_id} -> {item.status}"
        return f"alt görev {subtask_id} bulunamadı"

    def add_fact(self, fact: str) -> None:
        if fact and fact not in self.state.facts:
            self.state.facts.append(fact)

    def push_result(self, name: str, text: str) -> None:
        self.state.recent_results.append(f"{name}: {text[:MAX_RESULT_CHARS]}")
        self.state.recent_results = self.state.recent_results[-MAX_RECENT:]

    def render(self) -> str:
        lines = [f"HEDEF: {self.state.goal}", f"ADIM: {self.state.step}", "PLAN:"]
        if self.state.plan:
            lines.extend(
                f"  [{t.status}] {t.id}. {t.description}" for t in self.state.plan
            )
        else:
            lines.append("  (plan yok)")
        if self.state.facts:
            lines.append("OLGULAR:")
            lines.extend(f"  - {f}" for f in self.state.facts)
        if self.state.recent_results:
            lines.append("SON SONUÇLAR:")
            lines.extend(f"  - {r}" for r in self.state.recent_results)
        return "\n".join(lines)
