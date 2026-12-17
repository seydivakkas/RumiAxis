from __future__ import annotations

import ast
import operator
from pathlib import Path

from rumiaxis.core.interfaces import Hook, RunContext, ToolSpec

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
    """Çalışma dizini (workdir) enjekte edilen izole temel araç paketi."""

    name = "fs_core"
    summary = "Workspace içi dosya okuma, yazma, listeleme ve aritmetik hesaplama."
    always_active = True

    def _safe_path(self, workdir: Path, rel: str) -> Path:
        base = workdir.resolve()
        base.mkdir(parents=True, exist_ok=True)
        full = (base / rel).resolve()
        if base not in full.parents and full != base:
            raise PermissionError("workspace dışına erişim yasak")
        return full

    def tools(self, ctx: RunContext) -> list[ToolSpec]:
        workdir = ctx.workdir

        def read_file(path: str) -> str:
            return self._safe_path(workdir, path).read_text(encoding="utf-8")[:4000]

        def write_file(path: str, content: str) -> str:
            target = self._safe_path(workdir, path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return f"{len(content)} karakter yazıldı"

        def list_files() -> list[str]:
            base = workdir.resolve()
            if not base.exists():
                return []
            return sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.is_file())

        def calculator(expression: str) -> str:
            val = _safe_eval_expr(expression)
            if isinstance(val, float) and val.is_integer():
                return str(int(val))
            return str(val)

        return [
            ToolSpec(
                name="read_file",
                description="Workspace içindeki bir dosyayı oku.",
                parameters={
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                fn=read_file,
                risk="read_only",
            ),
            ToolSpec(
                name="write_file",
                description="Workspace içine dosya yaz.",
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
                name="list_files",
                description="Workspace içindeki dosyaları listele.",
                parameters={"properties": {}, "required": []},
                fn=list_files,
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
        return "Dosya işlemleri yalnızca workspace dizini içinde çalışır."
