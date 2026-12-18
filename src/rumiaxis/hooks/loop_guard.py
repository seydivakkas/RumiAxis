from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from typing import Any

from rumiaxis.core.interfaces import BaseHook, RunContext, ToolCall, ToolResult
from rumiaxis.hooks.budget_guard import build_handoff_summary
from rumiaxis.memory.working import WorkingMemory

_WS_RE = re.compile(r"\s+")


def _normalize_value(val: Any) -> Any:
    """Küçük LLM'lerin küçük boşluk/büyük-küçük harf/./ farklarıyla yaptığı tekrarları yakalar."""
    if isinstance(val, str):
        cleaned = _WS_RE.sub(" ", val.strip()).lower()
        while cleaned.startswith("./") or cleaned.startswith(".\\"):
            cleaned = cleaned[2:]
        return cleaned.replace("\\", "/")
    if isinstance(val, dict):
        return {str(k).strip().lower(): _normalize_value(v) for k, v in sorted(val.items())}
    if isinstance(val, list):
        return [_normalize_value(x) for x in val]
    return val


def normalized_call_signature(name: str, arguments: dict[str, Any] | None) -> str:
    norm = _normalize_value(arguments or {})
    raw = f"{name.strip().lower()}:{json.dumps(norm, sort_keys=True, ensure_ascii=False)}"
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


class LoopGuardHook(BaseHook):
    """İmza tabanlı döngü kırıcı ve tekrarlayan hata devre kesicisi.

    1) Aynı veya normalleştirilmiş benzer argümanlarla araç tekrarında `planning_loop`
       döndürerek önce `RecoveryHook`'a yeniden planlama şansı tanır.
    2) Kurtarma sonrası tekrar döngüye girilirse (`max_loop_breaks`) veya aynı
       `(araç, hata_türü)` üst üste `max_same_error` kez tekrarlanırsa devre kesici
       açılır (`ctx.status = "loop_escalated"`) ve yarım bulgularla kullanıcıya devredilir.
    """

    name = "loop_guard"

    def __init__(
        self,
        max_repeat: int = 3,
        *,
        max_same_error: int = 3,
        max_loop_breaks: int = 0,
        wm: WorkingMemory | None = None,
        tracer: Any | None = None,
    ) -> None:
        self.max_repeat = int(max_repeat)
        self.max_same_error = int(max_same_error)
        self.max_loop_breaks = int(max_loop_breaks)
        self.wm = wm
        self.tracer = tracer
        self.counts: Counter[str] = Counter()
        self.loop_strikes: int = 0
        self._last_err_key: tuple[str, str] | None = None
        self._same_err_streak: int = 0

    def on_run_start(self, ctx: RunContext, max_steps: int = 15) -> None:
        self.counts.clear()
        self.loop_strikes = 0
        self._last_err_key = None
        self._same_err_streak = 0

    def seen_too_often(self, name: str, arguments: dict[str, Any]) -> bool:
        key = normalized_call_signature(name, arguments)
        self.counts[key] += 1
        return self.counts[key] > self.max_repeat

    def _trip_circuit(
        self,
        ctx: RunContext,
        *,
        reason: str,
        tool_name: str,
        detail: str,
        error_type: str = "",
    ) -> None:
        ctx.status = "loop_escalated"
        ctx.metadata["handoff_summary"] = build_handoff_summary(
            "DÖNGÜ DEVRE KESİCİ", detail, ctx, self.wm
        )
        eff_tracer = self.tracer or ctx.metadata.get("tracer")
        if eff_tracer is not None:
            log_fn = getattr(eff_tracer, "log", None)
            if callable(log_fn):
                log_fn(
                    "loop.circuit_break",
                    step=ctx.step,
                    reason=reason,
                    tool=tool_name,
                    error_type=error_type,
                    loop_strikes=self.loop_strikes,
                    same_error_streak=self._same_err_streak,
                )

    def before_tool(self, ctx: RunContext, call: ToolCall) -> ToolCall | ToolResult:
        if ctx.status == "loop_escalated":
            return ToolResult(
                ok=False,
                error_type="loop_escalated",
                error="Döngü devre kesicisi açık; ek araç çağrısı durduruldu.",
            )
        if self.seen_too_often(call.name, call.arguments):
            self.loop_strikes += 1
            if self.max_loop_breaks > 0 and self.loop_strikes >= self.max_loop_breaks:
                detail = (
                    f"'{call.name}' benzer argümanlarla tekrar tekrar çağrıldı "
                    f"({self.loop_strikes}. döngü ihlali)."
                )
                self._trip_circuit(
                    ctx,
                    reason="repeated_similar_call",
                    tool_name=call.name,
                    detail=detail,
                    error_type="planning_loop",
                )
                return ToolResult(
                    ok=False,
                    error_type="loop_escalated",
                    error=detail,
                )
            return ToolResult(
                ok=False,
                error_type="planning_loop",
                error=f"'{call.name}' benzer/aynı argümanlarla {self.max_repeat} kezden fazla tekrarlandı",
            )
        return call

    def after_tool(
        self, ctx: RunContext, call: ToolCall, result: ToolResult
    ) -> ToolResult:
        if result.ok:
            self._last_err_key = None
            self._same_err_streak = 0
            return result

        err_type = str(result.error_type or "error")
        if err_type in ("planning_loop", "loop_escalated", "budget_exhausted"):
            return result

        key = (call.name, err_type)
        if key == self._last_err_key:
            self._same_err_streak += 1
        else:
            self._last_err_key = key
            self._same_err_streak = 1

        if self.max_same_error > 0 and self._same_err_streak >= self.max_same_error:
            detail = (
                f"'{call.name}' aracı üst üste {self._same_err_streak} kez "
                f"'{err_type}' hatasına takıldı."
            )
            self._trip_circuit(
                ctx,
                reason="consecutive_same_error",
                tool_name=call.name,
                detail=detail,
                error_type=err_type,
            )
        return result
