from __future__ import annotations

from app import calculate_discount, summarize_numbers


def test_calculate_discount() -> None:
    assert calculate_discount(100.0, 0.20) == 80.0
    assert calculate_discount(50.0, 0.0) == 50.0


def test_summarize_numbers() -> None:
    res = summarize_numbers([10.0, 20.0, 30.0])
    assert res["count"] == 3
    assert res["total"] == 60.0
    assert res["avg"] == 20.0
