from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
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


def verify_json_output_consistency(workdir: Path, rel_path: str) -> tuple[bool, str]:
    """Yazılan JSON dosyasının geçerliliğini ve genel aritmetik/kanıt tutarlılığını 0 tokenla doğrular.

    Not: Görev cevap anahtarı (ground-truth) kullanmaz; yalnızca yapısal geçerlilik,
    genel muhasebe özdeşlikleri ve referans verilen kaynak dosyaların varlığını kontrol eder.
    """
    base = Path(workdir).resolve()
    cand = (base / rel_path).resolve()
    if base not in cand.parents and cand != base:
        return False, f"Geçersiz dosya yolu: {rel_path}"
    if not cand.is_file():
        return False, f"Dosya bulunamadı: {rel_path}"

    try:
        data = json.loads(cand.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, f"Geçersiz JSON ({rel_path}): {exc}"

    if not isinstance(data, dict):
        return True, f"Geçerli JSON ({rel_path})"

    errors: list[str] = []

    # Genel mutabakat/muhasebe alanları varsa iç tutarlılığı kontrol et (ground-truth sızdırmadan)
    recon_keys = {"gross_sales", "approved_refunds", "vip_damaged_credit", "net_revenue"}
    if recon_keys.intersection(data.keys()):
        missing_k = sorted(recon_keys - set(data.keys()))
        if missing_k:
            errors.append(f"Eksik sayısal alanlar: {', '.join(missing_k)}")
        else:
            bad_types = [
                k for k in sorted(recon_keys)
                if isinstance(data[k], (bool, list, dict)) or data[k] is None
            ]
            if bad_types:
                errors.append(
                    f"Şu alanlar liste/nesne değil sayı (int/float) olmalıdır: {', '.join(bad_types)}. "
                    "Toplamları calculator aracıyla hesaplayıp sayı olarak yaz."
                )
            else:
                try:
                    gs = float(data["gross_sales"])
                    ar = float(data["approved_refunds"])
                    vc = float(data["vip_damaged_credit"])
                    nr = float(data["net_revenue"])
                    expected_nr = gs - ar - vc
                    if abs(nr - expected_nr) > 1e-4:
                        errors.append(
                            f"Aritmetik tutarsızlık: net_revenue ({nr}) != "
                            f"gross_sales({gs}) - approved_refunds({ar}) - vip_damaged_credit({vc}) = {expected_nr}. "
                            "Toplamları calculator aracıyla doğrula."
                        )
                except (TypeError, ValueError):
                    errors.append("Sayısal mutabakat alanları sayı (float/int) olmalıdır")

        ev = data.get("evidence")
        if "evidence" in data:
            if not isinstance(ev, list) or not ev:
                errors.append("evidence alanı boş olmayan bir liste olmalıdır")
            else:
                seen_rids: set[str] = set()
                sum_ref = 0.0
                sum_cred = 0.0
                has_numeric_ev = True
                for idx, entry in enumerate(ev):
                    if not isinstance(entry, dict):
                        errors.append(f"evidence[{idx}] bir JSON nesnesi olmalıdır")
                        has_numeric_ev = False
                        continue
                    rid = str(entry.get("refund_id") or "").strip().upper()
                    if rid:
                        if rid in seen_rids:
                            errors.append(f"evidence içinde çift refund_id: {rid} (tekilleştirilmelidir)")
                        seen_rids.add(rid)
                    src = str(entry.get("source") or "").strip()
                    if src and not (base / src).is_file():
                        errors.append(f"evidence[{idx}] kaynak dosyası bulunamadı: {src}")
                    try:
                        if "applied_refund" in entry:
                            sum_ref += float(entry["applied_refund"])
                        if "vip_credit" in entry:
                            sum_cred += float(entry["vip_credit"])
                    except (TypeError, ValueError):
                        has_numeric_ev = False
                if has_numeric_ev and "approved_refunds" in data:
                    try:
                        ar = float(data["approved_refunds"])
                        if abs(sum_ref - ar) > 1e-4:
                            errors.append(
                                f"Kanıt iade toplamı ({sum_ref}) approved_refunds ({ar}) ile uyuşmuyor"
                            )
                    except (TypeError, ValueError):
                        pass
                if has_numeric_ev and "vip_damaged_credit" in data:
                    try:
                        vc = float(data["vip_damaged_credit"])
                        if abs(sum_cred - vc) > 1e-4:
                            errors.append(
                                f"Kanıt VIP kredi toplamı ({sum_cred}) vip_damaged_credit ({vc}) ile uyuşmuyor"
                            )
                    except (TypeError, ValueError):
                        pass

    if errors:
        return False, "; ".join(errors)
    return True, f"Deterministik JSON tutarlılık doğrulaması geçti ({rel_path})"


class AuditorHook(BaseHook):
    """Alt görev ve yazılan JSON/tarif çıktılarını deterministik öncelikli olarak denetler.

    Küçük yerel modellerde (4B/8B) aynı modeli tekrarlı hakem yapmanın yarattığı
    token şişmesi ve kendi kendine çelişme (self-rejection) riskini azaltmak için:
    - Yazılan .json çıktılarında 0-token deterministik tutarlılık kontrolü çalıştırır.
    - `deterministic_only=True` modunda LLM hakem döngüsü başlatmaz.
    - LLM hakem açıkken dahi `max_audits_per_run` tavanı uygular.
    """

    name = "auditor"

    def __init__(
        self,
        auditor: Auditor,
        wm: WorkingMemory,
        tracer: TracerHook | None = None,
        recipe_verify: list[dict] | None = None,
        *,
        deterministic_only: bool = False,
        max_audits_per_run: int = 3,
        verify_json_writes: bool = True,
    ) -> None:
        self.auditor = auditor
        self.wm = wm
        self.tracer = tracer
        self.recipe_verify: list[dict] = list(recipe_verify or [])
        self.deterministic_only = bool(deterministic_only)
        self.max_audits_per_run = max(1, int(max_audits_per_run))
        self.verify_json_writes = bool(verify_json_writes)
        self.audit_count: int = 0
        self.last_recipe_verification: dict | None = None
        if self.auditor.tracer is None and tracer is not None:
            self.auditor.tracer = tracer

    def on_run_start(self, ctx: RunContext, max_steps: int = 15) -> None:
        self.audit_count = 0
        self.last_recipe_verification = None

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
        if not result.ok:
            return result

        # 1) Deterministik JSON çıktı kontrolü (0 LLM token!)
        if self.verify_json_writes and call.name in ("write_file", "apply_patch"):
            rel_path = str(call.arguments.get("path") or "").strip()
            if rel_path.lower().endswith(".json"):
                ok, reason = verify_json_output_consistency(ctx.workdir, rel_path)
                if self.tracer:
                    self.tracer.log(
                        "audit",
                        step=ctx.step,
                        subtask_id=0,
                        passed=ok,
                        reason=reason,
                        conclusive=True,
                        mode="deterministic_json",
                    )
                if not ok:
                    return ToolResult(
                        ok=False,
                        error_type="tool_logic",
                        error=f"Deterministik JSON doğrulaması başarısız ({rel_path}): {reason}. Hesaplamaları düzeltip dosyayı tekrar yaz.",
                        latency_s=result.latency_s,
                    )
            return result

        if call.name != "complete_subtask":
            return result
        if not call.arguments.get("ok", True):
            return result

        sid = call.arguments.get("subtask_id")
        sub = next((t for t in self.wm.state.plan if t.id == sid), None)
        if sub is None:
            return result

        # 2) Programatik veya deterministik-öncelikli doğrulama
        has_prog = sid is not None and sid in self.auditor.programmatic
        if has_prog:
            verdict = self.auditor.verify(
                subtask_desc=sub.description,
                claimed_result=str(call.arguments.get("result", "")),
                subtask_id=sid,
                step=ctx.step,
            )
        elif self.deterministic_only:
            verdict = Verdict(
                passed=True,
                reason="deterministik mod: ara alt görev kabul edildi (dosya/verify doğrulaması aktif)",
                conclusive=True,
            )
        elif self.audit_count >= self.max_audits_per_run:
            verdict = Verdict(
                passed=True,
                reason=f"denetim bütçe tavanına ({self.max_audits_per_run}) ulaşıldı; ek LLM hakem çağrısı atlandı",
                conclusive=True,
            )
        else:
            self.audit_count += 1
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
                mode="deterministic" if (has_prog or self.deterministic_only) else "llm",
            )
        if not verdict.passed:
            sub.status = "open"
            return ToolResult(
                ok=False,
                error_type="silent_wrong",
                error=verdict.reason or "auditor doğrulaması başarısız",
            )

        # 3) Tüm alt görevler tamamlandıysa tarif bazlı deterministik verify kontrollerini çalıştır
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
