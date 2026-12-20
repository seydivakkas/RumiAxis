# Yerel Doküman Arşivi (`docs/archive/`)

Notion, Confluence ve benzeri şirket bilgi tabanlarının bulut API'leri API anahtarı veya OAuth kaydı gerektirir. RumiAxis **tamamen yerel ve API anahtarsız** çalıştığı için bulut bağlantısı yerine bu yerel arşiv klasörü kullanılır:

1. Notion veya şirket belgelerinizi **Markdown (`.md`)**, **metin (`.txt`)** veya **PDF** olarak dışa aktarıp bu klasöre (`docs/archive/`) bırakın.
2. Sağ panel → **Eklenti** sekmesinden `mcp_docs_archive` eklentisini açtığınızda ajan yalnızca `docs/` dizinini (`@modelcontextprotocol/server-filesystem`) tarayarak belgelerinizde arama ve okuma yapabilir.
3. Yapısal tablo/kayıt araması gerektiğinde dışa aktarılan veriler yerel `data/veri.db` (`mcp_sqlite`) ile de sorgulanabilir.
