from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_CSV_EXTS = {".csv", ".tsv"}
_JSON_EXTS = {".json", ".jsonl"}
_CODE_EXTS = {
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".yaml",
    ".yml",
    ".toml",
    ".xml",
    ".sql",
    ".html",
    ".css",
    ".sh",
    ".ps1",
    ".c",
    ".cpp",
    ".h",
    ".rs",
    ".go",
    ".java",
}


def detect_artifact_kind(
    path: str,
    content: str,
    *,
    max_fact_chars: int = 120,
) -> str | None:
    """Dosya uzantısı veya içerik yapısına göre artifact türünü döndürür.

    Kısa düz metinler için `None` döndürür (yalnızca 120 krk özet yeterli).
    CSV/JSON/kod çıktıları uzunluktan bağımsız olarak her zaman korunur;
    uzun düz metinler (> max_fact_chars) de kırpılma kaybını önlemek için
    `text` türüyle saklanır.
    """
    ext = Path(path).suffix.lower() if path else ""
    if ext in _CSV_EXTS:
        return "csv"
    if ext in _JSON_EXTS:
        return "json"
    if ext in _CODE_EXTS:
        return "code"

    stripped = content.strip()
    if stripped and stripped[0] in ("{", "["):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, (dict, list)):
                return "json"
        except Exception:
            pass

    lines = [ln for ln in content.splitlines() if ln.strip()]
    if len(lines) >= 2:
        for delim in (",", "\t"):
            first_count = lines[0].count(delim)
            if first_count >= 1 and all(ln.count(delim) == first_count for ln in lines[: min(5, len(lines))]):
                return "csv"

    if len(content) > max_fact_chars:
        return "text"
    return None


def _extract_schema_hint(kind: str, content: str) -> str:
    lines = content.splitlines()
    if kind == "csv":
        for ln in lines:
            if ln.strip():
                return f"başlık: {ln.strip()[:80]}"
    elif kind == "json":
        try:
            data = json.loads(content)
            if isinstance(data, dict):
                keys = list(data.keys())[:6]
                return f"anahtarlar: {', '.join(str(k) for k in keys)}"
            if isinstance(data, list):
                return f"dizi[{len(data)}]"
        except Exception:
            pass
    elif kind == "code":
        defs = re.findall(r"^\s*(?:def|class|function|const|export)\s+([A-Za-z_][A-Za-z0-9_]*)", content, re.M)
        if defs:
            return f"semboller: {', '.join(defs[:5])}"
    return ""


def format_line_slice(
    label: str,
    content: str,
    start_line: int = 1,
    end_line: int = 50,
    max_chars: int = 6000,
) -> str:
    """Metin içeriğinden 1-tabanlı kapsayıcı [start_line, end_line] satır dilimi döndürür."""
    if start_line < 1:
        raise ValueError("start_line en az 1 olmalıdır")
    if end_line < start_line:
        raise ValueError("end_line, start_line değerinden küçük olamaz")

    lines = content.splitlines()
    total_lines = len(lines)
    if total_lines == 0:
        return f"[{label} | boş dosya (0 satır)]"
    if start_line > total_lines:
        return f"[{label} | toplam {total_lines} satır; istenen aralık ({start_line}-{end_line}) dosya dışında]"

    clamped_end = min(end_line, total_lines)
    out_lines: list[str] = []
    used_chars = 0
    shown_end = start_line - 1
    truncated = False

    for line_no in range(start_line, clamped_end + 1):
        formatted = f"L{line_no}: {lines[line_no - 1]}"
        if out_lines and used_chars + len(formatted) + 1 > max_chars:
            truncated = True
            break
        out_lines.append(formatted)
        used_chars += len(formatted) + 1
        shown_end = line_no

    header = f"[{label} | satır {start_line}-{shown_end} / {total_lines}]"
    body = "\n".join(out_lines)
    footer = ""
    if truncated:
        footer = f"\n...[karakter sınırı; devamı için read_lines(path={label!r}, start_line={shown_end + 1}, end_line={min(total_lines, shown_end + 50)})]"
    elif shown_end < total_lines:
        footer = f"\n...[kalan {total_lines - shown_end} satır; devamı için start_line={shown_end + 1}]"
    return f"{header}\n{body}{footer}"


def search_content_lines(
    label: str,
    content: str,
    query: str,
    *,
    regex: bool = False,
    max_matches: int = 30,
    max_chars: int = 6000,
) -> str:
    """Metin içinde satır numaralı arama yapar (varsayılan büyük/küçük harf duyarsız)."""
    if not query:
        raise ValueError("query boş olamaz")
    if max_matches < 1:
        raise ValueError("max_matches en az 1 olmalıdır")

    lines = content.splitlines()
    total_lines = len(lines)
    pattern = re.compile(query, re.IGNORECASE) if regex else None
    needle = query.lower()

    matches: list[str] = []
    total_found = 0
    used_chars = 0
    for idx, line in enumerate(lines, start=1):
        hit = bool(pattern.search(line)) if pattern is not None else (needle in line.lower())
        if not hit:
            continue
        total_found += 1
        if len(matches) < max_matches:
            entry = f"L{idx}: {line}"
            if matches and used_chars + len(entry) + 1 > max_chars:
                continue
            matches.append(entry)
            used_chars += len(entry) + 1

    if total_found == 0:
        return f"[{label} | toplam {total_lines} satır | '{query}' için eşleşme yok]"

    header = f"[{label} | {total_found} eşleşme (gösterilen: {len(matches)}) / {total_lines} satır]"
    body = "\n".join(matches)
    if total_found > len(matches):
        body += f"\n...[{total_found - len(matches)} ek eşleşme kırpıldı; sorguyu daraltın]"
    return f"{header}\n{body}"


@dataclass
class ArtifactRecord:
    artifact_id: str
    path: str
    kind: str
    content: str
    total_lines: int
    total_chars: int
    sha256: str
    summary: str
    schema_hint: str = ""
    written: bool = False

    def to_meta(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "path": self.path,
            "kind": self.kind,
            "total_lines": self.total_lines,
            "total_chars": self.total_chars,
            "sha256": self.sha256,
            "summary": self.summary,
            "schema_hint": self.schema_hint,
            "written": self.written,
        }


class ArtifactStore:
    """Yapısal (CSV/JSON/kod) ve uzun dosya gözlemlerini kesmeden saklayan depo.

    `persist_dir` verildiğinde artifact içeriklerini ve indeksini diske yazar;
    oturum devam ettirildiğinde (resume) önceki artifact referanslarını geri yükler.
    """

    def __init__(self, persist_dir: Path | None = None) -> None:
        self.persist_dir: Path | None = Path(persist_dir).resolve() if persist_dir else None
        self._records: dict[str, ArtifactRecord] = {}
        self._by_path: dict[str, str] = {}
        self._seq: int = 0
        if self.persist_dir is not None:
            self._load_from_disk()

    def _load_from_disk(self) -> None:
        assert self.persist_dir is not None
        idx_path = self.persist_dir / "index.json"
        if not idx_path.is_file():
            return
        try:
            items = json.loads(idx_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(items, list):
            return
        for meta in items:
            if not isinstance(meta, dict):
                continue
            art_id = str(meta.get("artifact_id") or "").strip()
            path = str(meta.get("path") or "").strip()
            if not art_id or not path:
                continue
            data_file = self.persist_dir / f"{art_id}.txt"
            if not data_file.is_file():
                continue
            content = data_file.read_text(encoding="utf-8", errors="replace")
            rec = ArtifactRecord(
                artifact_id=art_id,
                path=path,
                kind=str(meta.get("kind") or "text"),
                content=content,
                total_lines=int(meta.get("total_lines", len(content.splitlines()))),
                total_chars=int(meta.get("total_chars", len(content))),
                sha256=str(meta.get("sha256") or ""),
                summary=str(meta.get("summary") or ""),
                schema_hint=str(meta.get("schema_hint") or ""),
                written=bool(meta.get("written", False)),
            )
            self._records[art_id] = rec
            self._by_path[path] = art_id
            if art_id.startswith("art_"):
                try:
                    self._seq = max(self._seq, int(art_id.split("_", 1)[1]))
                except ValueError:
                    pass

    def _save_to_disk(self, rec: ArtifactRecord) -> None:
        if self.persist_dir is None:
            return
        self.persist_dir.mkdir(parents=True, exist_ok=True)
        (self.persist_dir / f"{rec.artifact_id}.txt").write_text(
            rec.content, encoding="utf-8"
        )
        (self.persist_dir / "index.json").write_text(
            json.dumps(self.list_metadata(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    @staticmethod
    def normalize_id(ref: str) -> str:
        clean = ref.strip()
        if clean.startswith("artifact:"):
            return clean.split(":", 1)[1].strip()
        return clean

    def put(
        self,
        path: str,
        content: str,
        kind: str,
        *,
        max_summary_chars: int = 120,
        written: bool = False,
    ) -> ArtifactRecord:
        existing_id = self._by_path.get(path)
        if existing_id is None:
            self._seq += 1
            artifact_id = f"art_{self._seq:03d}"
            self._by_path[path] = artifact_id
        else:
            artifact_id = existing_id

        summary = " ".join(content.splitlines()).strip()[:max_summary_chars]
        lines = content.splitlines()
        digest = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()[:12]
        rec = ArtifactRecord(
            artifact_id=artifact_id,
            path=path,
            kind=kind,
            content=content,
            total_lines=len(lines),
            total_chars=len(content),
            sha256=digest,
            summary=summary,
            schema_hint=_extract_schema_hint(kind, content),
            written=written,
        )
        self._records[artifact_id] = rec
        self._save_to_disk(rec)
        return rec

    def get(self, ref: str) -> ArtifactRecord | None:
        return self._records.get(self.normalize_id(ref))

    def get_by_path(self, path: str) -> ArtifactRecord | None:
        art_id = self._by_path.get(path)
        return self._records.get(art_id) if art_id else None

    def list_metadata(self) -> list[dict[str, Any]]:
        return [rec.to_meta() for rec in self._records.values()]

    def read_lines(
        self,
        ref: str,
        start_line: int = 1,
        end_line: int = 50,
        max_chars: int = 6000,
    ) -> str:
        rec = self.get(ref)
        if rec is None:
            raise FileNotFoundError(f"Bilinmeyen artifact referansı: {ref}")
        return format_line_slice(
            f"{rec.artifact_id} ({rec.path})",
            rec.content,
            start_line=start_line,
            end_line=end_line,
            max_chars=max_chars,
        )

    def search(
        self,
        ref: str,
        query: str,
        *,
        regex: bool = False,
        max_matches: int = 30,
        max_chars: int = 6000,
    ) -> str:
        rec = self.get(ref)
        if rec is None:
            raise FileNotFoundError(f"Bilinmeyen artifact referansı: {ref}")
        return search_content_lines(
            f"{rec.artifact_id} ({rec.path})",
            rec.content,
            query,
            regex=regex,
            max_matches=max_matches,
            max_chars=max_chars,
        )
