from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from rumiaxis.extensions.shell_sandbox import redact_sensitive_output

MAX_USER_RULE_CHARS = 240


def sanitize_user_rule(text: str, max_chars: int = MAX_USER_RULE_CHARS) -> str:
    """Ham dosya dökümü ve gizli anahtarları engelleyerek temiz kullanıcı kuralı döndürür."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("Kural metni boş olamaz.")
    non_empty_lines = [ln for ln in raw.splitlines() if ln.strip()]
    if len(non_empty_lines) >= 4:
        raise ValueError(
            "Kullanıcı kuralları kısa tercih satırı olmalıdır; ham dosya içeriği saklanamaz."
        )
    cleaned = " ".join(non_empty_lines).strip()
    if len(cleaned) > max_chars:
        raise ValueError(
            f"Kural metni en fazla {max_chars} karakter olabilir (ham dosya içeriği saklanamaz)."
        )
    redacted, n_sec = redact_sensitive_output(cleaned)
    if n_sec > 0:
        raise ValueError("Kural metni gizli anahtar/parola içeremez.")
    return redacted


class PersistentMemory:
    """Oturumlar arası SQLite FTS5 anahtar kelime belleği (tetikleyicilerle senkron)."""

    def __init__(self, path: str | Path = "experiments/results/rumiaxis.db") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path))
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS memories(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                task_id TEXT NOT NULL,
                ts REAL NOT NULL,
                text TEXT NOT NULL
            )"""
        )
        self.db.execute(
            """CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts
               USING fts5(text, content='memories', content_rowid='id')"""
        )
        self.db.executescript(
            """
            CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                INSERT INTO memories_fts(rowid, text) VALUES (new.id, new.text);
            END;
            CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                INSERT INTO memories_fts(memories_fts, rowid, text) VALUES('delete', old.id, old.text);
            END;
            CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
                INSERT INTO memories_fts(memories_fts, rowid, text) VALUES('delete', old.id, old.text);
                INSERT INTO memories_fts(rowid, text) VALUES (new.id, new.text);
            END;
            """
        )
        self.db.commit()

    def add(self, text: str, kind: str = "fact", task_id: str = "") -> int:
        cur = self.db.execute(
            "INSERT INTO memories(kind, task_id, ts, text) VALUES(?,?,?,?)",
            (kind, task_id, time.time(), text),
        )
        self.db.commit()
        return int(cur.lastrowid)

    def delete(self, memory_id: int) -> None:
        self.db.execute("DELETE FROM memories WHERE id=?", (memory_id,))
        self.db.commit()

    def search(self, query: str, k: int = 3) -> list[str]:
        terms = re.findall(r"\w+", query, flags=re.UNICODE)
        if not terms:
            return []
        match = " OR ".join(f'"{t}"' for t in terms)
        rows = self.db.execute(
            """SELECT m.text
               FROM memories_fts f
               JOIN memories m ON m.id = f.rowid
               WHERE memories_fts MATCH ?
               ORDER BY rank
               LIMIT ?""",
            (match, k),
        ).fetchall()
        return [r[0] for r in rows]

    def recent(self, k: int = 20) -> list[tuple[str, str]]:
        rows = self.db.execute(
            "SELECT kind, text FROM memories ORDER BY id DESC LIMIT ?",
            (k,),
        ).fetchall()
        return [(str(r[0]), str(r[1])) for r in rows]

    def list_rules(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT id, text, ts FROM memories WHERE kind='user_rule' ORDER BY id ASC LIMIT ?",
            (limit,),
        ).fetchall()
        return [{"id": int(r[0]), "text": str(r[1]), "ts": float(r[2])} for r in rows]

    def add_rule(self, text: str) -> dict[str, Any]:
        clean = sanitize_user_rule(text)
        ts = time.time()
        cur = self.db.execute(
            "INSERT INTO memories(kind, task_id, ts, text) VALUES('user_rule', '', ?, ?)",
            (ts, clean),
        )
        self.db.commit()
        return {"id": int(cur.lastrowid), "text": clean, "ts": ts}

    def update_rule(self, rule_id: int, text: str) -> dict[str, Any] | None:
        clean = sanitize_user_rule(text)
        ts = time.time()
        cur = self.db.execute(
            "UPDATE memories SET text=?, ts=? WHERE id=? AND kind='user_rule'",
            (clean, ts, int(rule_id)),
        )
        self.db.commit()
        if cur.rowcount == 0:
            return None
        return {"id": int(rule_id), "text": clean, "ts": ts}

    def delete_rule(self, rule_id: int) -> bool:
        cur = self.db.execute(
            "DELETE FROM memories WHERE id=? AND kind='user_rule'",
            (int(rule_id),),
        )
        self.db.commit()
        return cur.rowcount > 0

    def close(self) -> None:
        self.db.close()
