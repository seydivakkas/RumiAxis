# RumiAxis — Dosya Arama ve Yerel Anlamsal Arama (RAG) Rehberi

Bu rehber, API anahtarı veya bulut servisi kullanmadan RumiAxis içinde **dosya arama** ve **dosya içi kelime arama** akışını açıklar.

## 1. Dosya Adı / Desen Arama (`@modelcontextprotocol/server-filesystem`)
`configs/full.yaml` içinde tanımlı `mcp_filesystem` sunucusu aynı anda hem dosya okuma hem de dosya arama araçlarını sunar:
- **`mcp_filesystem__search_files`:** İzin verilen `${workspace}` altında glob/isim deseniyle (`*.csv`, `*fatura*`, `*.md`) özyinelemeli dosya bulur (`risk: read_only`).
- **`mcp_filesystem__directory_tree`:** Klasör hiyerarşisini tek çağrıda JSON ağacı olarak çıkarır.

## 2. Dosya İçi Kelime Arama
Küçük yerel modeller (4B/8B, 8K bağlam) tüm dosyaları baştan sona okumak yerine iki adımlı dar arama yapmalıdır:
1. Aday dosyaları `mcp_filesystem__search_files` (veya yerleşik `search_files`) ile bul.
2. Dosya içi anahtar kelime veya düzenli ifade taraması için yerleşik `fs_core` içindeki **`search_in_file`** ve **`read_lines`** araçlarını kullan; yalnızca eşleşen satır aralıklarını bağlama al.

## 3. İleride Yerel Anlamsal Arama (RAG) — ChromaDB
Kelime eşleşmesinin yetmediği yüzlerce sayfalık dokümanlarda, bulut API anahtarı olmadan **yerel ChromaDB** (`chroma-mcp`) eklenebilir:

```yaml
# configs/full.yaml -> mcp_servers altına eklenebilir:
- name: mcp_chroma_rag
  summary: Yerel ChromaDB vektör deposu ile anlamsal (RAG) belge arama
  command: ["uvx", "chroma-mcp", "--client-type", "persistent", "--data-dir", "${root}/experiments/results/chroma_db"]
  tokens_estimate: 680
  default_risk: read_only
```

Böylece tam kelime geçmese bile anlamca yakın paragraflar yerel vektör indeksinden getirilebilir.
