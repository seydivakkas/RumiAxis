from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Episode:
    id: int
    task_id: str
    goal: str
    outcome: str
    steps: int
    lesson: str
    ts: float


class EpisodicMemory:
    """Faz 41 (3. Bellek Katmanı): Tamamlanan/başarısız görev deneyimlerini SQLite FTS5 ile saklar."""

    def __init__(self, path: str | Path = "experiments/results/rumiaxis.db") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path))
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS episodes(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                goal TEXT NOT NULL,
                outcome TEXT NOT NULL,
                steps INTEGER NOT NULL,
                lesson TEXT NOT NULL,
                ts REAL NOT NULL
            )"""
        )
        self.db.execute(
            """CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts
               USING fts5(goal, lesson, content='episodes', content_rowid='id')"""
        )
        self.db.executescript(
            """
            CREATE TRIGGER IF NOT EXISTS episodes_ai AFTER INSERT ON episodes BEGIN
                INSERT INTO episodes_fts(rowid, goal, lesson) VALUES (new.id, new.goal, new.lesson);
            END;
            CREATE TRIGGER IF NOT EXISTS episodes_ad AFTER DELETE ON episodes BEGIN
                INSERT INTO episodes_fts(episodes_fts, rowid, goal, lesson)
                VALUES('delete', old.id, old.goal, old.lesson);
            END;
            """
        )
        self.db.commit()

    def record(self, task_id: str, goal: str, outcome: str, steps: int, lesson: str) -> int:
        cur = self.db.execute(
            "INSERT INTO episodes(task_id, goal, outcome, steps, lesson, ts) VALUES(?,?,?,?,?,?)",
            (task_id, goal, outcome, steps, lesson, time.time()),
        )
        self.db.commit()
        return int(cur.lastrowid)

    def recall_similar(self, query: str, k: int = 3) -> list[Episode]:
        terms = re.findall(r"\w+", query, flags=re.UNICODE)
        if not terms:
            return []
        match = " OR ".join(f'"{t}"' for t in terms)
        rows = self.db.execute(
            """SELECT e.id, e.task_id, e.goal, e.outcome, e.steps, e.lesson, e.ts
               FROM episodes_fts f
               JOIN episodes e ON e.id = f.rowid
               WHERE episodes_fts MATCH ?
               ORDER BY rank
               LIMIT ?""",
            (match, k),
        ).fetchall()
        return [Episode(*r) for r in rows]

    def recent(self, k: int = 5) -> list[Episode]:
        rows = self.db.execute(
            """SELECT id, task_id, goal, outcome, steps, lesson, ts
               FROM episodes ORDER BY id DESC LIMIT ?""",
            (k,),
        ).fetchall()
        return [Episode(*r) for r in rows]

    def close(self) -> None:
        self.db.close()
