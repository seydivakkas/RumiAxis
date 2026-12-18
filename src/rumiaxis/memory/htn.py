from __future__ import annotations

from rumiaxis.state.schema import Subtask, TaskState


class HTNPlanner:
    """Faz 41: 8 GB VRAM dostu hafif HTN (Hiyerarşik Görev Ağı) plan yöneticisi.

    Her alt görev isteğe bağlı parent_id (bileşik görev -> alt görev ayrıştırması)
    ve depends_on (sıralama bağımlılıkları) alanları taşır.
    """

    def __init__(self, state: TaskState) -> None:
        self.state = state

    def _next_id(self) -> int:
        return max((t.id for t in self.state.plan), default=0) + 1

    def get(self, subtask_id: int) -> Subtask | None:
        return next((t for t in self.state.plan if t.id == subtask_id), None)

    def add_task(
        self,
        description: str,
        parent_id: int | None = None,
        depends_on: list[int] | None = None,
        profile: str | None = None,
    ) -> Subtask:
        task = Subtask(
            id=self._next_id(),
            description=description,
            parent_id=parent_id,
            depends_on=list(depends_on or []),
            profile=profile,
        )
        self.state.plan.append(task)
        return task

    def decompose(self, parent_id: int, children: list[str], sequential: bool = True) -> list[Subtask]:
        """Bir üst görevi alt görevlere böler; sequential=True ise zincir bağımlılık kurar."""
        if self.get(parent_id) is None:
            raise KeyError(f"Üst görev bulunamadı: {parent_id}")
        created: list[Subtask] = []
        prev_id: int | None = None
        for desc in children:
            deps = [prev_id] if (sequential and prev_id is not None) else []
            child = self.add_task(desc, parent_id=parent_id, depends_on=deps)
            created.append(child)
            prev_id = child.id
        return created

    def children_of(self, subtask_id: int) -> list[Subtask]:
        return [t for t in self.state.plan if t.parent_id == subtask_id]

    def is_leaf(self, subtask_id: int) -> bool:
        return len(self.children_of(subtask_id)) == 0

    def ready_tasks(self) -> list[Subtask]:
        """Çalıştırılmaya hazır yaprak (leaf) alt görevleri döndürür."""
        done_ids = {t.id for t in self.state.plan if t.status == "done"}
        ready: list[Subtask] = []
        for task in self.state.plan:
            if task.status != "open":
                continue
            if not self.is_leaf(task.id):
                continue
            if all(dep in done_ids for dep in task.depends_on):
                ready.append(task)
        return ready

    def mark_done(self, subtask_id: int, result: str = "", ok: bool = True) -> None:
        task = self.get(subtask_id)
        if task is None:
            return
        task.status = "done" if ok else "failed"
        task.result = result[:300]
        self._rollup_parents(task.parent_id)

    def _rollup_parents(self, parent_id: int | None) -> None:
        while parent_id is not None:
            parent = self.get(parent_id)
            if parent is None:
                break
            kids = self.children_of(parent.id)
            if kids and all(k.status == "done" for k in kids):
                parent.status = "done"
                parent.result = f"{len(kids)} alt görev tamamlandı"
            elif any(k.status == "failed" for k in kids):
                parent.status = "failed"
            parent_id = parent.parent_id

    def all_done(self) -> bool:
        return bool(self.state.plan) and all(t.status == "done" for t in self.state.plan)

    def render_tree(self) -> str:
        if not self.state.plan:
            return "(HTN planı boş)"
        lines: list[str] = []

        def _walk(pid: int | None, depth: int) -> None:
            for t in self.state.plan:
                if t.parent_id == pid:
                    indent = "  " * depth
                    dep_str = f" (bağımlı: {t.depends_on})" if t.depends_on else ""
                    lines.append(f"{indent}[{t.status}] {t.id}. {t.description}{dep_str}")
                    _walk(t.id, depth + 1)

        _walk(None, 0)
        return "\n".join(lines)
