"""RumiAxis demo_workspace örnek uygulaması."""

from __future__ import annotations


def calculate_discount(price: float, rate: float) -> float:
    """Verilen fiyattan oran kadar indirim düşer (0 <= rate <= 1)."""
    if price < 0 or not (0.0 <= rate <= 1.0):
        raise ValueError("Geçersiz fiyat veya oran")
    return round(price * (1.0 - rate), 2)


def summarize_numbers(values: list[float]) -> dict[str, float]:
    """Sayı listesinin toplamını ve ortalamasını döndürür."""
    if not values:
        return {"count": 0, "total": 0.0, "avg": 0.0}
    total = round(sum(values), 4)
    return {"count": len(values), "total": total, "avg": round(total / len(values), 4)}
