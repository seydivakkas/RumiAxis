from __future__ import annotations

import concurrent.futures
import email.utils
import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any

from rumiaxis.core.extensions import Extension
from rumiaxis.core.interfaces import Hook, RunContext
from rumiaxis.core.registry import ToolSpec

_USER_AGENT = "RumiAxis/2.0 (local-agent; official-api-client)"
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SECRET_QUERY_RE = re.compile(
    r"(-----BEGIN\s+[A-Z ]*PRIVATE KEY-----|"
    r"\bsk-[A-Za-z0-9_-]{16,}\b|"
    r"\bgh[pousr]_[A-Za-z0-9]{20,}\b|"
    r"\bAIza[0-9A-Za-z_-]{20,}\b|"
    r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b)",
    re.IGNORECASE,
)


def _http_get_text(
    url: str,
    *,
    timeout: float = 8.0,
    headers: dict[str, str] | None = None,
) -> str:
    hdrs = {"User-Agent": _USER_AGENT, "Accept": "application/json, application/xml, text/xml, */*"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    *,
    timeout: float = 8.0,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    hdrs = {
        "User-Agent": _USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if headers:
        hdrs.update(headers)
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _clean_text(raw: str, max_len: int = 200) -> str:
    txt = html.unescape(_HTML_TAG_RE.sub(" ", raw or ""))
    txt = re.sub(r"\s+", " ", txt).strip()
    if len(txt) > max_len:
        return txt[: max_len - 1].rstrip() + "…"
    return txt


def _parse_rss_date(raw: str | None) -> tuple[str, float]:
    if not raw:
        return "", 0.0
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%d"), dt.timestamp()
    except Exception:
        return "", 0.0


def _parse_iso_date(raw: str | None) -> tuple[str, float]:
    if not raw:
        return "", 0.0
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%d"), dt.timestamp()
    except Exception:
        return raw[:10], 0.0


def _fetch_google_news_rss(
    query: str,
    *,
    lang: str,
    region: str,
    limit: int = 4,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    url = (
        "https://news.google.com/rss/search?"
        + urllib.parse.urlencode(
            {
                "q": query,
                "hl": lang,
                "gl": region,
                "ceid": f"{region}:{lang.split('-')[0]}",
            }
        )
    )
    xml_text = _http_get_text(url, timeout=timeout)
    root = ET.fromstring(xml_text)
    out: list[dict[str, Any]] = []
    source_tag = f"Google News ({region})"
    # Google News RSS her zaman kronolojik sırada gelmez; ilk 15 öğeyi tarayıp
    # en güncel tarihli olanları öne alalım.
    for item in root.findall(".//item")[: max(15, limit * 3)]:
        title = _clean_text(item.findtext("title") or "", max_len=160)
        if not title:
            continue
        link = (item.findtext("link") or "").strip()
        date_str, ts = _parse_rss_date(item.findtext("pubDate"))
        src_el = item.find("source")
        pub_name = _clean_text(src_el.text if src_el is not None and src_el.text else "", max_len=40)
        out.append(
            {
                "title": title,
                "snippet": f"Kaynak: {pub_name}" if pub_name else "",
                # news.google.com/rss/articles/... yönlendirme URL'leri 180+ karakter ham base64 olup
                # 4B modelin 8K bağlamını boşa doldurur; yalnızca temiz kaynak URL'lerini tut.
                "url": "" if "news.google.com/rss/articles/" in link else link,
                "date": date_str,
                "ts": ts,
                "source": source_tag,
                "kind": "news",
            }
        )
    out.sort(key=lambda x: float(x.get("ts") or 0.0), reverse=True)
    return out[:limit]


def _fetch_wikipedia_search(
    query: str,
    *,
    lang: str = "en",
    limit: int = 2,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    url = (
        f"https://{lang}.wikipedia.org/w/api.php?"
        + urllib.parse.urlencode(
            {
                "action": "query",
                "list": "search",
                "srsearch": query,
                "srlimit": str(limit),
                "format": "json",
            }
        )
    )
    data = json.loads(_http_get_text(url, timeout=timeout))
    out: list[dict[str, Any]] = []
    for hit in data.get("query", {}).get("search", [])[:limit]:
        title = _clean_text(hit.get("title") or "", max_len=120)
        if not title:
            continue
        date_str, ts = _parse_iso_date(hit.get("timestamp"))
        slug = urllib.parse.quote(title.replace(" ", "_"))
        out.append(
            {
                "title": title,
                "snippet": _clean_text(hit.get("snippet") or "", max_len=190),
                "url": f"https://{lang}.wikipedia.org/wiki/{slug}",
                "date": date_str,
                "ts": ts,
                "source": f"Wikipedia ({lang.upper()})",
                "kind": "wiki",
            }
        )
    return out


def _fetch_hn_algolia(
    query: str,
    *,
    limit: int = 3,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    url = (
        "https://hn.algolia.com/api/v1/search?"
        + urllib.parse.urlencode({"query": query, "tags": "story", "hitsPerPage": str(limit)})
    )
    data = json.loads(_http_get_text(url, timeout=timeout))
    out: list[dict[str, Any]] = []
    for hit in data.get("hits", [])[:limit]:
        title = _clean_text(hit.get("title") or "", max_len=150)
        if not title:
            continue
        date_str, ts = _parse_iso_date(hit.get("created_at"))
        item_url = hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID', '')}"
        pts = hit.get("points") or 0
        out.append(
            {
                "title": title,
                "snippet": f"HN puanı: {pts}",
                "url": item_url,
                "date": date_str,
                "ts": ts,
                "source": "Hacker News",
                "kind": "tech",
            }
        )
    return out


def _fetch_github_search(
    query: str,
    *,
    limit: int = 3,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    url = (
        "https://api.github.com/search/repositories?"
        + urllib.parse.urlencode({"q": query, "sort": "updated", "per_page": str(limit)})
    )
    data = json.loads(
        _http_get_text(
            url,
            timeout=timeout,
            headers={"Accept": "application/vnd.github+json"},
        )
    )
    out: list[dict[str, Any]] = []
    for item in data.get("items", [])[:limit]:
        full_name = str(item.get("full_name") or "").strip()
        if not full_name:
            continue
        date_str, ts = _parse_iso_date(item.get("pushed_at") or item.get("updated_at"))
        desc = _clean_text(item.get("description") or "", max_len=160)
        stars = item.get("stargazers_count", 0)
        out.append(
            {
                "title": full_name,
                "snippet": f"★{stars} — {desc}" if desc else f"★{stars}",
                "url": str(item.get("html_url") or ""),
                "date": date_str,
                "ts": ts,
                "source": "GitHub",
                "kind": "code",
            }
        )
    return out


def _fetch_optional_configured_api(
    query: str,
    *,
    max_results: int = 6,
    timeout: float = 8.0,
) -> list[dict[str, Any]] | None:
    """Kullanıcı isterse TAVILY_API_KEY, BRAVE_API_KEY veya SEARXNG_URL tanımlayabilir."""
    tavily_key = os.environ.get("TAVILY_API_KEY", "").strip()
    if tavily_key:
        data = _http_post_json(
            "https://api.tavily.com/search",
            {
                "api_key": tavily_key,
                "query": query,
                "max_results": max_results,
                "search_depth": "basic",
            },
            timeout=timeout,
        )
        return [
            {
                "title": _clean_text(r.get("title") or "", 150),
                "snippet": _clean_text(r.get("content") or "", 200),
                "url": str(r.get("url") or ""),
                "date": str(r.get("published_date") or "")[:10],
                "ts": 0.0,
                "source": "Tavily",
                "kind": "web",
            }
            for r in data.get("results", [])[:max_results]
        ]

    brave_key = os.environ.get("BRAVE_API_KEY", "").strip()
    if brave_key:
        url = "https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode(
            {"q": query, "count": str(max_results)}
        )
        data = json.loads(
            _http_get_text(
                url,
                timeout=timeout,
                headers={"X-Subscription-Token": brave_key},
            )
        )
        return [
            {
                "title": _clean_text(r.get("title") or "", 150),
                "snippet": _clean_text(r.get("description") or "", 200),
                "url": str(r.get("url") or ""),
                "date": str(r.get("page_age") or "")[:10],
                "ts": 0.0,
                "source": "Brave",
                "kind": "web",
            }
            for r in data.get("web", {}).get("results", [])[:max_results]
        ]

    searx_url = os.environ.get("SEARXNG_URL", "").strip().rstrip("/")
    if searx_url:
        url = f"{searx_url}/search?" + urllib.parse.urlencode({"q": query, "format": "json"})
        data = json.loads(_http_get_text(url, timeout=timeout))
        return [
            {
                "title": _clean_text(r.get("title") or "", 150),
                "snippet": _clean_text(r.get("content") or "", 200),
                "url": str(r.get("url") or ""),
                "date": str(r.get("publishedDate") or "")[:10],
                "ts": 0.0,
                "source": "SearXNG",
                "kind": "web",
            }
            for r in data.get("results", [])[:max_results]
        ]

    return None


def _dedupe_and_rank(items: list[dict[str, Any]], max_results: int) -> list[dict[str, Any]]:
    seen: set[str] = set()
    news_and_tech: list[dict[str, Any]] = []
    wiki_items: list[dict[str, Any]] = []
    other_items: list[dict[str, Any]] = []

    for item in items:
        norm = re.sub(r"[^a-z0-9çğıöşü]+", "", (item.get("title") or "").lower())[:72]
        if not norm or norm in seen:
            continue
        seen.add(norm)
        kind = item.get("kind", "")
        if kind == "wiki":
            wiki_items.append(item)
        elif kind in ("news", "tech"):
            news_and_tech.append(item)
        else:
            other_items.append(item)

    news_and_tech.sort(key=lambda x: float(x.get("ts") or 0.0), reverse=True)
    wiki_items.sort(key=lambda x: float(x.get("ts") or 0.0), reverse=True)

    # En güncel haber/teknoloji sonuçlarını öne al, en fazla 2 Wikipedia özetini ekle
    selected: list[dict[str, Any]] = []
    news_quota = max(1, max_results - min(len(wiki_items), 2) - min(len(other_items), 1))
    selected.extend(news_and_tech[:news_quota])
    selected.extend(wiki_items[:2])
    selected.extend(other_items[:2])
    if len(selected) < max_results:
        rest = news_and_tech[news_quota:] + wiki_items[2:] + other_items[2:]
        selected.extend(rest[: max_results - len(selected)])
    return selected[:max_results]


class WebSearchExtension(Extension):
    """API anahtarsız, resmi açık uçlardan canlı haber, ansiklopedi ve teknoloji araması."""

    name = "web_search"
    summary = (
        "API anahtarsız canlı web & haber araması "
        "(Google News RSS TR/EN, Wikipedia, Hacker News, GitHub; opsiyonel Brave/Tavily/SearXNG)"
    )
    always_active = False

    def __init__(self, *, timeout_s: float = 8.0) -> None:
        self.timeout_s = float(timeout_s)

    def tools(self, ctx: RunContext) -> list[ToolSpec]:
        def web_search(
            query: str,
            max_results: int = 6,
            topic: str = "general",
        ) -> str:
            cleaned_q = (query or "").strip()
            if not cleaned_q:
                raise ValueError("Arama sorgusu boş olamaz.")
            if _SECRET_QUERY_RE.search(cleaned_q):
                raise PermissionError(
                    "Güvenlik engeli: Arama sorgusu gizli anahtar/token deseni içeriyor."
                )
            limit = max(1, min(int(max_results or 6), 10))
            today = datetime.now().strftime("%Y-%m-%d")

            # 1) Kullanıcı opsiyonel resmi arama API anahtarı tanımladıysa önce onu kullan
            try:
                configured = _fetch_optional_configured_api(
                    cleaned_q, max_results=limit, timeout=self.timeout_s
                )
            except Exception:
                configured = None
            if configured:
                return self._format_results(cleaned_q, today, configured[:limit], errors=[])

            # 2) Varsayılan: resmi, anahtarsız, bot-engelsiz açık kaynakları paralel sorgula
            low_q = cleaned_q.lower()
            want_code = (
                topic == "code"
                or "github" in low_q
                or "repo" in low_q
                or "kütüphane" in low_q
            )

            tasks: list[tuple[str, Any]] = [
                (
                    "gnews_tr",
                    lambda: _fetch_google_news_rss(
                        cleaned_q, lang="tr", region="TR", limit=4, timeout=self.timeout_s
                    ),
                ),
                (
                    "gnews_en",
                    lambda: _fetch_google_news_rss(
                        cleaned_q, lang="en-US", region="US", limit=4, timeout=self.timeout_s
                    ),
                ),
                (
                    "wiki_tr",
                    lambda: _fetch_wikipedia_search(
                        cleaned_q, lang="tr", limit=2, timeout=self.timeout_s
                    ),
                ),
                (
                    "wiki_en",
                    lambda: _fetch_wikipedia_search(
                        cleaned_q, lang="en", limit=2, timeout=self.timeout_s
                    ),
                ),
                (
                    "hn",
                    lambda: _fetch_hn_algolia(cleaned_q, limit=3, timeout=self.timeout_s),
                ),
            ]
            if want_code:
                tasks.append(
                    (
                        "github",
                        lambda: _fetch_github_search(cleaned_q, limit=3, timeout=self.timeout_s),
                    )
                )

            collected: list[dict[str, Any]] = []
            errors: list[str] = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as pool:
                fut_map = {pool.submit(fn): name for name, fn in tasks}
                for fut in concurrent.futures.as_completed(fut_map):
                    name = fut_map[fut]
                    try:
                        collected.extend(fut.result() or [])
                    except Exception as exc:
                        errors.append(f"{name}: {type(exc).__name__}")

            if not collected and not want_code:
                try:
                    collected.extend(
                        _fetch_github_search(cleaned_q, limit=3, timeout=self.timeout_s)
                    )
                except Exception as exc:
                    errors.append(f"github: {type(exc).__name__}")

            if not collected and len(errors) >= len(tasks):
                raise RuntimeError(
                    "Canlı web arama kaynaklarına ulaşılamadı (ağ bağlantısı kapalı olabilir): "
                    + ", ".join(errors)
                )

            ranked = _dedupe_and_rank(collected, limit)
            return self._format_results(cleaned_q, today, ranked, errors=errors)

        def wiki_summary(title: str, lang: str = "tr") -> str:
            cleaned = (title or "").strip()
            if not cleaned:
                raise ValueError("Wikipedia başlığı boş olamaz.")
            langs = [lang.lower()] if lang.lower() in ("tr", "en") else ["tr", "en"]
            if "en" not in langs:
                langs.append("en")
            last_err: Exception | None = None
            for code in langs:
                slug = urllib.parse.quote(cleaned.replace(" ", "_"))
                url = f"https://{code}.wikipedia.org/api/rest_v1/page/summary/{slug}"
                try:
                    data = json.loads(_http_get_text(url, timeout=self.timeout_s))
                    extract = _clean_text(data.get("extract") or "", max_len=1200)
                    page_url = (
                        data.get("content_urls", {}).get("desktop", {}).get("page")
                        or f"https://{code}.wikipedia.org/wiki/{slug}"
                    )
                    ts = str(data.get("timestamp") or "")[:10]
                    return (
                        f"Wikipedia ({code.upper()}) — {data.get('title', cleaned)} "
                        f"(güncelleme: {ts or 'bilinmiyor'})\n"
                        f"{extract}\nURL: {page_url}"
                    )
                except Exception as exc:
                    last_err = exc
            raise RuntimeError(f"Wikipedia özeti alınamadı ({cleaned}): {last_err}")

        return [
            ToolSpec(
                name="web_search",
                description=(
                    "Güncel haber, yeni teknoloji/model sürümleri ve genel bilgiler için "
                    "API anahtarsız canlı web araması yapar (Google News RSS TR/EN, Wikipedia, "
                    "Hacker News, GitHub). Güncel bir olay sorulduğunda mutlaka önce bunu çağır."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": (
                                "Kısa ve öz 2-4 anahtar kelime (örn. 'Google Gemini yeni model' veya 'Google Gemini'); "
                                "uzun cümle veya gereksiz dolgu fiil (çıktı/sürüm vb.) ekleme."
                            ),
                        },
                        "max_results": {
                            "type": "integer",
                            "description": "Döndürülecek azami sonuç sayısı (1-10, varsayılan 6).",
                        },
                        "topic": {
                            "type": "string",
                            "enum": ["general", "news", "code"],
                            "description": "Arama odağı (varsayılan: general).",
                        },
                    },
                    "required": ["query"],
                },
                fn=web_search,
                risk="read_only",
            ),
            ToolSpec(
                name="wiki_summary",
                description="Belirli bir Wikipedia başlığının güncel özetini resmi REST API ile getirir.",
                parameters={
                    "type": "object",
                    "properties": {
                        "title": {
                            "type": "string",
                            "description": "Wikipedia makale başlığı (örn. 'Google Gemini').",
                        },
                        "lang": {
                            "type": "string",
                            "enum": ["tr", "en"],
                            "description": "Dil kodu (tr veya en, varsayılan tr).",
                        },
                    },
                    "required": ["title"],
                },
                fn=wiki_summary,
                risk="read_only",
            ),
        ]

    @staticmethod
    def _format_results(
        query: str,
        today: str,
        items: list[dict[str, Any]],
        *,
        errors: list[str],
    ) -> str:
        if not items:
            return (
                f"Canlı web araması ({today}) '{query}' için sonuç döndürmedi. "
                "Sorguyu daha kısa veya İngilizce anahtar kelimelerle yeniden deneyebilirsin."
            )
        lines = [f"Güncel web arama sonuçları (bugün: {today}, sorgu: '{query}'):"]
        for idx, it in enumerate(items, 1):
            date_tag = it.get("date") or "tarihsiz"
            src = it.get("source") or "Web"
            title = it.get("title") or ""
            snippet = it.get("snippet") or ""
            url = it.get("url") or ""
            body = f"[{date_tag} | {src}] {title}"
            if snippet:
                body += f" — {snippet}"
            if url:
                body += f" ({url})"
            lines.append(f"{idx}. {body}")
        if errors:
            lines.append(f"(Not: Bazı ikincil kaynaklar yanıt vermedi: {', '.join(errors)})")
        return "\n".join(lines)

    def hooks(self, ctx: RunContext) -> list[Hook]:
        return []

    def prompt_fragment(self) -> str:
        return (
            "Canlı web araması aktif (`web_search`, `wiki_summary`). "
            "Güncel olaylar, yeni çıkan modeller, tarihli haberler veya emin olmadığın "
            "güncel bilgiler sorulduğunda eski eğitim verisine dayanma—önce `web_search` çağır "
            "ve cevabını dönen güncel tarihli sonuçlara dayandır."
        )
