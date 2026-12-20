from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from rumiaxis.core.fs_policy import FilesystemPolicy, MountSpec
from rumiaxis.core.interfaces import Hook, RunContext, ToolSpec

DEFAULT_DOCKER_IMAGE = "python:3.12-slim"


def is_docker_available() -> bool:
    """Docker CLI ve daemon erişilebilir mi kontrol eder."""
    if shutil.which("docker") is None:
        return False
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return proc.returncode == 0
    except Exception:
        return False


def has_local_docker_image(image: str) -> bool:
    """Belirtilen imaj yerel Docker deposunda hazır mı kontrol eder."""
    if not image or shutil.which("docker") is None:
        return False
    try:
        proc = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return proc.returncode == 0
    except Exception:
        return False


def resolve_docker_image(
    configured: str | None,
    *,
    default_image: str = DEFAULT_DOCKER_IMAGE,
    fallback_image: str = DEFAULT_DOCKER_IMAGE,
    docker_available_fn: Callable[[], bool] | None = None,
    image_exists_fn: Callable[[str], bool] | None = None,
) -> str | None:
    """'auto' verildiğinde Docker kurulu ve çalışıyorsa uygun yerel/varsayılan imajı döndürür."""
    if configured is None:
        return None
    clean = str(configured).strip()
    if not clean or clean.lower() in ("none", "null", "off", "false"):
        return None
    if clean.lower() == "auto":
        check = docker_available_fn or is_docker_available
        if not check():
            return None
        if default_image != fallback_image:
            exists_fn = image_exists_fn or has_local_docker_image
            if exists_fn(default_image):
                return default_image
            return fallback_image
        return default_image
    return clean

_INLINE_INTERPRETER_FLAGS: dict[str, set[str]] = {
    "python": {"-c"},
    "python3": {"-c"},
    "py": {"-c"},
    "node": {"-e", "--eval", "-p", "--print"},
    "perl": {"-e", "-E"},
    "ruby": {"-e"},
    "php": {"-r"},
    "bash": {"-c"},
    "sh": {"-c"},
    "zsh": {"-c"},
    "dash": {"-c"},
    "cmd": {"/c", "/k"},
    "cmd.exe": {"/c", "/k"},
    "powershell": {"-c", "-command", "-enc", "-encodedcommand"},
    "powershell.exe": {"-c", "-command", "-enc", "-encodedcommand"},
    "pwsh": {"-c", "-command", "-enc", "-encodedcommand"},
}

_SENSITIVE_ARG_FRAGMENTS = (
    "/.ssh",
    "\\.ssh",
    "~/.ssh",
    "/.aws",
    "\\.aws",
    "/etc/passwd",
    "/etc/shadow",
    "c:\\windows",
    "c:/windows",
    ".env",
    "id_rsa",
    "id_ed25519",
)

_SHELL_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||[;|\n])\s*")
_FORK_BOMB_RE = re.compile(r":\s*\(\s*\)\s*\{")


@dataclass(frozen=True)
class CommandInspection:
    allowed: bool
    classification: str  # "read_only" | "mutating" | "dangerous"
    reason: str = ""
    tokens: tuple[str, ...] = ()


def _split_command_segments(command: str) -> list[list[str]]:
    segments: list[list[str]] = []
    for raw_seg in _SHELL_SPLIT_RE.split(command):
        seg = raw_seg.strip()
        if not seg:
            continue
        try:
            toks = shlex.split(seg, posix=True)
        except ValueError:
            toks = seg.split()
        if toks:
            segments.append(toks)
    return segments


def analyze_shell_command(
    command: str,
    *,
    workdir: Path | None = None,
    docker_isolated: bool = False,
) -> CommandInspection:
    """Kabuk komutunu shlex ile yapısal olarak ayrıştırıp güvenlik ve çalışma dizini sınırlarını denetler.

    Not: Gerçek süreç/dosya-sistemi/ağ izolasyonu yalnızca Docker konteyner modunda sağlanır.
    Bu analiz katmanı bilinen tehlikeli kalıpları, boşluk/bayrak bypass'larını ve host modunda
    çalışma dizini dışına çıkma girişimlerini yapısal olarak yakalar.
    """
    cleaned = (command or "").strip()
    if not cleaned:
        return CommandInspection(False, "dangerous", "Boş kabuk komutu çalıştırılamaz.")

    if _FORK_BOMB_RE.search(cleaned):
        return CommandInspection(False, "dangerous", "Fork bomb kalıbı engellendi.")

    segments = _split_command_segments(cleaned)
    all_tokens = tuple(t for seg in segments for t in seg)

    # Komut içi alt-kabuk (subshell) kullanımı host modunda yapısal risktir
    if not docker_isolated and ("$(" in cleaned or "`" in cleaned):
        return CommandInspection(
            False,
            "dangerous",
            "Docker izolasyonu kapalıyken alt-kabuk ikamesi ($() / backtick) engellendi.",
            tokens=all_tokens,
        )

    read_only_bins = {
        "echo",
        "pwd",
        "true",
        "false",
        "date",
        "uname",
        "whoami",
        "head",
        "tail",
        "wc",
        "cat",
        "pytest",
    }
    classification = "read_only"

    for seg in segments:
        raw_bin = seg[0]
        bin_name = Path(raw_bin.replace("\\", "/")).name.lower()
        args = seg[1:]

        if bin_name not in read_only_bins:
            classification = "mutating"

        # 1) rm / del / rmdir yıkıcı bayrak & kök dizin kontrolü (boşluk/ayrı bayrak bypass'ı dahil)
        if bin_name in ("rm", "del", "erase", "rmdir", "remove-item"):
            flags: set[str] = set()
            targets: list[str] = []
            for a in args:
                al = a.lower()
                if al.startswith("--"):
                    flags.add(al)
                elif al.startswith("-") and len(al) > 1:
                    for ch in al[1:]:
                        flags.add(f"-{ch}")
                else:
                    targets.append(a)
            recursive = ("-r" in flags) or ("-R" in flags) or ("--recursive" in flags)
            force = ("-f" in flags) or ("--force" in flags)
            for t in targets:
                norm_t = t.replace("\\", "/").strip()
                if norm_t in ("/", "/*", "~", "~/", ".", "./", "..", "../") or re.match(
                    r"^[a-zA-Z]:/?\*?$", norm_t
                ):
                    return CommandInspection(
                        False,
                        "dangerous",
                        f"Kök veya üst dizin silme girişimi engellendi: {bin_name} {t}",
                        tokens=all_tokens,
                    )
                if recursive and force and (norm_t.startswith("/") or ".." in norm_t.split("/")):
                    return CommandInspection(
                        False,
                        "dangerous",
                        f"Yıkıcı özyinelemeli silme engellendi: {bin_name} {t}",
                        tokens=all_tokens,
                    )

        # 2) Disk/sistem seviyesi yıkıcı araçlar
        if bin_name.startswith("mkfs") or bin_name in ("fdisk", "parted", "shutdown", "reboot", "halt", "format"):
            return CommandInspection(
                False,
                "dangerous",
                f"Sistem/disk yıkıcı komut engellendi: {bin_name}",
                tokens=all_tokens,
            )
        if bin_name == "dd" and any(
            a.lower().startswith(("if=/dev/", "of=/dev/")) for a in args
        ):
            return CommandInspection(
                False,
                "dangerous",
                "Ham aygıt dd işlemi engellendi.",
                tokens=all_tokens,
            )

        # 3) Satır içi yorumlayıcı / kabuk enjeksiyonu (Docker kapalıyken engelli)
        if not docker_isolated and bin_name in _INLINE_INTERPRETER_FLAGS:
            banned_flags = _INLINE_INTERPRETER_FLAGS[bin_name]
            lower_args = [a.lower() for a in args]
            if any(a in banned_flags for a in lower_args) or bin_name in (
                "powershell",
                "powershell.exe",
                "pwsh",
            ):
                return CommandInspection(
                    False,
                    "dangerous",
                    f"Docker izolasyonu kapalıyken satır içi yorumlayıcı/kabuk engellendi: {bin_name}",
                    tokens=all_tokens,
                )

        # 4) Çalışma dizini dışına çıkma (path traversal / mutlak sistem yolu / hassas dosya) kontrolü
        if not docker_isolated:
            for a in args:
                al = a.replace("\\", "/").lower()
                if ".." in [part for part in al.split("/") if part]:
                    return CommandInspection(
                        False,
                        "dangerous",
                        f"Çalışma dizini dışına çıkan üst dizin ('..') argümanı engellendi: {a}",
                        tokens=all_tokens,
                    )
                for frag in _SENSITIVE_ARG_FRAGMENTS:
                    if frag in al or frag in a.lower():
                        return CommandInspection(
                            False,
                            "dangerous",
                            f"Hassas yol erişimi engellendi: {a}",
                            tokens=all_tokens,
                        )
                if workdir is not None and (al.startswith("/") or re.match(r"^[a-z]:/", al)):
                    # Sadece flag olmayan mutlak dosya yollarını kontrol et
                    if not a.startswith("-"):
                        try:
                            cand = Path(a).resolve()
                            base = workdir.resolve()
                            if cand != base and base not in cand.parents:
                                return CommandInspection(
                                    False,
                                    "dangerous",
                                    f"Çalışma dizini dışındaki mutlak yol engellendi: {a}",
                                    tokens=all_tokens,
                                )
                        except Exception:
                            pass

    return CommandInspection(True, classification, "", tokens=all_tokens)

# stdout/stderr içindeki olası gizli anahtar ve kimlik bilgilerini maskeleyen kalıplar
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.MULTILINE,
    ),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._\-]{12,}\b"),
    re.compile(
        r"(?i)\b([A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY)[A-Z0-9_]*\s*[=:]\s*)([^\s\"'`,;]{4,})"
    ),
)


def redact_sensitive_output(text: str) -> tuple[str, int]:
    """stdout/stderr çıktısındaki gizli anahtar/parola kalıplarını maskeler."""
    if not text:
        return text, 0
    total = 0
    out = text
    for pat in _SECRET_PATTERNS:
        if pat.groups >= 2:
            out, n = pat.subn(r"\1[REDACTED]", out)
        elif pat.groups == 1:
            out, n = pat.subn(r"\1[REDACTED]", out)
        else:
            out, n = pat.subn("[REDACTED]", out)
        total += n
    return out, total


class ShellSandboxExtension:
    """Sertleştirilmiş tek kullanımlık Docker sandbox veya açık izinli host execution eklentisi.

    - `docker_image` verildiğinde konteyner her çağrıda tek kullanımlık (`--rm`),
      ağsız (`--network=none`), salt okunur kök dosya sistemli (`--read-only`),
      CPU/RAM/PID kotalı ve sert zaman aşımı korumalı çalışır.
    - Ek kök klasörler (ör. `~/Desktop`) yalnızca salt okunur (`:ro`, `/mounts/<ad>`)
      olarak bağlanır.
    - `docker_image` verilmediğinde ana makine yürütmesi (`host_execution`) varsayılan
      olarak kapalıdır (`allow_host_exec=False`).
    """

    name = "shell_sandbox"
    summary = (
        "İzole Docker konteynerinde veya açık izinli host execution modunda kabuk komutu "
        "çalıştırır (risk: exec_or_external)."
    )
    always_active = False

    def __init__(
        self,
        timeout_s: int = 20,
        max_output_chars: int = 4000,
        docker_image: str | None = None,
        always_active: bool = False,
        allow_host_exec: bool = False,
        *,
        cpus: str = "1.0",
        memory: str = "256m",
        pids_limit: int = 64,
        tmpfs_size: str = "64m",
        ro_mounts: list[MountSpec] | None = None,
    ) -> None:
        self.timeout_s = int(timeout_s)
        self.max_output_chars = int(max_output_chars)
        self.docker_image = docker_image
        self.always_active = always_active
        self.allow_host_exec = allow_host_exec
        self.cpus = str(cpus)
        self.memory = str(memory)
        self.pids_limit = int(pids_limit)
        self.tmpfs_size = str(tmpfs_size)
        self.ro_mounts: list[MountSpec] = list(ro_mounts or [])

        if self.docker_image:
            self.execution_mode = "docker_sandbox"
            self.summary = (
                f"Docker ({self.docker_image}) izole sandbox: --network=none, "
                f"--read-only, {self.cpus} CPU, {self.memory} RAM (risk: exec_or_external)."
            )
        else:
            self.execution_mode = "host_execution"
            if self.allow_host_exec:
                self.summary = (
                    "Host execution kabuk komutu (açık izinle etkin, konteyner değil; risk: exec_or_external)."
                )
            else:
                self.summary = (
                    "Docker kapalı — konteyner sandbox için Docker Desktop'ı başlatın "
                    "(host execution güvenlik nedeniyle kapalı; risk: exec_or_external)."
                )

    def _effective_ro_mounts(self, ctx: RunContext | None = None) -> list[MountSpec]:
        mounts: list[MountSpec] = []
        seen: set[str] = set()
        for m in self.ro_mounts:
            if m.name != "workspace" and m.name not in seen:
                mounts.append(MountSpec(name=m.name, root=m.root, mode="ro"))
                seen.add(m.name)
        if ctx is not None:
            policy = ctx.metadata.get("fs_policy")
            if isinstance(policy, FilesystemPolicy):
                for m in policy.mounts:
                    if m.name != "workspace" and m.name not in seen:
                        # Konteynerde ek mountlar güvenlik gereği daima salt-okunur (:ro) bağlanır
                        mounts.append(MountSpec(name=m.name, root=m.root, mode="ro"))
                        seen.add(m.name)
        return mounts

    def build_docker_argv(
        self,
        workdir: Path,
        command: str,
        *,
        container_name: str,
        ro_mounts: list[MountSpec] | None = None,
    ) -> list[str]:
        if not self.docker_image:
            raise ValueError("docker_image tanımlı değil")
        base = workdir.resolve()
        argv: list[str] = [
            "docker",
            "run",
            "--rm",
            "--name",
            container_name,
            "--network=none",
            "--read-only",
            "--tmpfs",
            f"/tmp:rw,noexec,nosuid,size={self.tmpfs_size}",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--cpus={self.cpus}",
            f"--memory={self.memory}",
            f"--memory-swap={self.memory}",
            f"--pids-limit={self.pids_limit}",
            "-v",
            f"{base}:/workspace:rw",
        ]
        for m in ro_mounts or []:
            argv.extend(["-v", f"{m.root.resolve()}:/mounts/{m.name}:ro"])
        argv.extend(["-w", "/workspace", self.docker_image, "sh", "-c", command])
        return argv

    @staticmethod
    def _force_kill_container(container_name: str) -> None:
        try:
            subprocess.run(
                ["docker", "rm", "-f", container_name],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception:
            pass

    @staticmethod
    def _emit_telemetry(ctx: RunContext | None, payload: dict[str, Any]) -> None:
        if ctx is None:
            return
        tracer = ctx.metadata.get("tracer")
        if tracer is None:
            return
        step = int(getattr(ctx, "step", 0) or 0)
        log_sandbox = getattr(tracer, "log_sandbox_completed", None)
        if callable(log_sandbox):
            log_sandbox(step=step, **payload)
        else:
            log_generic = getattr(tracer, "log", None)
            if callable(log_generic):
                log_generic("sandbox.completed", step=step, **payload)

    def _run_cmd(self, workdir: Path, command: str, ctx: RunContext | None = None) -> str:
        base = workdir.resolve()
        inspection = analyze_shell_command(
            command,
            workdir=base,
            docker_isolated=bool(self.docker_image),
        )
        if not inspection.allowed:
            raise PermissionError(f"Tehlikeli komut engellendi: {inspection.reason}")

        base.mkdir(parents=True, exist_ok=True)
        ro_mounts = self._effective_ro_mounts(ctx)
        t0 = time.perf_counter()

        if self.docker_image:
            container_name = f"rumiaxis_sbx_{uuid.uuid4().hex[:10]}"
            argv = self.build_docker_argv(
                base,
                command,
                container_name=container_name,
                ro_mounts=ro_mounts,
            )
            try:
                proc = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_s,
                )
            except subprocess.TimeoutExpired as exc:
                self._force_kill_container(container_name)
                dur_ms = int(round((time.perf_counter() - t0) * 1000))
                self._emit_telemetry(
                    ctx,
                    {
                        "mode": "docker_sandbox",
                        "docker_image": self.docker_image,
                        "exit_code": -1,
                        "duration_ms": dur_ms,
                        "timed_out": True,
                        "cpu_limit": self.cpus,
                        "memory_limit": self.memory,
                        "pids_limit": self.pids_limit,
                        "network": "none",
                        "read_only_rootfs": True,
                        "ro_mounts_count": len(ro_mounts),
                        "stdout_bytes": 0,
                        "stderr_bytes": 0,
                        "redacted_secrets": 0,
                    },
                )
                raise TimeoutError(
                    f"Docker sandbox zaman aşımı ({self.timeout_s}s); konteyner sonlandırıldı."
                ) from exc
        else:
            if not self.allow_host_exec:
                raise PermissionError(
                    "Ana makine kabuk yürütmesi (host execution) varsayılan olarak kapalıdır. "
                    "docker_image belirtin veya allow_host_exec=True ile açıkça etkinleştirin."
                )
            try:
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
            except subprocess.TimeoutExpired as exc:
                dur_ms = int(round((time.perf_counter() - t0) * 1000))
                self._emit_telemetry(
                    ctx,
                    {
                        "mode": "host_execution",
                        "docker_image": "",
                        "exit_code": -1,
                        "duration_ms": dur_ms,
                        "timed_out": True,
                        "cpu_limit": "host",
                        "memory_limit": "host",
                        "pids_limit": 0,
                        "network": "host",
                        "read_only_rootfs": False,
                        "ro_mounts_count": 0,
                        "stdout_bytes": 0,
                        "stderr_bytes": 0,
                        "redacted_secrets": 0,
                    },
                )
                raise TimeoutError(
                    f"Host execution zaman aşımı ({self.timeout_s}s)."
                ) from exc

        dur_ms = int(round((time.perf_counter() - t0) * 1000))
        raw_stdout = proc.stdout or ""
        raw_stderr = proc.stderr or ""
        safe_stdout, red_out = redact_sensitive_output(raw_stdout)
        safe_stderr, red_err = redact_sensitive_output(raw_stderr)
        total_redacted = red_out + red_err

        self._emit_telemetry(
            ctx,
            {
                "mode": "docker_sandbox" if self.docker_image else "host_execution",
                "docker_image": self.docker_image or "",
                "exit_code": int(proc.returncode),
                "duration_ms": dur_ms,
                "timed_out": False,
                "cpu_limit": self.cpus if self.docker_image else "host",
                "memory_limit": self.memory if self.docker_image else "host",
                "pids_limit": self.pids_limit if self.docker_image else 0,
                "network": "none" if self.docker_image else "host",
                "read_only_rootfs": bool(self.docker_image),
                "ro_mounts_count": len(ro_mounts) if self.docker_image else 0,
                "stdout_bytes": len(raw_stdout.encode("utf-8", errors="replace")),
                "stderr_bytes": len(raw_stderr.encode("utf-8", errors="replace")),
                "redacted_secrets": total_redacted,
            },
        )

        out = safe_stdout + (("\n[stderr]\n" + safe_stderr) if safe_stderr else "")
        out = out.strip() or "(çıktı yok)"
        if len(out) > self.max_output_chars:
            out = out[: self.max_output_chars] + "\n...[kırpıldı]"
        return f"[exit={proc.returncode}]\n{out}"

    def tools(self, ctx: RunContext) -> list[ToolSpec]:
        workdir = ctx.workdir

        def run_shell(command: str) -> str:
            return self._run_cmd(workdir, command, ctx=ctx)

        desc = (
            f"İzole Docker ({self.docker_image}) sandbox içinde test/derleme komutu çalıştır "
            f"(aktif workspace /workspace olarak bağlıdır, --network=none, --read-only, {self.cpus} CPU, {self.memory} RAM). "
            "Klasör/dosya keşfi (ls/dir/find/grep) için kullanma; list_dir veya search_files kullan."
            if self.docker_image
            else "Workspace içinde host execution komutu çalıştır (sandbox değil; allow_host_exec gerektirir). "
            "Klasör/dosya keşfi için kullanma; list_dir veya search_files kullan."
        )
        # Docker kapalıyken gerçek izolasyon yoktur: insan onayını bypass'sız zorunlu kılmak için risk="destructive"
        tool_risk = "exec_or_external" if self.docker_image else "destructive"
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
                risk=tool_risk,
            )
        ]

    def hooks(self, ctx: RunContext) -> list[Hook]:
        return []

    def prompt_fragment(self) -> str:
        if self.docker_image:
            return (
                f"run_shell her çağrıda tek kullanımlık Docker ({self.docker_image}) "
                f"konteynerinde aktif workspace /workspace olarak bağlı, --network=none, "
                f"--read-only kök, {self.cpus} CPU, {self.memory} RAM ve {self.timeout_s}s zaman aşımıyla çalışır. "
                "Klasör keşfi için shell değil list_dir/search_files kullan."
            )
        return (
            "run_shell host execution modundadır (sandbox değildir, varsayılan kapalıdır). "
            "Klasör keşfi için shell değil list_dir/search_files kullan."
        )
