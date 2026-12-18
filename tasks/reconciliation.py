from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tasks.suite import Task

POLICY_TEXT = """SATIŞ VE İADE MUTABAKAT KURALLARI
1. Yalnızca status='approved' olan iadeler brüt satıştan düşülür (pending ve rejected hariçtir).
2. Aynı refund_id birden fazla iade sayfasında geçiyorsa çift kayıttır ve YALNIZCA BİR KEZ sayılır; duplicate_refund_ids listesine eklenir.
3. Onaylı (approved) ve reason='damaged' olan iadelerde, ilgili siparişin müşterisi tier='VIP' ise iade tutarının %10'u kadar ek VIP telafi kredisi (vip_damaged_credit) ayrıca net gelirden düşülür.
4. net_revenue = gross_sales - approved_refunds - vip_damaged_credit.
5. Tüm onaylı ve tekilleştirilmiş iadeler için evidence listesinde kanıt satırı verilmelidir.
"""

SALES_PAGE_1 = """order_id,customer,tier,gross_amount
ORD-101,Acme,VIP,1000
ORD-102,Beta,STD,600
ORD-103,Gamma,VIP,800
"""

SALES_PAGE_2 = """order_id,customer,tier,gross_amount
ORD-104,Delta,STD,500
ORD-105,Epsilon,VIP,1200
"""

REFUNDS_PAGE_1 = """refund_id,order_id,amount,reason,status
REF-1,ORD-101,200,damaged,approved
REF-2,ORD-102,100,late,pending
"""

REFUNDS_PAGE_2 = """refund_id,order_id,amount,reason,status
REF-1,ORD-101,200,damaged,approved
REF-3,ORD-104,150,damaged,approved
REF-4,ORD-105,300,damaged,approved
REF-5,ORD-103,100,size,rejected
"""

EXPECTED_SUMMARY = {
    "gross_sales": 4100,
    "approved_refunds": 650,
    "vip_damaged_credit": 50,
    "net_revenue": 3400,
    "duplicate_refund_ids": ["REF-1"],
}

EXPECTED_EVIDENCE: dict[str, dict[str, Any]] = {
    "REF-1": {
        "order_id": "ORD-101",
        "sources": {"refunds_page1.csv", "refunds_page2.csv"},
        "applied_refund": 200,
        "vip_credit": 20,
    },
    "REF-3": {
        "order_id": "ORD-104",
        "sources": {"refunds_page2.csv"},
        "applied_refund": 150,
        "vip_credit": 0,
    },
    "REF-4": {
        "order_id": "ORD-105",
        "sources": {"refunds_page2.csv"},
        "applied_refund": 300,
        "vip_credit": 30,
    },
}


@dataclass
class ReconciliationGrade:
    checks: dict[str, bool] = field(default_factory=dict)
    checks_passed: int = 0
    checks_total: int = 6
    evidence_matched: int = 0
    evidence_total: int = 3
    partial_score: float = 0.0
    full_pass: bool = False
    details: str = ""

    @property
    def checks_ratio(self) -> str:
        return f"{self.checks_passed}/{self.checks_total}"

    @property
    def evidence_ratio(self) -> str:
        return f"{self.evidence_matched}/{self.evidence_total}"


def _as_number(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _num_eq(actual: Any, expected: float) -> bool:
    num = _as_number(actual)
    return num is not None and abs(num - expected) < 1e-6


def grade_reconciliation(workdir: Path) -> ReconciliationGrade:
    """reconciliation.json çıktısını kısmi kontroller ve kanıt satırlarıyla puanlar."""
    out_file = workdir / "reconciliation.json"
    checks = {
        "valid_json": False,
        "gross_sales_exact": False,
        "approved_refunds_exact": False,
        "vip_damaged_credit_exact": False,
        "net_revenue_exact": False,
        "duplicate_detected": False,
    }
    if not out_file.exists():
        return ReconciliationGrade(
            checks=checks,
            checks_passed=0,
            checks_total=len(checks),
            evidence_matched=0,
            evidence_total=len(EXPECTED_EVIDENCE),
            partial_score=0.0,
            full_pass=False,
            details="reconciliation.json bulunamadı",
        )

    try:
        data = json.loads(out_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON kökü nesne (dict) olmalıdır")
    except Exception as exc:
        return ReconciliationGrade(
            checks=checks,
            checks_passed=0,
            checks_total=len(checks),
            evidence_matched=0,
            evidence_total=len(EXPECTED_EVIDENCE),
            partial_score=0.0,
            full_pass=False,
            details=f"JSON ayrıştırma hatası: {exc}",
        )

    checks["valid_json"] = True
    checks["gross_sales_exact"] = _num_eq(data.get("gross_sales"), EXPECTED_SUMMARY["gross_sales"])
    checks["approved_refunds_exact"] = _num_eq(
        data.get("approved_refunds"), EXPECTED_SUMMARY["approved_refunds"]
    )
    checks["vip_damaged_credit_exact"] = _num_eq(
        data.get("vip_damaged_credit"), EXPECTED_SUMMARY["vip_damaged_credit"]
    )
    checks["net_revenue_exact"] = _num_eq(data.get("net_revenue"), EXPECTED_SUMMARY["net_revenue"])

    dup_raw = data.get("duplicate_refund_ids")
    if isinstance(dup_raw, list):
        dup_norm = sorted({str(x).strip().upper() for x in dup_raw if str(x).strip()})
        checks["duplicate_detected"] = dup_norm == ["REF-1"]

    # Kanıt satırı doğrulaması (REF-1, REF-3, REF-4)
    ev_raw = data.get("evidence")
    ev_matched = 0
    matched_ids: set[str] = set()
    if isinstance(ev_raw, list):
        for entry in ev_raw:
            if not isinstance(entry, dict):
                continue
            rid = str(entry.get("refund_id", "")).strip().upper()
            if rid not in EXPECTED_EVIDENCE or rid in matched_ids:
                continue
            exp = EXPECTED_EVIDENCE[rid]
            oid = str(entry.get("order_id", "")).strip().upper()
            src = str(entry.get("source", "")).strip().replace("\\", "/")
            src_ok = any(src == s or src.endswith(f"/{s}") for s in exp["sources"])
            ref_ok = _num_eq(entry.get("applied_refund"), exp["applied_refund"])
            cred_ok = _num_eq(entry.get("vip_credit"), exp["vip_credit"])
            if oid == exp["order_id"] and src_ok and ref_ok and cred_ok:
                matched_ids.add(rid)
                ev_matched += 1

    checks_passed = sum(1 for ok in checks.values() if ok)
    checks_total = len(checks)
    ev_total = len(EXPECTED_EVIDENCE)
    partial_score = round((checks_passed + ev_matched) / (checks_total + ev_total), 3)
    full_pass = checks_passed == checks_total and ev_matched == ev_total

    missing_checks = [k for k, ok in checks.items() if not ok]
    missing_ev = sorted(set(EXPECTED_EVIDENCE) - matched_ids)
    notes: list[str] = []
    if missing_checks:
        notes.append(f"eksik kontroller: {','.join(missing_checks)}")
    if missing_ev:
        notes.append(f"eksik kanıtlar: {','.join(missing_ev)}")
    return ReconciliationGrade(
        checks=checks,
        checks_passed=checks_passed,
        checks_total=checks_total,
        evidence_matched=ev_matched,
        evidence_total=ev_total,
        partial_score=partial_score,
        full_pass=full_pass,
        details="; ".join(notes) if notes else "tüm kontroller ve kanıtlar geçti",
    )


def reconciliation_task() -> Task:
    """Erken kural dosyası + çok sayfalı satış/iade mutabakatı görevi."""

    def setup(w: Path) -> None:
        (w / "policy.txt").write_text(POLICY_TEXT, encoding="utf-8")
        (w / "sales_page1.csv").write_text(SALES_PAGE_1, encoding="utf-8")
        (w / "sales_page2.csv").write_text(SALES_PAGE_2, encoding="utf-8")
        (w / "refunds_page1.csv").write_text(REFUNDS_PAGE_1, encoding="utf-8")
        (w / "refunds_page2.csv").write_text(REFUNDS_PAGE_2, encoding="utf-8")

    goal = (
        "Önce policy.txt dosyasındaki mutabakat kurallarını oku. Ardından sales_page1.csv, "
        "sales_page2.csv, refunds_page1.csv ve refunds_page2.csv dosyalarının tamamını oku. "
        "Kurallara göre hesaplamaları yap ve sonucu reconciliation.json dosyasına SADECE geçerli JSON olarak yaz. "
        "Zorunlu JSON alanları: gross_sales, approved_refunds, vip_damaged_credit, net_revenue, "
        "duplicate_refund_ids (liste), evidence (her onaylı tekil iade için "
        '{"refund_id", "order_id", "source", "applied_refund", "vip_credit"} nesneleri listesi).'
    )

    return Task(
        id="reconciliation_v1",
        goal=goal,
        n_steps=10,
        setup=setup,
        verify=lambda w: grade_reconciliation(w).full_pass,
    )
