from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass
class Task:
    id: str
    goal: str
    n_steps: int
    setup: Callable[[Path], None]
    verify: Callable[[Path], bool]


def _read(workdir: Path, name: str) -> str:
    p = workdir / name
    return p.read_text(encoding="utf-8").strip() if p.exists() else ""


def sum_task(n: int, seed: int = 0) -> Task:
    nums = [random.Random(seed + i).randint(10, 99) for i in range(n)]

    def setup(w: Path) -> None:
        for i, v in enumerate(nums, 1):
            (w / f"data_{i}.txt").write_text(str(v), encoding="utf-8")

    goal = (
        f"data_1.txt ... data_{n}.txt dosyalarındaki sayıları oku, toplamını calculator ile "
        "hesapla ve yalnızca sonucu total.txt dosyasına yaz."
    )
    return Task(
        id=f"sum_{n}",
        goal=goal,
        n_steps=n + 2,
        setup=setup,
        verify=lambda w: _read(w, "total.txt") == str(sum(nums)),
    )


def chain_task(n: int) -> Task:
    vals = [7]
    for _ in range(n - 1):
        vals.append(vals[-1] * 2 + 1)

    def setup(w: Path) -> None:
        (w / "step_1.txt").write_text("7", encoding="utf-8")

    goal = (
        f"step_1.txt içindeki sayıyı oku. k=2..{n} için sırayla step_k.txt oluştur: içeriği "
        "step_(k-1).txt içindeki sayının 2 katının 1 fazlası olsun. Her dosyaya yalnızca sayıyı yaz."
    )

    def verify(w: Path) -> bool:
        return all(_read(w, f"step_{k}.txt") == str(v) for k, v in enumerate(vals, 1))

    return Task(id=f"chain_{n}", goal=goal, n_steps=2 * n, setup=setup, verify=verify)


def report_task(n: int, seed: int = 0) -> Task:
    words = ["elma", "kitap", "bulut", "nehir", "kalem", "deniz", "taş", "yaprak", "ışık", "kapı"]
    rng = random.Random(seed)
    firsts = [rng.choice(words) for _ in range(n)]

    def setup(w: Path) -> None:
        for i, first in enumerate(firsts, 1):
            (w / f"note_{i}.txt").write_text(f"{first} ve devamında birkaç kelime daha", encoding="utf-8")

    goal = (
        f"note_1.txt ... note_{n}.txt dosyalarını oku. Her dosyanın ilk kelimesini al ve "
        "summary.txt dosyasına her satıra 'note_i: kelime' biçiminde yaz (i = 1..n, sırayla)."
    )
    expected = [f"note_{i}: {f}" for i, f in enumerate(firsts, 1)]
    return Task(
        id=f"report_{n}",
        goal=goal,
        n_steps=n + 2,
        setup=setup,
        verify=lambda w: [line.strip() for line in _read(w, "summary.txt").splitlines() if line.strip()]
        == expected,
    )


def build_suite(lengths: tuple[int, ...] = (3, 5, 8)) -> list[Task]:
    return [t for n in lengths for t in (sum_task(n), chain_task(n), report_task(n))]
