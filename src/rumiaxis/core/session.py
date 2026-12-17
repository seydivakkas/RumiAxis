from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from .interfaces import NodeKind, SessionNode


class SessionTree:
    """Pi esinli ağaç yapılı (id + parent_id) oturum günlüğü.

    Rollback sırasında başarısız dal silinmez; yeni bir dal açılarak
    hata taksonomisi analizi için tüm geçmiş korunur.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.nodes: dict[str, SessionNode] = {}
        self.head_id: str | None = None
        if self.path and self.path.exists():
            self._load()

    def _load(self) -> None:
        assert self.path is not None
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            raw = json.loads(line)
            node = SessionNode(
                node_id=raw["node_id"],
                parent_id=raw.get("parent_id"),
                kind=raw["kind"],
                payload=raw["payload"],
                ts=raw["ts"],
                meta=raw.get("meta", {}),
            )
            self.nodes[node.node_id] = node
            self.head_id = node.node_id

    def append(
        self,
        kind: NodeKind,
        payload: dict[str, Any],
        meta: dict[str, Any] | None = None,
        parent_id: str | None = None,
    ) -> SessionNode:
        pid = self.head_id if parent_id is None else parent_id
        node = SessionNode(
            node_id=uuid.uuid4().hex[:8],
            parent_id=pid,
            kind=kind,
            payload=payload,
            ts=time.time(),
            meta=meta or {},
        )
        self.nodes[node.node_id] = node
        self.head_id = node.node_id
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "node_id": node.node_id,
                            "parent_id": node.parent_id,
                            "kind": node.kind,
                            "payload": node.payload,
                            "ts": node.ts,
                            "meta": node.meta,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        return node

    def checkout(self, node_id: str, branch_summary: str | None = None) -> SessionNode:
        """Aktif dalı belirtilen düğüme geri sarar; eski dalları silmez."""
        if node_id not in self.nodes:
            raise KeyError(f"Bilinmeyen düğüm: {node_id}")
        self.head_id = node_id
        if branch_summary:
            return self.append(
                "branch_summary",
                {"role": "system", "content": f"[Önceki dal özeti] {branch_summary}"},
                parent_id=node_id,
            )
        return self.nodes[node_id]

    def active_path(self) -> list[SessionNode]:
        """Kökten aktif head_id'ye kadar olan doğrusal yolu döndürür."""
        path: list[SessionNode] = []
        cur = self.head_id
        while cur is not None:
            node = self.nodes[cur]
            path.append(node)
            cur = node.parent_id
        path.reverse()
        return path

    def messages(self) -> list[dict[str, Any]]:
        """LLM'e gönderilecek aktif dal mesajlarını üretir."""
        msgs: list[dict[str, Any]] = []
        for node in self.active_path():
            if node.kind in ("user", "assistant", "tool", "branch_summary"):
                msgs.append(dict(node.payload))
        return msgs
