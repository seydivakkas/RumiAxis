from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from rumiaxis.core.interfaces import Hook, RunContext, ToolSpec

_DENY_PATTERNS = (
    "rm -rf /",
    "rm -rf /*",
    "mkfs.",
    ":(){ :|:& };:",
    "dd if=/dev/",
)


class ShellSandboxExtension:
    """Mini-SWE-agent tarzı bağımsız subprocess (veya Docker) kabuk eklentisi.

    always_active=False: 8K bağlamı korumak için yalnızca talep üzerine yüklenir.
    """

    name = "shell_sandbox"
    summary = "Workspace içinde izole kabuk komutu çalıştırır (risk: exec_or_external)."
    always_active = False

    def __init__(
        self,
        timeout_s: int = 20,
        max_output_chars: int = 4000,
        docker_image: str | None = None,
        always_active: bool = False,
    ) -> None:
        self.timeout_s = timeout_s
        self.max_output_chars = max_output_chars
        self.docker_image = docker_image
        self.always_active = always_active

    def _run_cmd(self, workdir: Path, command: str) -> str:
        lowered = command.strip().lower()
        for bad in _DENY_PATTERNS:
            if bad in lowered:
                raise PermissionError(f"Tehlikeli komut engellendi: {bad}")

        base = workdir.resolve()
        base.mkdir(parents=True, exist_ok=True)

        if self.docker_image:
            argv = [
                "docker",
                "run",
                "--rm",
                "--network=none",
                "-v",
                f"{base}:/workspace",
                "-w",
                "/workspace",
                self.docker_image,
                "sh",
                "-c",
                command,
            ]
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
            )
        else:
            if shutil.which("sh") is None:
                proc = subprocess.run(
                    command,
                    shell=True,
                    cwd=str(base),
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_s,
                )
            else:
                proc = subprocess.run(
                    ["sh", "-c", command],
                    cwd=str(base),
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_s,
                )

        out = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
        out = out.strip() or "(çıktı yok)"
        if len(out) > self.max_output_chars:
            out = out[: self.max_output_chars] + "\n...[kırpıldı]"
        return f"[exit={proc.returncode}]\n{out}"

    def tools(self, ctx: RunContext) -> list[ToolSpec]:
        workdir = ctx.workdir

        def run_shell(command: str) -> str:
            return self._run_cmd(workdir, command)

        return [
            ToolSpec(
                name="run_shell",
                description="Workspace içinde bağımsız bir kabuk komutu çalıştır.",
                parameters={
                    "properties": {
                        "command": {"type": "string", "description": "Çalıştırılacak sh komutu"}
                    },
                    "required": ["command"],
                },
                fn=run_shell,
                risk="exec_or_external",
            )
        ]

    def hooks(self, ctx: RunContext) -> list[Hook]:
        return []

    def prompt_fragment(self) -> str:
        return "run_shell her çağrıda workspace içinde bağımsız ve zaman aşımı sınırlı çalışır."
