from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Callable

from rumiaxis.core.interfaces import BaseHook, LLMClient, RunContext, ToolCall, ToolResult
from rumiaxis.core.recipes import run_recipe_verifications
from rumiaxis.core.registry import ToolRegistry
from rumiaxis.hooks.tracer import TracerHook
from rumiaxis.memory.working import WorkingMemory

AUDIT_SYSTEM = (
    "Sen salt okunur bir denetçisin. Aşağıdaki alt görevin gerçekten tamamlandığını "
    "yalnızca okuma araçlarıyla ortamdan doğrula. Ajanın iddiasına güvenme. "
    'Son yanıtın SADECE şu JSON olsun: {"pass": true/false, "reason": "kısa gerekçe"}'
)

AUDIT_VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "pass": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["pass", "reason"],
}


@dataclass
class Verdict:
    passed: bool
    reason: str
    conclusive: bool = True


class Auditor:
    """Alt görev tamamlandı iddialarını salt okunur araçlarla veya programatik olarak doğrular."""

    def __init__(
        self,
        llm: LLMClient,
        readonly_registry: ToolRegistry,
        max_steps: int = 4,
        programmatic: dict[int, Callable[[], tuple[bool, str]]] | None = None,
        fail_closed: bool = False,
        structured_json: bool = True,
        tracer: TracerHook | None = None,
    ) -> None:
        self.llm = llm
        self.reg = readonly_registry
        self.max_steps = max_steps
        self.programmatic = programmatic or {}
        self.fail_closed = fail_closed
        self.structured_json = structured_json
        self.tracer = tracer

    def _chat_auditor(
        self,
        msgs: list[dict],
        tools: list[dict] | None,
        *,
        step: int = 0,
        response_format: dict | None = None,
    ):
        kwargs: dict = {}
        if response_format is not None:
            kwargs["response_format"] = response_format
        try:
            resp = self.llm.chat(msgs, tools, role="auditor", **kwargs)  # type: ignore[call-arg]
        except TypeError:
            if response_format is not None:
                resp = self.llm.chat(msgs, tools, response_format=response_format)  # type: ignore[call-arg]
            else:
                resp = self.llm.chat(msgs, tools)
        resp.role = "auditor"
        if self.tracer is not None:
            self.tracer.log_llm_completed(step, resp, role="auditor")
        return resp

    def _structured_final_verdict(self, msgs: list[dict], step: int = 0) -> Verdict | None:
        if not self.structured_json:
            return None
        try:
            final_msgs = list(msgs) + [
                {
                    "role": "user",
                    "content": 'Şimdi araç çağırmadan yalnızca {"pass": true/false, "reason": "kısa gerekçe"} JSON kararını ver.',
                }
            ]
            resp = self._chat_auditor(
                final_msgs,
                tools=None,
                step=step,
                response_format=AUDIT_VERDICT_SCHEMA,
            )
            return self._parse(resp.content, fail_closed=self.fail_closed)
        except TypeError:
            # response_format desteklemeyen basit/mock LLMClient'lar için sessizce atla
            return None
        except Exception:
            return None

    def verify(
        self,
        subtask_desc: str,
        claimed_result: str,
        subtask_id: int | None = None,
        step: int = 0,
    ) -> Verdict:
        if subtask_id is not None and subtask_id in self.programmatic:
            ok, why = self.programmatic[subtask_id]()
            return Verdict(passed=bool(ok), reason=str(why), conclusive=True)

        msgs = [
            {"role": "system", "content": AUDIT_SYSTEM},
            {
                "role": "user",
                "content": f"Alt görev: {subtask_desc}\nAjanın iddiası: {claimed_result}",
            },
        ]
        for _ in range(self.max_steps):
            resp = self._chat_auditor(msgs, self.reg.schemas(), step=step)
            if not resp.tool_calls:
                verdict = self._parse(resp.content, fail_closed=self.fail_closed)
                if not verdict.conclusive:
                    msgs.append({"role": "assistant", "content": resp.content})
                    retry_verdict = self._structured_final_verdict(msgs, step=step)
                    if retry_verdict is not None and retry_verdict.conclusive:
                        return retry_verdict
                return verdict
            msgs.append(
                {
                    "role": "assistant",
                    "content": resp.content,
                    "tool_calls": [
                        {"function": {"name": c.name, "arguments": c.arguments}}
                        for c in resp.tool_calls
                    ],
                }
            )
            for call in resp.tool_calls:
                res = self.reg.call(call.name, call.arguments)
                msgs.append(
                    {
                        "role": "tool",
                        "tool_name": call.name,
                        "content": res.to_message_content(),
                    }
                )
        retry_verdict = self._structured_final_verdict(msgs, step=step)
        if retry_verdict is not None and retry_verdict.conclusive:
            return retry_verdict
        return Verdict(
            passed=not self.fail_closed,
            reason="auditor sonuçsuz kaldı",
            conclusive=False,
        )

    @staticmethod
    def _parse(text: str, fail_closed: bool = False) -> Verdict:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            return Verdict(
                passed=not fail_closed,
                reason="auditor çıktısı ayrıştırılamadı",
                conclusive=False,
            )
        try:
            data = json.loads(match.group(0))
            return Verdict(passed=bool(data["pass"]), reason=str(data.get("reason", "")))
        except Exception:
            return Verdict(
                passed=not fail_closed,
                reason="auditor JSON geçersiz",
                conclusive=False,
            )


class AuditorHook(BaseHook):
    """complete_subtask çağrılarını salt okunur denetler; başarısızsa silent_wrong üretir."""

    name = "auditor"

    def __init__(
        self,
        auditor: Auditor,
        wm: WorkingMemory,
        tracer: TracerHook | None = None,
        recipe_verify: list[dict] | None = None,
    ) -> None:
        self.auditor = auditor
        self.wm = wm
        self.tracer = tracer
        self.recipe_verify: list[dict] = list(recipe_verify or [])
        self.last_recipe_verification: dict | None = None
        if self.auditor.tracer is None and tracer is not None:
            self.auditor.tracer = tracer

    def verify_recipe(self, ctx: RunContext) -> tuple[bool, list[dict]]:
        if not self.recipe_verify:
            return True, []
        passed, checks = run_recipe_verifications(ctx.workdir, self.recipe_verify)
        passed_count = sum(1 for c in checks if c.get("passed"))
        self.last_recipe_verification = {
            "passed": passed,
            "passed_count": passed_count,
            "total_count": len(checks),
            "checks": checks,
        }
        if self.tracer:
            self.tracer.log(
                "recipe.verified",
                step=ctx.step,
                passed=passed,
                passed_count=passed_count,
                total_count=len(checks),
                failed_kinds=[c["kind"] for c in checks if not c.get("passed")],
            )
        return passed, checks

    def on_run_end(self, ctx: RunContext, stopped_by: str, wall_s: float = 0.0) -> None:
        if self.recipe_verify and stopped_by == "done" and self.last_recipe_verification is None:
            self.verify_recipe(ctx)

    def after_tool(
        self, ctx: RunContext, call: ToolCall, result: ToolResult
    ) -> ToolResult:
        if not result.ok or call.name != "complete_subtask":
            return result
        if not call.arguments.get("ok", True):
            return result

        sid = call.arguments.get("subtask_id")
        sub = next((t for t in self.wm.state.plan if t.id == sid), None)
        if sub is None:
            return result

        verdict = self.auditor.verify(
            subtask_desc=sub.description,
            claimed_result=str(call.arguments.get("result", "")),
            subtask_id=sid,
            step=ctx.step,
        )
        if self.tracer:
            self.tracer.log(
                "audit",
                step=ctx.step,
                subtask_id=sid,
                passed=verdict.passed,
                reason=verdict.reason,
                conclusive=verdict.conclusive,
            )
        if not verdict.passed:
            sub.status = "open"
            return ToolResult(
                ok=False,
                error_type="silent_wrong",
                error=verdict.reason or "auditor doğrulaması başarısız",
            )

        # Tüm alt görevler tamamlandıysa tarif bazlı deterministik verify kontrollerini çalıştır
        if self.recipe_verify and self.wm.state.plan and all(
            t.status == "done" for t in self.wm.state.plan
        ):
            rec_ok, checks = self.verify_recipe(ctx)
            if not rec_ok:
                sub.status = "open"
                failed_msgs = "; ".join(
                    f"{c['kind']}({c['target']}): {c['detail']}"
                    for c in checks
                    if not c.get("passed")
                )
                return ToolResult(
                    ok=False,
                    error_type="silent_wrong",
                    error=f"Tarif doğrulaması başarısız: {failed_msgs}",
                )
        return result
