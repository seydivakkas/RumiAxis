from __future__ import annotations

import difflib
import hashlib
from dataclasses import dataclass
from pathlib import Path


def sha256_short(text: str) -> str:
    """UTF-8 metnin ilk 12 karakterlik SHA-256 özetini döndürür."""
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]


def sha256_full(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


@dataclass(frozen=True)
class PatchResult:
    path: str
    before_sha256: str
    after_sha256: str
    replaced_count: int
    total_lines_before: int
    total_lines_after: int
    unified_diff: str

    def summary(self) -> str:
        return (
            f"Yama uygulandı ({self.path}): {self.replaced_count} blok güncellendi, "
            f"satır {self.total_lines_before}→{self.total_lines_after}, "
            f"sha256 {self.before_sha256}→{self.after_sha256}"
        )


def apply_contextual_patch(
    target: Path,
    old_text: str,
    new_text: str,
    *,
    expected_sha256: str = "",
    replace_all: bool = False,
    display_path: str = "",
) -> tuple[str, PatchResult]:
    """Dosyayı baştan sona ezmek yerine bağlam ve hash kontrollü yama hesaplar.

    - `expected_sha256` verilmişse yazma öncesi mevcut dosyanın SHA-256 özetiyle
      eşleşmelidir (en az 6 hex karakterlik ön ek veya tam özet).
    - `old_text` dosyada tam olarak 1 kez geçmelidir (`replace_all=True` hariç);
      aksi halde dosyanın ortasını yanlışlıkla kesmemek için ValueError fırlatılır.
    """
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"Yamalanacak dosya bulunamadı: {display_path or target.name}")
    if not old_text:
        raise ValueError("old_text boş olamaz; yama için benzersiz mevcut bağlam gerekli.")

    current = target.read_text(encoding="utf-8")
    full_before = sha256_full(current)
    short_before = full_before[:12]

    exp = (expected_sha256 or "").strip().lower()
    if exp:
        if len(exp) < 6:
            raise ValueError("expected_sha256 en az 6 hex karakter olmalıdır.")
        if not full_before.startswith(exp):
            raise ValueError(
                f"Hash uyuşmazlığı: beklenen={exp}, mevcut={short_before}. "
                "Dosya değişmiş olabilir; önce dosyayı yeniden okuyun."
            )

    count = current.count(old_text)
    if count == 0:
        raise ValueError(
            "Bağlam bulunamadı: old_text dosya içinde eşleşmedi (dosya değiştirilmedi)."
        )
    if count > 1 and not replace_all:
        raise ValueError(
            f"Belirsiz bağlam: old_text dosya içinde {count} kez geçiyor. "
            "Benzersiz daha geniş satır bağlamı verin."
        )

    if replace_all:
        updated = current.replace(old_text, new_text)
        replaced_count = count
    else:
        updated = current.replace(old_text, new_text, 1)
        replaced_count = 1

    short_after = sha256_short(updated)
    old_lines = current.splitlines(keepends=True)
    new_lines = updated.splitlines(keepends=True)
    label = display_path or target.name
    diff_text = "".join(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{label}",
            tofile=f"b/{label}",
            n=2,
        )
    )
    res = PatchResult(
        path=label,
        before_sha256=short_before,
        after_sha256=short_after,
        replaced_count=replaced_count,
        total_lines_before=len(old_lines),
        total_lines_after=len(new_lines),
        unified_diff=diff_text,
    )
    return updated, res
