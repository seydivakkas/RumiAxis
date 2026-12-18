from __future__ import annotations

from rumiaxis.memory.artifacts import ArtifactRecord, ArtifactStore
from rumiaxis.state.schema import Subtask, TaskState

MAX_RECENT = 3
MAX_RESULT_CHARS = 300


class WorkingMemory:
    """Görev içi plan, doğrulanmış olgular, yapısal artifact referansları ve son çıktılar."""

    def __init__(self, state: TaskState, artifacts: ArtifactStore | None = None) -> None:
        self.state = state
        self.artifacts = artifacts if artifacts is not None else ArtifactStore()

    def store_artifact(
        self,
        path: str,
        content: str,
        kind: str,
        *,
        max_summary_chars: int = 120,
        written: bool = False,
    ) -> ArtifactRecord:
        rec = self.artifacts.put(
            path=path,
            content=content,
            kind=kind,
            max_summary_chars=max_summary_chars,
            written=written,
        )
        self.state.artifacts[rec.artifact_id] = rec.to_meta()
        return rec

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
        if self.state.compacted_summary:
            lines.append("SIKIŞTIRILMIŞ GEÇMİŞ (tamamlanan adımlar):")
            lines.append(f"  {self.state.compacted_summary}")
        if self.state.facts:
            lines.append("OLGULAR:")
            lines.extend(f"  - {f}" for f in self.state.facts)
        if self.state.artifacts:
            lines.append("YAPISAL ARTIFACTLER (kesintisiz tam içerik için read_lines / search_in_file kullan):")
            for art_id, meta in self.state.artifacts.items():
                hint = f", {meta['schema_hint']}" if meta.get("schema_hint") else ""
                lines.append(
                    f"  - {art_id}: {meta.get('path')} ({meta.get('kind')}, "
                    f"{meta.get('total_lines')} satır, {meta.get('total_chars')} krk{hint})"
                )
        if self.state.recent_results:
            lines.append("SON SONUÇLAR:")
            lines.extend(f"  - {r}" for r in self.state.recent_results)
        return "\n".join(lines)
