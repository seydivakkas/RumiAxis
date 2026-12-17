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
    """Docker veya açık izinli ana makine (host execution) kabuk eklentisi.

    always_active=False: 8K bağlamı korumak için yalnızca talep üzerine yüklenir.
    docker_image verilmediğinde ana makine yürütmesi (host execution) varsayılan
    olarak kapalıdır (allow_host_exec=False).
    """

    name = "shell_sandbox"
    summary = (
        "Workspace içinde kabuk komutu çalıştırır: docker_image yoksa host execution "
        "(varsayılan kapalı, risk: exec_or_external)."
    )
    always_active = False

    def __init__(
        self,
        timeout_s: int = 20,
        max_output_chars: int = 4000,
        docker_image: str | None = None,
        always_active: bool = False,
        allow_host_exec: bool = False,
    ) -> None:
        self.timeout_s = timeout_s
        self.max_output_chars = max_output_chars
        self.docker_image = docker_image
        self.always_active = always_active
        self.allow_host_exec = allow_host_exec
        if self.docker_image:
            self.execution_mode = "docker_sandbox"
            self.summary = (
                f"Workspace içinde Docker ({self.docker_image}) ile izole kabuk "
                "komutu çalıştırır (risk: exec_or_external)."
            )
        else:
            self.execution_mode = "host_execution"
            state_lbl = "etkin" if self.allow_host_exec else "varsayılan kapalı"
            self.summary = (
                f"Workspace içinde host execution kabuk komutu ({state_lbl}, "
                "sandbox değil; risk: exec_or_external)."
            )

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
            if not self.allow_host_exec:
                raise PermissionError(
                    "Ana makine kabuk yürütmesi (host execution) varsayılan olarak kapalıdır. "
                    "docker_image belirtin veya allow_host_exec=True ile açıkça etkinleştirin."
                )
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

        desc = (
            f"Workspace içinde Docker ({self.docker_image}) kabuk komutu çalıştır."
            if self.docker_image
            else "Workspace içinde host execution kabuk komutu çalıştır (sandbox değil; allow_host_exec gerektirir)."
        )
        return [
            ToolSpec(
                name="run_shell",
                description=desc,
                parameters={
                    "properties": {
                        "command": {
                            "type": "string",
                            "description": "Çalıştırılacak kabuk komutu",
                        }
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
        if self.docker_image:
            return (
                f"run_shell her çağrıda Docker ({self.docker_image}) konteynerinde "
                "ağsız ve zaman aşımı sınırlı çalışır."
            )
        return (
            "run_shell host execution modundadır (sandbox değildir, varsayılan kapalıdır); "
            "yalnızca açık izin verildiğinde workspace içinde zaman aşımı sınırlı çalışır."
        )
