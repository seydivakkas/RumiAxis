from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .schema import TaskState


class CheckpointStore:
    """SQLite (WAL) tabanlı adım bazlı kontrol noktası deposu."""

    def __init__(self, path: str | Path = "experiments/results/rumiaxis.db") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path))
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS checkpoints(
                task_id TEXT NOT NULL,
                step INTEGER NOT NULL,
                ts REAL NOT NULL,
                state_json TEXT NOT NULL,
                PRIMARY KEY(task_id, step)
            )"""
        )
        self.db.commit()

    def save(self, state: TaskState) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO checkpoints(task_id, step, ts, state_json) VALUES(?,?,?,?)",
            (state.task_id, state.step, time.time(), state.model_dump_json()),
        )
        self.db.commit()

    def load_latest(self, task_id: str) -> TaskState | None:
        row = self.db.execute(
            "SELECT state_json FROM checkpoints WHERE task_id=? ORDER BY step DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        return TaskState.model_validate_json(row[0]) if row else None

    def load_at(self, task_id: str, step: int) -> TaskState | None:
        row = self.db.execute(
            "SELECT state_json FROM checkpoints WHERE task_id=? AND step=?",
            (task_id, step),
        ).fetchone()
        return TaskState.model_validate_json(row[0]) if row else None

    def list_steps(self, task_id: str) -> list[int]:
        rows = self.db.execute(
            "SELECT step FROM checkpoints WHERE task_id=? ORDER BY step",
            (task_id,),
        ).fetchall()
        return [int(r[0]) for r in rows]

    def rollback(self, task_id: str, step: int) -> TaskState | None:
        """Verilen adımdan sonrasını siler ve o adımın durumunu döndürür."""
        self.db.execute(
            "DELETE FROM checkpoints WHERE task_id=? AND step>?",
            (task_id, step),
        )
        self.db.commit()
        return self.load_at(task_id, step)

    def delete(self, task_id: str) -> int:
        """Verilen oturuma ait tüm kontrol noktalarını siler."""
        cur = self.db.execute("DELETE FROM checkpoints WHERE task_id=?", (task_id,))
        self.db.commit()
        return int(cur.rowcount or 0)

    def close(self) -> None:
        self.db.close()
