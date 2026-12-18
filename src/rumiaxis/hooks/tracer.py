from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from rumiaxis.core.interfaces import BaseHook, LLMResponse, RunContext, ToolCall, ToolResult

# Ham prompt, dosya içeriği ve araç argümanlarının telemetriye sızmasını önleyen yasaklı anahtarlar
_FORBIDDEN_TELEMETRY_KEYS = frozenset(
    {"content", "messages", "prompt", "arguments", "output", "guidance"}
)


def hash_arguments(arguments: dict[str, Any] | None) -> str:
    """Ham argüman değerlerini yazmadan tekrar tespiti için kısa özet üretir."""
    try:
        encoded = json.dumps(arguments or {}, sort_keys=True, ensure_ascii=False).encode("utf-8")
    except Exception:
        encoded = repr(arguments).encode("utf-8", errors="replace")
    return hashlib.sha256(encoded).hexdigest()[:12]


class TracerHook(BaseHook):
    """Yapılandırılmış, gizlilik korumalı telemetri izleyici (trace_{run_id}.jsonl).

    Ortak şema: {run_id, seq, step, event, ts, ...}
    Ham prompt, dosya içeriği ve araç argümanları JSONL'ye asla yazılmaz.
    """

    name = "tracer"

    def __init__(
        self,
        out_dir: Path | str = "experiments/results/traces",
        run_id: str = "run",
        on_emit: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.run_id = run_id
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.out_dir / f"trace_{self.run_id}.jsonl"
        self.on_emit = on_emit
        self._seq = 0
        self._lock = threading.Lock()
        self._load_existing_seq()

    def _load_existing_seq(self) -> None:
        if not self.path.exists():
            return
        max_seq = 0
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                max_seq = max(max_seq, int(rec.get("seq", 0)))
            except Exception:
                continue
        self._seq = max_seq

    def log(self, event: str, step: int = 0, **data: Any) -> dict[str, Any]:
        safe_data = {
            k: v for k, v in data.items() if k not in _FORBIDDEN_TELEMETRY_KEYS
        }
        with self._lock:
            self._seq += 1
            rec: dict[str, Any] = {
                "event": event,
                "run_id": self.run_id,
                "seq": self._seq,
                "step": step,
                "ts": time.time(),
                **safe_data,
            }
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if self.on_emit is not None:
            self.on_emit(rec)
        return rec

    def log_llm_completed(
        self, step: int, response: LLMResponse, role: str | None = None
    ) -> dict[str, Any]:
        eff_role = role or getattr(response, "role", "agent") or "agent"
        load_ns = int(getattr(response, "load_duration_ns", 0) or 0)
        pe_ns = int(getattr(response, "prompt_eval_duration_ns", 0) or 0)
        ev_ns = int(getattr(response, "eval_duration_ns", 0) or 0)
        gen_tps = float(getattr(response, "generation_tps", 0.0) or 0.0)
        return self.log(
            "llm.completed",
            step=step,
            role=eff_role,
            latency_ms=int(round(response.latency_s * 1000)),
            prompt_tokens=int(response.prompt_tokens),
            completion_tokens=int(response.completion_tokens),
            load_duration_ms=int(round(load_ns / 1e6)),
            prompt_eval_duration_ms=int(round(pe_ns / 1e6)),
            eval_duration_ms=int(round(ev_ns / 1e6)),
            generation_tps=gen_tps,
            tool_call_count=len(response.tool_calls),
        )

    def log_tool_completed(
        self,
        step: int,
        call: ToolCall,
        result: ToolResult,
        *,
        retry: bool = False,
    ) -> dict[str, Any]:
        return self.log(
            "tool.completed",
            step=step,
            tool=call.name,
            arg_hash=hash_arguments(call.arguments),
            ok=bool(result.ok),
            status="ok" if result.ok else "error",
            error_type=str(result.error_type or ""),
            latency_ms=int(round(result.latency_s * 1000)),
            retry=bool(retry),
        )

    def log_path_policy_decision(
        self,
        step: int,
        *,
        tool: str,
        action: str,
        decision: str,
        mount: str,
        mode: str,
        reason: str,
        path_hash: str,
    ) -> dict[str, Any]:
        return self.log(
            "path_policy_decision",
            step=step,
            tool=tool,
            action=action,
            decision=decision,
            mount=mount,
            mode=mode,
            reason=reason,
            path_hash=path_hash,
        )

    def log_sandbox_completed(
        self,
        step: int,
        *,
        mode: str,
        docker_image: str = "",
        exit_code: int = 0,
        duration_ms: int = 0,
        timed_out: bool = False,
        cpu_limit: str = "host",
        memory_limit: str = "host",
        pids_limit: int = 0,
        network: str = "host",
        read_only_rootfs: bool = False,
        ro_mounts_count: int = 0,
        stdout_bytes: int = 0,
        stderr_bytes: int = 0,
        redacted_secrets: int = 0,
    ) -> dict[str, Any]:
        return self.log(
            "sandbox.completed",
            step=step,
            mode=mode,
            docker_image=docker_image,
            exit_code=int(exit_code),
            duration_ms=int(duration_ms),
            timed_out=bool(timed_out),
            cpu_limit=cpu_limit,
            memory_limit=memory_limit,
            pids_limit=int(pids_limit),
            network=network,
            read_only_rootfs=bool(read_only_rootfs),
            ro_mounts_count=int(ro_mounts_count),
            stdout_bytes=int(stdout_bytes),
            stderr_bytes=int(stderr_bytes),
            redacted_secrets=int(redacted_secrets),
        )

    def on_run_start(self, ctx: RunContext, max_steps: int = 15) -> None:
        ctx.metadata["tracer"] = self
        self.log("run.started", step=0, max_steps=max_steps)

    def on_run_end(self, ctx: RunContext, stopped_by: str, wall_s: float = 0.0) -> None:
        self.log(
            "run.completed",
            step=ctx.step,
            stopped_by=stopped_by,
            steps=ctx.step,
            prompt_tokens=ctx.prompt_tokens,
            completion_tokens=ctx.completion_tokens,
            wall_ms=int(round(wall_s * 1000)),
        )

    def after_llm(self, ctx: RunContext, response: LLMResponse) -> None:
        self.log_llm_completed(ctx.step, response)

    def before_tool(self, ctx: RunContext, call: ToolCall) -> ToolCall | ToolResult:
        self.log(
            "tool.started",
            step=ctx.step,
            tool=call.name,
            arg_hash=hash_arguments(call.arguments),
        )
        return call

    def after_tool(self, ctx: RunContext, call: ToolCall, result: ToolResult) -> ToolResult:
        self.log_tool_completed(ctx.step, call, result, retry=False)
        return result
