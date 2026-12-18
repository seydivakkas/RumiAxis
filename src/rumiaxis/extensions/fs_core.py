from __future__ import annotations

import ast
import fnmatch
import operator
from pathlib import Path
from typing import Any

from rumiaxis.core.fs_policy import FilesystemPolicy
from rumiaxis.core.interfaces import Hook, RunContext, ToolSpec
from rumiaxis.core.patcher import apply_contextual_patch
from rumiaxis.core.trash import TRASH_DIR_NAME, TrashManager
from rumiaxis.memory.artifacts import (
    ArtifactStore,
    format_line_slice,
    search_content_lines,
)

_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


def _safe_eval_expr(expr: str) -> float | int:
    """eval() kullanmadan güvenli aritmetik ifade hesaplayıcı."""
    tree = ast.parse(expr, mode="eval")

    def _eval(node: ast.AST) -> float | int:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](_eval(node.left), _eval(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](_eval(node.operand))
        raise ValueError(f"Desteklenmeyen ifade öğesi: {type(node).__name__}")

    return _eval(tree)


class FsCoreExtension:
    """Kapsamlı FilesystemPolicy korumalı temel dosya ve hesaplama araç paketi."""

    name = "fs_core"
    summary = "İzinli köklerde dosya okuma, satır aralığı/arama, yazma, listeleme ve hesaplama."
    always_active = True

    def __init__(
        self,
        max_read_chars: int = 4000,
        max_slice_chars: int = 6000,
        policy: FilesystemPolicy | None = None,
    ) -> None:
        self.max_read_chars = max_read_chars
        self.max_slice_chars = max_slice_chars
        self.policy = policy

    def _effective_policy(self, ctx: RunContext) -> FilesystemPolicy:
        pol = self.policy if self.policy is not None else FilesystemPolicy.for_workspace(ctx.workdir)
        ctx.metadata["fs_policy"] = pol
        return pol

    def _safe_path(self, workdir: Path, rel: str) -> Path:
        pol = self.policy if self.policy is not None else FilesystemPolicy.for_workspace(workdir)
        return pol.authorize(rel, action="read", tool="fs_core")

    @staticmethod
    def _lookup_artifact(ctx: RunContext, ref: str) -> tuple[ArtifactStore, str] | None:
        store = ctx.metadata.get("artifact_store")
        if not isinstance(store, ArtifactStore):
            return None
        clean = ref.strip()
        if clean.startswith("artifact:") or clean.startswith("art_"):
            if store.get(clean) is not None:
                return store, clean
        return None

    def tools(self, ctx: RunContext) -> list[ToolSpec]:
        policy = self._effective_policy(ctx)
        trash = TrashManager(policy.workspace_root)
        ctx.metadata["trash_manager"] = trash
        max_read_chars = self.max_read_chars
        max_slice_chars = self.max_slice_chars

        def read_file(path: str) -> str:
            target = policy.authorize(path, action="read", tool="read_file", ctx=ctx)
            text = target.read_text(encoding="utf-8")
            if len(text) <= max_read_chars:
                return text
            total_lines = len(text.splitlines())
            return (
                text[:max_read_chars]
                + f"\n...[kırpıldı: toplam {total_lines} satır, {len(text)} karakter; "
                "devamı için read_lines veya search_in_file kullan]"
            )

        def read_lines(path: str, start_line: int = 1, end_line: int = 50) -> str:
            s_line = int(start_line)
            e_line = int(end_line)
            found = self._lookup_artifact(ctx, path)
            if found is not None:
                store, ref = found
                return store.read_lines(
                    ref,
                    start_line=s_line,
                    end_line=e_line,
                    max_chars=max_slice_chars,
                )
            target = policy.authorize(path, action="read", tool="read_lines", ctx=ctx)
            text = target.read_text(encoding="utf-8")
            return format_line_slice(
                path,
                text,
                start_line=s_line,
                end_line=e_line,
                max_chars=max_slice_chars,
            )

        def search_in_file(
            path: str,
            query: str,
            regex: bool = False,
            max_matches: int = 30,
        ) -> str:
            limit = int(max_matches)
            use_regex = bool(regex)
            found = self._lookup_artifact(ctx, path)
            if found is not None:
                store, ref = found
                return store.search(
                    ref,
                    query,
                    regex=use_regex,
                    max_matches=limit,
                    max_chars=max_slice_chars,
                )
            target = policy.authorize(path, action="read", tool="search_in_file", ctx=ctx)
            text = target.read_text(encoding="utf-8")
            return search_content_lines(
                path,
                text,
                query,
                regex=use_regex,
                max_matches=limit,
                max_chars=max_slice_chars,
            )

        def write_file(path: str, content: str) -> str:
            target = policy.authorize(path, action="write", tool="write_file", ctx=ctx)
            trash.backup_before_edit(target, run_id=ctx.run_id)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return f"{len(content)} karakter yazıldı"

        def apply_patch(
            path: str,
            old_text: str,
            new_text: str,
            expected_sha256: str = "",
        ) -> str:
            target = policy.authorize(path, action="write", tool="apply_patch", ctx=ctx)
            updated, patch_res = apply_contextual_patch(
                target,
                old_text,
                new_text,
                expected_sha256=expected_sha256,
                display_path=path,
            )
            trash.backup_before_edit(target, run_id=ctx.run_id)
            target.write_text(updated, encoding="utf-8")
            return patch_res.summary()

        def delete_file(path: str) -> str:
            target = policy.authorize(path, action="delete", tool="delete_file", ctx=ctx)
            rec = trash.soft_delete(target, run_id=ctx.run_id)
            return (
                f"'{rec['orig_rel']}' güvenli biçimde geri dönüşüm kutusuna taşındı "
                f"({TRASH_DIR_NAME}/{rec['backup_rel']}); geri almak için undo_last_run kullan."
            )

        def undo_last_run(run_id: str = "") -> str:
            summary = trash.undo_last_run(run_id=run_id.strip() or None)
            if not summary.ok:
                return summary.message
            return summary.message

        def list_files(path: str = "") -> list[str]:
            req = (path or "").strip()
            target_dir = policy.authorize(
                req or ".", action="list", tool="list_files", ctx=ctx
            )
            if not target_dir.exists() or not target_dir.is_dir():
                return []
            decision = policy.evaluate(req or ".", action="list")
            mount_prefix = (
                f"@{decision.mount}/"
                if decision.mount and decision.mount not in ("workspace", "outside")
                else ""
            )
            results: list[str] = []
            for p in target_dir.rglob("*"):
                if not p.is_file():
                    continue
                if p.is_symlink():
                    try:
                        real_p = p.resolve(strict=False)
                        if not policy._is_within(real_p, target_dir):
                            continue
                    except OSError:
                        continue
                rel_str = str(p.relative_to(target_dir))
                if policy.is_sensitive_path(rel_str, p) is not None:
                    continue
                results.append(f"{mount_prefix}{rel_str}" if mount_prefix else rel_str)
            return sorted(results)

        def list_dir(path: str = "", max_depth: int = 2) -> list[dict[str, Any]]:
            req = (path or "").strip()
            depth_limit = max(1, min(5, int(max_depth)))
            target_dir = policy.authorize(
                req or ".", action="list", tool="list_dir", ctx=ctx
            )
            if not target_dir.exists() or not target_dir.is_dir():
                return []
            decision = policy.evaluate(req or ".", action="list")
            mount_prefix = (
                f"@{decision.mount}/"
                if decision.mount and decision.mount not in ("workspace", "outside")
                else ""
            )
            entries: list[dict[str, Any]] = []

            def _walk(cur: Path, depth: int) -> None:
                if depth > depth_limit or len(entries) >= 200:
                    return
                try:
                    children = sorted(cur.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
                except OSError:
                    return
                for p in children:
                    if len(entries) >= 200:
                        break
                    if p.name == TRASH_DIR_NAME or p.name == "__pycache__":
                        continue
                    if p.is_symlink():
                        try:
                            if not policy._is_within(p.resolve(strict=False), target_dir):
                                continue
                        except OSError:
                            continue
                    rel_str = p.relative_to(target_dir).as_posix()
                    if policy.is_sensitive_path(rel_str, p) is not None:
                        continue
                    disp = f"{mount_prefix}{rel_str}" if mount_prefix else rel_str
                    if p.is_dir():
                        entries.append({"path": disp, "type": "dir"})
                        if depth < depth_limit:
                            _walk(p, depth + 1)
                    elif p.is_file():
                        size = 0
                        try:
                            size = int(p.stat().st_size)
                        except OSError:
                            pass
                        entries.append({"path": disp, "type": "file", "size": size})

            _walk(target_dir, 1)
            return entries

        def search_files(
            query: str,
            path: str = "",
            glob: str = "*",
            max_results: int = 40,
        ) -> list[dict[str, Any]]:
            q = (query or "").strip()
            if not q:
                raise ValueError("Arama sorgusu (query) boş olamaz")
            q_low = q.lower()
            pat = (glob or "*").strip() or "*"
            limit = max(1, min(100, int(max_results)))
            req = (path or "").strip()
            target_dir = policy.authorize(
                req or ".", action="list", tool="search_files", ctx=ctx
            )
            if not target_dir.exists() or not target_dir.is_dir():
                return []
            decision = policy.evaluate(req or ".", action="list")
            mount_prefix = (
                f"@{decision.mount}/"
                if decision.mount and decision.mount not in ("workspace", "outside")
                else ""
            )
            hits: list[dict[str, Any]] = []
            for p in sorted(target_dir.rglob("*")):
                if len(hits) >= limit:
                    break
                if not p.is_file():
                    continue
                if p.is_symlink():
                    try:
                        if not policy._is_within(p.resolve(strict=False), target_dir):
                            continue
                    except OSError:
                        continue
                rel_parts = p.relative_to(target_dir).parts
                if any(part in (TRASH_DIR_NAME, "__pycache__") for part in rel_parts):
                    continue
                rel_str = p.relative_to(target_dir).as_posix()
                if policy.is_sensitive_path(rel_str, p) is not None:
                    continue
                if pat != "*" and not (fnmatch.fnmatch(p.name, pat) or fnmatch.fnmatch(rel_str, pat)):
                    continue
                disp = f"{mount_prefix}{rel_str}" if mount_prefix else rel_str
                if q_low in rel_str.lower():
                    hits.append({"path": disp, "match": "filename"})
                    if len(hits) >= limit:
                        break
                try:
                    if p.stat().st_size > 262_144:
                        continue
                    text = p.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                for lineno, line in enumerate(text.splitlines(), start=1):
                    if q_low in line.lower():
                        hits.append(
                            {
                                "path": disp,
                                "match": "content",
                                "line": lineno,
                                "snippet": line.strip()[:140],
                            }
                        )
                        if len(hits) >= limit:
                            break
            return hits

        def calculator(expression: str) -> str:
            val = _safe_eval_expr(expression)
            if isinstance(val, float) and val.is_integer():
                return str(int(val))
            return str(val)

        return [
            ToolSpec(
                name="read_file",
                description="Dosya oku (büyük dosyalarda read_lines kullan).",
                parameters={
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                fn=read_file,
                risk="read_only",
            ),
            ToolSpec(
                name="read_lines",
                description="Dosya veya artifact satır aralığı oku (1-tabanlı).",
                parameters={
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer", "default": 1},
                        "end_line": {"type": "integer", "default": 50},
                    },
                    "required": ["path"],
                },
                fn=read_lines,
                risk="read_only",
            ),
            ToolSpec(
                name="search_in_file",
                description="Dosya/artifact içinde metin veya regex ara.",
                parameters={
                    "properties": {
                        "path": {"type": "string"},
                        "query": {"type": "string"},
                        "regex": {"type": "boolean", "default": False},
                        "max_matches": {"type": "integer", "default": 30},
                    },
                    "required": ["path", "query"],
                },
                fn=search_in_file,
                risk="read_only",
            ),
            ToolSpec(
                name="write_file",
                description="Yazma izinli (rw) workspace içine yeni dosya yaz veya tümünü değiştir (öncesinde yedek alınır; hedefli düzenleme için apply_patch tercih et).",
                parameters={
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["path", "content"],
                },
                fn=write_file,
                risk="workspace_write",
            ),
            ToolSpec(
                name="apply_patch",
                description="Mevcut bir dosyada bağlam ve opsiyonel SHA-256 hash kontrolüyle güvenli yama uygular (dosyanın kalanına dokunmaz, öncesi yedeklenir).",
                parameters={
                    "properties": {
                        "path": {"type": "string"},
                        "old_text": {
                            "type": "string",
                            "description": "Dosyada tam 1 kez geçen mevcut metin bağlamı",
                        },
                        "new_text": {
                            "type": "string",
                            "description": "Yerine yazılacak yeni metin",
                        },
                        "expected_sha256": {
                            "type": "string",
                            "description": "Opsiyonel yazma öncesi SHA-256 ön eki (en az 6 hex karakter)",
                            "default": "",
                        },
                    },
                    "required": ["path", "old_text", "new_text"],
                },
                fn=apply_patch,
                risk="workspace_write",
            ),
            ToolSpec(
                name="delete_file",
                description="Dosyayı kalıcı silmek yerine zaman damgalı .agent_trash/ klasörüne taşır (insan onayı gerekir).",
                parameters={
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                fn=delete_file,
                risk="destructive",
            ),
            ToolSpec(
                name="undo_last_run",
                description="Son (veya belirtilen) koşudaki silme ve dosya düzenlemelerini .agent_trash/ yedeklerinden geri alır.",
                parameters={
                    "properties": {
                        "run_id": {
                            "type": "string",
                            "description": "Opsiyonel koşu kimliği (boş bırakılırsa en son koşu geri alınır)",
                            "default": "",
                        }
                    },
                    "required": [],
                },
                fn=undo_last_run,
                risk="workspace_write",
            ),
            ToolSpec(
                name="list_files",
                description="İzinli kökteki tüm dosyaları listele.",
                parameters={
                    "properties": {
                        "path": {"type": "string", "default": ""}
                    },
                    "required": [],
                },
                fn=list_files,
                risk="read_only",
            ),
            ToolSpec(
                name="list_dir",
                description="Klasör yapısını listele (ls/dir yerine).",
                parameters={
                    "properties": {
                        "path": {"type": "string", "default": ""},
                        "max_depth": {"type": "integer", "default": 2},
                    },
                    "required": [],
                },
                fn=list_dir,
                risk="read_only",
            ),
            ToolSpec(
                name="search_files",
                description="Dosya adı veya metin ara (find/grep yerine).",
                parameters={
                    "properties": {
                        "query": {"type": "string"},
                        "path": {"type": "string", "default": ""},
                        "glob": {"type": "string", "default": "*"},
                    },
                    "required": ["query"],
                },
                fn=search_files,
                risk="read_only",
            ),
            ToolSpec(
                name="calculator",
                description="Aritmetik ifade hesapla (+ - * / ve parantez).",
                parameters={
                    "properties": {"expression": {"type": "string"}},
                    "required": ["expression"],
                },
                fn=calculator,
                risk="read_only",
            ),
        ]

    def hooks(self, ctx: RunContext) -> list[Hook]:
        return []

    def prompt_fragment(self) -> str:
        mount_note = (
            f"İzinli dosya kökleri: {self.policy.describe_mounts()} (ek kökler için @ad/yol). "
            if self.policy is not None and len(self.policy.mounts) > 1
            else "Dosya işlemleri yalnızca workspace dizini içinde çalışır. "
        )
        return (
            f"{mount_note}"
            "Klasör ve dosya keşfi için run_shell (ls/find/dir/grep) yerine daima list_dir, "
            "list_files ve search_files kullan. Büyük/yapısal dosyalarda read_lines ve search_in_file tercih et."
        )
