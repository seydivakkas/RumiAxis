from __future__ import annotations

import difflib
import json
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TRASH_DIR_NAME = ".agent_trash"
MANIFEST_NAME = "manifest.jsonl"


@dataclass
class UndoSummary:
    ok: bool
    run_id: str | None
    restored_files: list[str]
    removed_created_files: list[str]
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "run_id": self.run_id,
            "restored_files": list(self.restored_files),
            "removed_created_files": list(self.removed_created_files),
            "message": self.message,
        }


class TrashManager:
    """Düzenleme yedekleri, zaman damgalı soft-delete (.agent_trash/) ve geri alma yöneticisi."""

    def __init__(self, workspace: Path) -> None:
        self.workspace_root = Path(workspace).expanduser().resolve()
        self.trash_root = self.workspace_root / TRASH_DIR_NAME
        self.manifest_path = self.trash_root / MANIFEST_NAME
        self._lock = threading.Lock()
        self._seq = 0

    def _ensure_root(self) -> None:
        self.trash_root.mkdir(parents=True, exist_ok=True)

    def _next_stamp(self) -> str:
        self._seq += 1
        return f"{int(time.time() * 1000)}_{self._seq:03d}"

    def _append_record(self, rec: dict[str, Any]) -> None:
        self._ensure_root()
        with self.manifest_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _read_records(self) -> list[dict[str, Any]]:
        if not self.manifest_path.exists():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.manifest_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
        return rows

    def _rel_to_workspace(self, target: Path) -> str:
        return str(target.resolve().relative_to(self.workspace_root)).replace("\\", "/")

    def backup_before_edit(self, target: Path, run_id: str) -> dict[str, Any]:
        """Dosya düzenlenmeden önce zaman damgalı yedeğini .agent_trash/ içine alır."""
        resolved = target.resolve()
        orig_rel = self._rel_to_workspace(resolved)
        with self._lock:
            stamp = self._next_stamp()
            if resolved.exists() and resolved.is_file():
                run_dir = self.trash_root / run_id
                run_dir.mkdir(parents=True, exist_ok=True)
                safe_name = orig_rel.replace("/", "__")
                backup_path = run_dir / f"{stamp}_edit_{safe_name}"
                shutil.copy2(resolved, backup_path)
                backup_rel = str(backup_path.relative_to(self.trash_root)).replace("\\", "/")
                rec = {
                    "op": "edit_overwrite",
                    "run_id": run_id,
                    "orig_rel": orig_rel,
                    "backup_rel": backup_rel,
                    "existed": True,
                    "ts": time.time(),
                }
            else:
                rec = {
                    "op": "create",
                    "run_id": run_id,
                    "orig_rel": orig_rel,
                    "backup_rel": None,
                    "existed": False,
                    "ts": time.time(),
                }
            self._append_record(rec)
            return rec

    def soft_delete(self, target: Path, run_id: str) -> dict[str, Any]:
        """Kalıcı silme yerine dosyayı zaman damgalı .agent_trash/ klasörüne taşır."""
        resolved = target.resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"Silinecek dosya bulunamadı: {target.name}")
        if resolved.is_dir():
            raise IsADirectoryError("Dizin silme desteklenmiyor; yalnızca tekil dosyalar soft-delete edilir.")

        orig_rel = self._rel_to_workspace(resolved)
        with self._lock:
            stamp = self._next_stamp()
            run_dir = self.trash_root / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            safe_name = orig_rel.replace("/", "__")
            trash_path = run_dir / f"{stamp}_del_{safe_name}"
            shutil.move(str(resolved), str(trash_path))
            backup_rel = str(trash_path.relative_to(self.trash_root)).replace("\\", "/")
            rec = {
                "op": "soft_delete",
                "run_id": run_id,
                "orig_rel": orig_rel,
                "backup_rel": backup_rel,
                "existed": True,
                "ts": time.time(),
            }
            self._append_record(rec)
            return rec

    def pending_undo_runs(self) -> list[str]:
        """Henüz geri alınmamış koşu kimliklerini kronolojik sırada döndürür."""
        rows = self._read_records()
        undone: set[str] = {
            str(r.get("target_run_id"))
            for r in rows
            if r.get("op") == "undo_marker" and r.get("target_run_id")
        }
        order: list[str] = []
        seen: set[str] = set()
        for r in rows:
            op = r.get("op")
            rid = str(r.get("run_id") or "")
            if op in ("soft_delete", "edit_overwrite", "create") and rid and rid not in undone:
                if rid not in seen:
                    seen.add(rid)
                    order.append(rid)
        return order

    def undo_last_run(self, run_id: str | None = None) -> UndoSummary:
        """Son (veya belirtilen) koşudaki silme ve düzenlemeleri ters sırayla geri alır."""
        with self._lock:
            rows = self._read_records()
            undone_ids = {
                str(r.get("target_run_id"))
                for r in rows
                if r.get("op") == "undo_marker" and r.get("target_run_id")
            }

            target_rid = (run_id or "").strip() or None
            if target_rid is None:
                for r in reversed(rows):
                    if r.get("op") in ("soft_delete", "edit_overwrite", "create"):
                        cand = str(r.get("run_id") or "")
                        if cand and cand not in undone_ids:
                            target_rid = cand
                            break

            if not target_rid:
                return UndoSummary(
                    ok=False,
                    run_id=None,
                    restored_files=[],
                    removed_created_files=[],
                    message="Geri alınacak kayıtlı dosya işlemi bulunamadı.",
                )

            run_ops = [
                r
                for r in rows
                if r.get("run_id") == target_rid
                and r.get("op") in ("soft_delete", "edit_overwrite", "create")
            ]
            if not run_ops:
                return UndoSummary(
                    ok=False,
                    run_id=target_rid,
                    restored_files=[],
                    removed_created_files=[],
                    message=f"'{target_rid}' koşusu için geri alınacak kayıt yok.",
                )

            restored: list[str] = []
            removed_created: list[str] = []

            for rec in reversed(run_ops):
                op = rec.get("op")
                orig_rel = str(rec.get("orig_rel") or "")
                orig_path = (self.workspace_root / orig_rel).resolve()
                # Güvenlik: geri yükleme daima workspace içinde kalmalı
                try:
                    orig_path.relative_to(self.workspace_root)
                except ValueError:
                    continue

                backup_rel = rec.get("backup_rel")
                if op in ("soft_delete", "edit_overwrite") and backup_rel:
                    b_path = (self.trash_root / str(backup_rel)).resolve()
                    if b_path.exists():
                        orig_path.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(b_path, orig_path)
                        if orig_rel not in restored:
                            restored.append(orig_rel)
                elif op == "create":
                    if orig_path.exists() and orig_path.is_file():
                        undone_dir = self.trash_root / "undone_creates" / target_rid
                        undone_dir.mkdir(parents=True, exist_ok=True)
                        dest = undone_dir / f"{self._next_stamp()}_{orig_rel.replace('/', '__')}"
                        shutil.move(str(orig_path), str(dest))
                        if orig_rel not in removed_created:
                            removed_created.append(orig_rel)

            self._append_record(
                {
                    "op": "undo_marker",
                    "target_run_id": target_rid,
                    "restored_count": len(restored),
                    "removed_created_count": len(removed_created),
                    "ts": time.time(),
                }
            )
            msg = (
                f"Koşu '{target_rid}' geri alındı: "
                f"{len(restored)} dosya geri yüklendi, {len(removed_created)} yeni dosya arşive taşındı."
            )
            return UndoSummary(
                ok=True,
                run_id=target_rid,
                restored_files=restored,
                removed_created_files=removed_created,
                message=msg,
            )


def build_action_preview(
    workdir: Path | None,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    policy: Any | None = None,
    max_diff_lines: int = 60,
    max_diff_chars: int = 3500,
) -> dict[str, Any]:
    """Onay kartı için unified diff veya etkilenecek dosya listesi önizlemesi üretir."""
    preview: dict[str, Any] = {
        "affected_files": [],
        "diff": "",
        "soft_delete": False,
        "critical_write": False,
    }
    if workdir is None:
        return preview

    raw_path = str(arguments.get("path", "")).strip()
    if not raw_path:
        return preview

    target: Path | None = None
    if policy is not None:
        dec = policy.evaluate(raw_path, action="read")
        if dec.allowed:
            target = dec.resolved_path
    else:
        base = workdir.resolve()
        cand = (base / raw_path).resolve()
        if base in cand.parents or cand == base:
            target = cand

    if tool_name == "delete_file":
        preview["affected_files"] = [raw_path]
        preview["soft_delete"] = True
        if target is not None and target.exists() and target.is_file():
            try:
                text = target.read_text(encoding="utf-8", errors="replace")
                n_lines = len(text.splitlines())
                size_b = target.stat().st_size
                preview["diff"] = (
                    f"--- a/{raw_path} ({n_lines} satır, {size_b} bayt)\n"
                    f"+++ /dev/null (soft-delete → {TRASH_DIR_NAME}/)\n"
                )
            except OSError:
                pass
        return preview

    if tool_name == "write_file":
        preview["affected_files"] = [raw_path]
        new_content = str(arguments.get("content", ""))
        old_content = ""
        existed = False
        if target is not None and target.exists() and target.is_file():
            existed = True
            try:
                old_content = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                old_content = ""

        old_lines = old_content.splitlines(keepends=True)
        new_lines = new_content.splitlines(keepends=True)
        diff_iter = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{raw_path}" if existed else "/dev/null",
                tofile=f"b/{raw_path}",
                n=2,
            )
        )
        if len(diff_iter) > max_diff_lines:
            diff_text = "".join(diff_iter[:max_diff_lines]) + f"\n...(+{len(diff_iter) - max_diff_lines} satır)"
        else:
            diff_text = "".join(diff_iter)
        if len(diff_text) > max_diff_chars:
            diff_text = diff_text[:max_diff_chars] + "\n...[diff kırpıldı]"
        preview["diff"] = diff_text
        if existed and len(old_lines) >= 4 and len(new_lines) <= len(old_lines) * 0.5:
            preview["critical_write"] = True
        return preview

    if tool_name == "apply_patch":
        preview["affected_files"] = [raw_path]
        old_text = str(arguments.get("old_text", ""))
        new_text = str(arguments.get("new_text", ""))
        if target is not None and target.exists() and target.is_file() and old_text:
            try:
                cur = target.read_text(encoding="utf-8", errors="replace")
                if cur.count(old_text) == 1:
                    updated = cur.replace(old_text, new_text, 1)
                    diff_iter = list(
                        difflib.unified_diff(
                            cur.splitlines(keepends=True),
                            updated.splitlines(keepends=True),
                            fromfile=f"a/{raw_path}",
                            tofile=f"b/{raw_path}",
                            n=2,
                        )
                    )
                    preview["diff"] = "".join(diff_iter[:max_diff_lines])[:max_diff_chars]
            except OSError:
                pass
        return preview

    return preview
