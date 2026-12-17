from __future__ import annotations

import py_compile
import subprocess
import sys
from pathlib import Path

from rumiaxis.core.interfaces import BaseHook, RunContext, ToolCall, ToolResult
from rumiaxis.hooks.tracer import TracerHook


class CodeVerifierHook(BaseHook):
    """Faz 28 Self-Healing: write_file ile yazılan .py dosyalarını otomatik sözdizimi
    (py_compile) ve isteğe bağlı test (pytest) kontrolünden geçirir.
    """

    name = "code_verifier"

    def __init__(
        self,
        run_pytest: bool = False,
        pytest_timeout_s: int = 15,
        tracer: TracerHook | None = None,
    ) -> None:
        self.run_pytest = run_pytest
        self.pytest_timeout_s = pytest_timeout_s
        self.tracer = tracer

    def _verify_python_file(self, file_path: Path, workdir: Path) -> tuple[bool, str]:
        try:
            py_compile.compile(str(file_path), doraise=True)
        except py_compile.PyCompileError as exc:
            return False, f"Sözdizimi hatası ({file_path.name}): {exc.msg}"

        if self.run_pytest:
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "-q"],
                cwd=str(workdir),
                capture_output=True,
                text=True,
                timeout=self.pytest_timeout_s,
            )
            if proc.returncode != 0:
                out = (proc.stdout + "\n" + proc.stderr).strip()[:1200]
                return False, f"Test hatası (exit={proc.returncode}):\n{out}"
        return True, "ok"

    def after_tool(
        self, ctx: RunContext, call: ToolCall, result: ToolResult
    ) -> ToolResult:
        if not result.ok or call.name != "write_file":
            return result
        rel_path = str(call.arguments.get("path", ""))
        if not rel_path.endswith(".py"):
            return result

        target = (ctx.workdir.resolve() / rel_path).resolve()
        if not target.exists():
            return result

        ok, msg = self._verify_python_file(target, ctx.workdir.resolve())
        if self.tracer:
            self.tracer.log(
                "code_audit",
                step=ctx.step,
                path=rel_path,
                passed=ok,
                reason=msg,
            )
        if not ok:
            return ToolResult(
                ok=False,
                error_type="code_verification_failed",
                error=msg,
                latency_s=result.latency_s,
            )
        return result
