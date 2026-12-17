![license](https://img.shields.io/badge/license-All%20Rights%20Reserved-red?style=flat-square)
![python](https://img.shields.io/badge/python-3.10%2B-3776AB?style=flat-square)
![tests](https://img.shields.io/badge/pytest-44%2F44%20passed-34D399?style=flat-square)
![ollama](https://img.shields.io/badge/Ollama-qwen3.5%3A4b%20%7C%208GB%20VRAM-22D3EE?style=flat-square)
![ux](https://img.shields.io/badge/UI-v2%20Goose%20UX%20%2B%20TUI-818CF8?style=flat-square)

# RumiAxis v2 — Yerel Küçük LLM'ler İçin Modüler Ajan Harness'ı ve Goose UX Arayüzü

> **Kısa Özet:** RumiAxis, internet veya dev bulut sunucuları gerektirmeden, sıradan bir ev bilgisayarında (**8 GB ekran kartı**) çalışan küçük bir yapay zekâyı (**`qwen3.5:4b`**) **planlı, unutmayan, kendi hatasını yakalayan ve tehlikeli bir iş yapmadan önce size soran güvenilir bir dijital çırağa** dönüştüren modüler bir yerel ajan sistemidir. **Mini-SWE-agent** sadeliğini, **Pi** modülerliğini (`Hook` + `SessionTree`) ve **Block Goose** kullanıcı deneyimini birleştirir.

---

## Canlı Demo (Tüm Sayfalar ve Özellikler)

![RumiAxis v2 Canlı Demo GIF](docs/screenshots/rumiaxis_demo.gif)

---

## 1. RumiAxis Nedir? (5 Yaşındaki Birine Anlatır Gibi — ELI5)

Bir marangoz atölyesi hayal edin. Atölyede çok hevesli ama **küçük bir masası olan** genç bir çırak çalışıyor:

- **Küçük Masa (`8K Bağlam / 8.192 token`):** Çırağın masasına aynı anda sadece birkaç kâğıt sığar. Masaya 50 sayfa kâğıt ve 40 tane alet yığarsanız masa taşar, çırak şaşırır ve hata yapar.
- **Küçük Beyin ama Evde Çalışıyor (`qwen3.5:4b` · 8 GB VRAM):** Dev bir fabrikadaki (bulut API) pahalı ustayı kiralamak yerine, kendi evinizin atölyesinde ücretsiz ve verilerinizi dışarı sızdırmadan çalışan bir çırak kullanıyorsunuz.

Tek başına bu çırak bazen unutkan olabilir, bir dosya okurken kapı kilitli çıkarsa (zaman aşımı) pes edip eksik hesap yapabilir ya da işi yarım bırakıp *"Bitti!"* diyebilir.

**RumiAxis, bu çırağın etrafına kurduğumuz "akıllı atölye düzeni"dir (Agent Harness):**

| Gerçek Hayattaki Karşılığı | RumiAxis'teki Adı | Ne İşe Yarar? |
|---|---|---|
| **Çırağın çalışma rutini** | `AgentLoop` | Görevi alır, düşünür, alet kullanır, sonucu görür ve bitene kadar devam eder. |
| **İhtiyaç oldukça açılan alet çantası** | `ExtensionManager` *(Aşamalı Yükleme)* | Bütün aletleri masaya yığmaz. Temel aletler (`fs_core`, `memory_fts`) masadadır; kabuk komutu (`shell_sandbox`) veya Git (`mcp_git`) sadece gerektiğinde çıkarılır. |
| **Çırağın 3 ayrı defteri** | `3 Katmanlı Bellek` | **1) Çalışma Belleği:** O anki görev ve okunan dosyaların kısa notları. **2) FTS5 Kalıcı Defter:** Oturumlar arası unutulmaması gereken kurallar. **3) Episodik Günlük:** *"Geçen hafta benzer bir işte şu hatayı yaptım, bir daha yapmayayım"* dersleri. |
| **Görev kontrol listesi** | `HTNPlanner` | Büyük işi küçük adımlara böler; alt adımlar bitince ana görev otomatik "tamam" olur. |
| **Zaman makinesi (Silmeden geri sarma)** | `SessionTree` | Çırak yanlış bir yola girerse eski yolu çöpe atmaz; temiz bir noktaya geri dönüp yeni bir dal açar. |
| **Acil durum reflekscisi** | `LoopGuardHook` + `RecoveryHook` | Aynı hatada takılıp kalırsa durdurur; geçici bir arızada (`TimeoutError`) otomatik tekrar dener (`RETRY_SAME`), yine olmazsa planı yeniler (`REPLAN`) veya size sorar (`ESCALATE`). |
| **Sert ama adil ustabaşı (Kontrolör)** | `AuditorHook` + `CodeVerifierHook` | Çırak *"Bitti!"* dediğinde inanmaz; dosyayı bizzat okur, Python koduysa sözdizimini (`py_compile`) kontrol eder. Emin olamazsa **asla geçer not vermez (`fail-closed`)**. |
| **Kırmızı güvenlik kilidi** | `WebSocketBridge` *(Onay Kartı)* | Çırak bilgisayarda komut çalıştırmak (`run_shell`) istediğinde durur, ekranda sarı bir kart açar ve **sizin izninizi** bekler. |

---

## 2. Projeyi Nasıl Yürüttük? (Adım Adım Hikâye)

Bu proje sadece "kod yazıp bırakma" şeklinde değil, **inşa et → gerçek modelle dene → hatayı izlerden yakala → düzelt → tekrar ölç** bilimsel döngüsüyle yürütüldü:

### Aşama 1 — Çekirdeği Kurma ve Temizleme
- Modüler RumiAxis Python çekirdeği (`AgentLoop`, `SessionTree`, `ExtensionManager`, `HTNPlanner`, 3 katmanlı SQLite bellek, kurtarma ve denetçi hook'ları) proje köküne kuruldu.
- Çekirdekteki sözdizimi hatası (`htn.py`) giderildi, Windows için kabuk komutu (`shell_sandbox`) uyumluluğu eklendi ve yerel Ollama modeli için `think: false` hız/bütçe ayarı eklendi.

### Aşama 2 — Goose UX Web Arayüzünü Gerçek Motora Bağlama
- Sadece tasarım maketi olan HTML arayüzü, **FastAPI + çift yönlü WebSocket** (`src/rumiaxis/frontends/server.py` ve `src/rumiaxis/frontends/web_bridge.py`) ile gerçek Python motoruna bağlandı.
- Güvenlik için sunucu yalnızca `127.0.0.1` (sizin bilgisayarınız) üzerinde çalışır.
- Hiçbir rahatsız edici tarayıcı penceresi (`alert`/`confirm`/`prompt`) kullanılmadan, tüm onay ve yönlendirme kartları sohbet akışının içine yerleştirildi.
- `uv` / `uvx` ile canlı `mcp-server-git` köprüsü (14 Git aracı), bilgisayardan dosya yükleme (`POST /api/files/upload`), canlı bellek araması (`GET /api/memory/{tier}`) ve dinamik ablasyon koşulu değiştirme eklendi.

### Aşama 3 — Gerçek Tarayıcıda Canlı Duman Testi
Gerçek `qwen3.5:4b` modeli ve canlı tarayıcı üzerinden 4 kritik senaryo tek tek tıklandı ve **0 JavaScript hatasıyla** doğrulandı:
1. **Tarif + Canlı Token Ölçer:** *"Dosya Özetleme"* tarifi tek tıkla çalıştırıldı; üstteki 8K bağlam sayacı `568 / 8.192` → `1.421 / 8.192` olarak gerçek token ile güncellendi.
2. **Güvenlik Kilidi (Reddet & İzin Ver):** `shell_sandbox` açıldı; `run_shell` istendiğinde sarı onay kartı çıktı. **Reddet** denildiğinde ajan durdu (`permission_denied`); ikinci denemede **İzin Ver** denildiğinde komut çalışıp gerçek çıktısını döndürdü.
3. **Zaman Makinesi (`SessionTree`):** Eski bir düğüm seçilip **"Bu düğümden dallan"** tıklandı; eski geçmiş silinmeden yeni dal (`branch_summary`) açıldı.
4. **Bellek Araması:** `Episodik` ve `FTS5` sekmelerinde anahtar kelime yazılarak canlı SQLite araması doğrulandı.

### Aşama 4 — İlk Pilot Deneyi (`n=3`, 45 Koşu) ve 2 Kritik Keşif
Sistemi sadece *"çalışıyor gibi görünüyor"* diyerek bırakmadık; 3 farklı görev ailesinde (`sum`, `chain`, `report`) bilerek arızalar (`transient` zaman aşımı, `silent_drop` sessiz yazma kaybı) enjekte ederek **45 gerçek koşu** yaptık.

Deney izlerini (`trace_*.jsonl`) satır satır okuduğumuzda iki harika bulgu yakaladık:
1. **Unutulan İlk Not:** Masa taşmasın diye eski mesajları temizleyen budayıcı (`WorkingMemoryHook`), ilk adımlarda okunan dosya içeriğini de siliyordu; çırak final dosyayı yazarken ilk okuduğu kelimeyi unutabiliyordu.
2. **Fazla İyi Niyetli Kontrolör (`fail-open`):** Küçük 4B model denetçi rolündeyken bazen düzgün JSON üretemiyordu. Eski kod *"Anlamadım ama herhalde doğrudur"* deyip geçer not veriyordu.

### Aşama 5 — İki Cerrahi İyileştirme ve İkinci Büyük Deney (`n=5, 8`, 90 Koşu)
Yakalanan iki sorunu tam kaynağından çözdük:
1. **Notları Masaya Yapıştır (`capture_read_facts`):** Çırak bir dosyayı okuduğunda veya yazdığında, sistem o içeriğin kısa özetini (`dosya[note_1.txt] = ...`) otomatik olarak sabit olgular listesine ekler. Eski sohbet silinse bile o bilgi hep gözünün önünde kalır.
2. **Sıkı Kontrolör (`structured_json` + `fail_closed`):** Denetçi geçerli JSON vermezse sistem ona kesin şemalı (`format: JSON Schema`) ikinci bir şans verir; hâlâ emin olamazsa **asla geçer not vermez (`passed=False`)**.

Ardından çok daha uzun ve zor görevlerle (`n=5` ve `n=8`, **90 gerçek koşu**) deneyi tekrarladık. Sonuç çarpıcıydı:

| Ne Oldu? | Yardımsız Çırak (`baseline`) | Tam RumiAxis (`full`) |
|---|---:|---:|
| **Zaman aşımı arızasında başarı (`transient`)** | **%16,7** *(1/6 — neredeyse hep battı)* | **%100,0** *(6/6 — hepsini kurtardı!)* |
| **Sessiz yazma kaybında başarı (`silent_drop`)** | %100,0 *(6/6)* | **%100,0** *(6/6)* |
| **Genel başarı (`18` zor görev)** | %72,2 *(13/18)* | **%94,4** *(17/18)* |
| **"Bitti" deyip yanlış yapma (`false_completion`)** | **5 kez** | **0 kez (SIFIR!)** |

> Kalan tek başarısız koşuda (`chain_8`) bile RumiAxis sessizce yanlış dosya üretmek yerine dürüstçe durup **`escalated`** (insana devretme) bildirimi verdi. Ayrıca tüm otomatik test paketi **44/44** geçti.

---

## 3. Arayüz Haritası ve Tüm Sayfaların Tanıtımı

Uygulamayı açtığınızda (`http://127.0.0.1:8765`) koyu temalı, göz yormayan ve **3 ana sayfadan** oluşan bir ekran görürsünüz.

### Sabit Üst Bar (Her Sayfada Görünür)
- **Sol:** Sol menüyü gizle/göster butonu, RumiAxis logosu ve `v2 · Goose UX` rozeti.
- **Orta (3 Sayfa Sekmesi):**
  1. **Goose Çalışma Alanı** *(Günlük sohbet ve görev yürütme)*
  2. **Terminal TUI** *(Klavye/komut sevenler için terminal görünümü)*
  3. **Mimari & Ablasyon** *(Hangi güvenlik/bellek katmanının açık olduğunu canlı değiştirme)*
- **Sağ:**
  - **Canlı Bağlantı Rozeti:** Yeşil **Bağlı**, sarı **Yeniden bağlanıyor** (bağlantı koparsa exponential backoff ile otomatik tekrar dener), kırmızı **Ollama kapalı**.
  - **8K Bağlam Göstergesi:** Çırağın masasının ne kadarının dolu olduğunu gösterir (ör. `1.421 / 8.192`). Doluluk %70'i geçerse çubuk sarı-kırmızı uyarı rengine döner.
  - **Sağ Denetçi Butonu:** Sağdaki röntgen panelini açıp kapatır.

---

### Sayfa 1: Goose Çalışma Alanı (3 Bölmeli Ana Ekran)

| Tek Tık Tarif & 8K Bağlam Sayacı | Satır İçi Risk Onay Kartı (`exec_or_external`) |
|---|---|
| ![Tarif ve 8K Bağlam](docs/screenshots/recipe_run.png) | ![Risk Onay Kartı](docs/screenshots/goose_approval.png) |

| Onay Sonrası Canlı Çıktı & Çalışma Alanı | `SessionTree` Dallanma ("Bu düğümden dallan") |
|---|---|
| ![Goose Çalışma Alanı](docs/screenshots/goose_workspace.png) | ![SessionTree Dallanma](docs/screenshots/session_tree_branching.png) |

1. **Sol Bölme — Oturumlar ve Tarifler (Kenar Çubuğu):**
   - **`+ Yeni Görev Başlat`:** Temiz bir oturum açar.
   - **Oturumlarda Ara & Liste:** Geçmiş sohbetleriniz burada durur; tıklayınca anında eski oturuma dönersiniz.
   - **Tarifler (Recipes):** `configs/recipes/*.yaml` altından yüklenir; tek tıkla hazır görev şablonunu yazma kutusuna doldurur (*Kod Yaz & Test Et*, *Hata Analiz Raporu*, *Dosya Özetleme*).
   - **Alt Durum Çubuğu:** Ollama bağlantısı, `8 GB VRAM`, `Workspace: ./workspace` ve kaç eklentinin açık olduğu (`2/4 eklenti`).

2. **Orta Bölme — Sohbet Akışı ve Yazma Kutusu:**
   - **İnce Üst Şerit:** Oturum başlığı, canlı durum rozeti (`hazır`, `çalışıyor`, `onay bekliyor`, `tamam`), tıklanabilir **HTN ilerleme çubuğu**, **Hata Enjekte Et** (dayanıklılık testi için yapay arıza tetikler) ve **Sıfırla** butonu.
   - **Sohbet Akışı:**
     - Sizin mesajlarınız sağda (cyan balon).
     - Asistanın cevapları solda.
     - **Araç Kartları (Açılır-Kapanır):** Çırağın her hareketi (`read_file`, `write_file`, `run_shell`, `AuditorHook`, `RecoveryHook`, `CodeVerifierHook`) yeşil/sarı/kırmızı kompakt bir kart olarak düşer. Tıklarsanız tam giriş (`args`) ve çıkış (`out`) detayını görürsünüz.
   - **Satır İçi Onay / Eskalasyon Kartları:** Riskli bir komut geldiğinde sohbetin içinde sarı **Onay Gerekiyor** kartı açılır (**Oturumda İzin Ver**, **İzin Ver**, **Reddet**). Ajan çok zorlanırsa kırmızı **Eskalasyon** kartı açılır ve sizden kısa yönlendirme ister.
   - **Yüzen Yazma Kutusu (Alt Kısım):**
     - **Bağlam** butonu: Tıklayınca **Bilgisayardan Dosya Yükle** (`POST /api/files/upload`) veya `workspace/` içindeki mevcut dosyaları seçip mesaja çip olarak ekleme imkânı verir.
     - **Model Seçici:** Ollama'daki yerel modeller (`qwen3.5:4b`, `qwen2.5:7b`, `gemma4:12b` vb.) otomatik listelenir.
     - **İzin Modu:** `Smart Approve` *(varsayılan: okumaya otomatik izin, kabuk komutuna onay)*, `Otonom` *(her şeye izin)* veya `Salt Sohbet` *(araçsız düz sohbet)*.
     - **`/plan` ve `/audit` kısayolları** + **Gönder** (`Enter` gönderir, `Shift+Enter` alt satıra iner).

3. **Sağ Bölme — Denetçi Röntgen Paneli (4 Sekme):**
   - **HTN:** Görevin alt adımlarını ağaç olarak gösterir; tıklayarak adımları manuel açık/tamam yapabilirsiniz.
   - **Ağaç (`SessionTree`):** Oturumun tüm dallarını gösterir. Başarısız dallar üstü çizili kırmızı görünür. Herhangi bir düğüme tıklayıp **"Bu düğümden dallan"** diyerek geçmiş bir noktadan yeni deneme başlatabilirsiniz.
   - **Bellek:** `Çalışma`, `FTS5` ve `Episodik` alt sekmeleri + canlı arama kutusu (`GET /api/memory/{tier}?q=...`).
   - **Eklenti:** `fs_core` (kilitli/temel), `memory_fts`, `shell_sandbox` ve `mcp_git` anahtarları. Bir eklentiyi açıp kapattığınızda üstteki **8K Bağlam** göstergesi anında güncellenir.

![3 Katmanlı Bellek Canlı Arama](docs/screenshots/memory_search.png)

---

### Sayfa 2: Terminal TUI & Sayfa 3: Mimari & Canlı Ablasyon

| Sayfa 2: Terminal TUI (`RichTuiBridge`) | Sayfa 3: Mimari & Canlı Ablasyon Kumandası |
|---|---|
| ![Terminal TUI](docs/screenshots/terminal_tui.png) | ![Mimari ve Ablasyon](docs/screenshots/architecture_ablation.png) |

- **Terminal TUI:** Klasik terminal hissini sevenler için `RichTuiBridge` tarzı renkli kutularla çalışan pencere. Üstteki hızlı butonlar veya alttaki `RumiAxis>` satırından `/plan`, `/ext`, `/tree`, `/audit` komutlarını ya da doğrudan yeni bir görevi çalıştırabilirsiniz.
- **Mimari & Ablasyon:** Üstte RumiAxis'in 3 ilham kaynağını (Mini-SWE-agent, Pi, Goose) özetleyen 3 kart; altta **canlı ablasyon kumandası** (`baseline`, `stateful`, `no_audit`, `full (Faz 17+28+41)`). Bir koşula tıkladığınızda yalnızca tablo değil, **aktif oturumun gerçek çalışma profili de anında o koşula geçer!** Böylece aynı görevi "yardımsız (`baseline`)" ve "tam zırhlı (`full`)" olarak canlı kıyaslayabilirsiniz.

---

## 4. Perde Arkasında Ne Oluyor? (Baştan Sona Akış)

Siz **"Gönder"** butonuna bastığınız anda saniye saniye şu akış gerçekleşir:

```mermaid
flowchart TD
    U["1. Kullanıcı Görev Yazar (+ Dosya Bağlamı / Tarif)"] --> API["2. FastAPI Sunucusu (127.0.0.1:8765)"]
    API --> TREE["3. SessionTree'ye Kullanıcı Düğümü Eklenir"]
    TREE --> EPI["4. Episodik Bellekten Benzer Geçmiş Dersler Çekilir"]
    EPI --> LOOP["5. AgentLoop + Yerel Ollama (qwen3.5:4b)"]
    LOOP -->|"Araç Çağırmak İstiyor"| GUARD["6. LoopGuard & Risk Kontrolü"]
    GUARD -->|"Riskli Komut (exec_or_external)"| ASK["7. WebSocketBridge -> Ekranda Sarı Onay Kartı"]
    ASK -->|"Reddet"| DENY["permission_denied -> Ajan Güvenli Yola Geçer"]
    ASK -->|"İzin Ver / Oturumda İzin Ver"| EXEC["8. Araç Çalışır (fs_core / shell_sandbox / mcp_git)"]
    GUARD -->|"Güvenli Araç"| EXEC
    EXEC --> HOOKS["9. Hook Zinciri: CodeVerifier -> Auditor (fail-closed) -> Recovery -> WorkingMemory (Olgu Koruması) -> Checkpoint"]
    HOOKS -->|"Hata / Ret"| RETRY["Otomatik RETRY_SAME, İpucu veya SessionTree.checkout Dallanma"]
    RETRY --> LOOP
    HOOKS -->|"Başarılı"| WS["10. WebSocket ile Canlı Ekran & 8K Sayaç Güncellenir"]
    WS --> LOOP
    LOOP -->|"Görev Bitti (Araç Yok)"| DONE["11. Nihai Yanıt + Episodik Belleğe Ders Kaydı"]
```

---

## 5. Kurulum ve İlk 3 Dakika Kullanım Rehberi

### Kurulum
```bash
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux / macOS:     source .venv/bin/activate

pip install -e ".[dev,tui,web,analysis]"
ollama pull qwen3.5:4b
```

### Web Arayüzünü Başlatma (Önerilen)
```bash
python experiments/run_web.py --port 8765
# alternatif: python -m rumiaxis.web --config configs/full.yaml --port 8765
```
Tarayıcıdan **[http://127.0.0.1:8765](http://127.0.0.1:8765)** adresine gidin. Üst sağda yeşil **Bağlı** yazısını gördüğünüzde hazırsınız. *(Sunucu güvenlik gereği yalnızca `127.0.0.1` üzerinde dinler.)*

### Hemen Deneyebileceğiniz 5 Şey
1. **Bilgisayardan Dosya Yükleyip Özetletin:** Yazma kutusundaki **Bağlam** butonuna tıklayın → **Bilgisayardan Dosya Yükle** ile bir `.txt`, `.csv` veya `.py` dosyası seçin → *"Bu dosyadaki temel bulguları maddeler halinde özetle"* yazıp gönderin.
2. **Tek Tık Tarif Kullanın:** Sol menüdeki **Kod Yaz & Test Et** veya **Dosya Özetleme** kartına tıklayıp doğrudan **Gönder**'e basın.
3. **Güvenlik Kilidini Test Edin:** Sağ panelden **Eklenti → `shell_sandbox` → Yükle** yapın. Sohbete *"workspace içindeki dosyaları `run_shell` ile listele"* yazın; çıkan sarı onay kartında önce **Reddet**'i, sonra **İzin Ver**'i deneyin.
4. **Yapay Arıza Enjekte Edin:** Sohbet üst şeridindeki **Hata Enjekte Et** butonuna basın, ardından bir dosya okuma görevi verin. RumiAxis'in geçici zaman aşımını `RecoveryHook` ile kendiliğinden nasıl kurtardığını açılır araç kartlarından izleyin.
5. **Geçmişe Dallanın:** Sağ panelde **Ağaç** sekmesine geçip önceki bir adıma tıklayın ve **"Bu düğümden dallan"** diyerek önceki denemeyi kaybetmeden yeni bir yaklaşım başlatın.

### Diğer Çalıştırma Modları (CLI / TUI / MCP Server)
```bash
# Terminal TUI (Rich)
python experiments/run_tui.py

# Tek görev PoC / Stateful / Recovering
python experiments/run_poc.py "notes.txt dosyasına 12*(7+3) sonucunu yaz, sonra okuyup doğrula."
python experiments/run_stateful.py t1 "notes.txt dosyasına 12*(7+3) sonucunu yaz, hatırlamak için remember kullan."
python experiments/run_recovering.py t2 "olmayan.txt dosyasını oku, yoksa oluştur."

# RumiAxis araçlarını standart stdio MCP sunucusu olarak dışarı açma
python -m rumiaxis.frontends.mcp_server workspace

# Tüm birim ve entegrasyon testleri (44/44)
PYTHONPATH=src:. pytest -q
```

---

## 6. Ablasyon Sonuçları (`qwen3.5:4b`, 135 Gerçek Koşu)

### v2 İyileştirmeleri Sonrası (`n=5, 8`, 90 Koşu — `read_file` Olgu Koruması + Fail-Closed Yapılandırılmış Auditor)

`sum_5`, `chain_5`, `report_5`, `sum_8`, `chain_8`, `report_8` × `none`, `transient`, `silent_drop` (5 koşul, 1 seed):

| Hata Profili | `baseline` | `stateful` | `no_audit` | `no_recovery` | `full` |
|---|---:|---:|---:|---:|---:|
| `none` | 6/6 (%100) | 6/6 (%100) | 6/6 (%100) | 6/6 (%100) | 5/6 (%83, 1 `escalated`) |
| `transient` | **1/6 (%17)** `[0.030–0.564]` | 6/6 (%100) | 5/6 (%83) | 4/6 (%67) | **6/6 (%100)** `[0.610–1.000]` |
| `silent_drop` | 6/6 (%100) | 5/6 (%83) | 6/6 (%100) | 6/6 (%100) | **6/6 (%100)** |
| **Toplam (`false_completion`)** | **13/18 (5)** | **17/18 (1)** | **17/18 (1)** | **16/18 (2)** | **17/18 (0)** |

| Hata Profiline Göre Başarı (v2, `n=5, 8`) | Görev Ufkuna Göre Başarı (v2, `n=5, 8`) |
|---|---|
| ![v2 Başarı Grafiği](analysis/v2_n5_n8/success_by_fault.png) | ![v2 Ufuk Eğrisi](analysis/v2_n5_n8/horizon_curve.png) |

Kendi bilgisayarınızda tekrar koşmak için:
```bash
PYTHONPATH=src:. python experiments/run_ablation.py \
  --tasks sum_5 chain_5 report_5 sum_8 chain_8 report_8 \
  --faults none transient silent_drop --seeds 1 \
  --out experiments/results/ablation_v2_n5_n8.csv
PYTHONPATH=src:. python experiments/analyze.py experiments/results/ablation_v2_n5_n8.csv
```

Detaylı teknik analiz ve iz incelemeleri:
- [docs/RUMIAXIS_ELI5_REHBER_VE_RAPOR.md](docs/RUMIAXIS_ELI5_REHBER_VE_RAPOR.md) *(ELI5 rehber ve raporun bağımsız doküman kopyası)*
- [analysis/pilot_report.md](analysis/pilot_report.md) *(v1 `n=3` 45 koşu → v2 `n=5, 8` 90 koşu karşılaştırmalı teknik rapor)*
- [analysis/failure_taxonomy.md](analysis/failure_taxonomy.md) *(Hata taksonomisi ve gerçek iz örnekleri)*

---

## 7. Teknik Mimari ve API Özeti

### REST & WebSocket Uç Noktaları (`127.0.0.1:8765`)
- **Oturumlar:** `GET /api/sessions`, `POST /api/sessions`, `GET /api/sessions/{id}`, `POST /api/sessions/{id}/messages`, `POST /api/sessions/{id}/checkout`, `POST /api/sessions/{id}/reset`
- **Onay & Eskalasyon:** `POST /api/sessions/{id}/approvals/{rid}`, `POST /api/sessions/{id}/escalations/{rid}`
- **Eklentiler & Ablasyon & Hata Enjeksiyonu:** `GET /api/extensions`, `POST /api/sessions/{id}/extensions/{name}/toggle`, `POST /api/sessions/{id}/condition`, `POST /api/sessions/{id}/fault`
- **Tarifler, Dosyalar & Bellek:** `GET /api/recipes`, `GET /api/files`, `POST /api/files/upload`, `GET /api/memory/{tier}?q=...` (`working`, `fts`, `episodic`)
- **TUI & Canlı Akış:** `POST /api/tui`, `GET /api/health`, `GET /api/models`, **`WS /ws/{session_id}`** (mesaj gönderme, `/plan`, `/ext`, `/tree`, `/audit`, canlı olay/snapshot yayını ve onay kararları)

### Önemli Dosya Haritası
- **Web Sunucusu & Köprü:** `experiments/run_web.py`, `src/rumiaxis/frontends/server.py`, `src/rumiaxis/frontends/web_bridge.py`, `src/rumiaxis/web/runtime.py`
- **Arayüz Dosyaları:** `src/rumiaxis/web/static/index.html`, `src/rumiaxis/web/static/app.js`
- **Çekirdek:** `src/rumiaxis/core/loop.py`, `src/rumiaxis/core/session.py`, `src/rumiaxis/core/extensions.py`, `src/rumiaxis/core/registry.py`, `src/rumiaxis/core/interfaces.py`
- **Bellek & Durum:** `src/rumiaxis/memory/working.py`, `src/rumiaxis/memory/persistent.py`, `src/rumiaxis/memory/episodic.py`, `src/rumiaxis/memory/htn.py`, `src/rumiaxis/state/checkpoint.py`
- **Hook'lar & Kurtarma:** `src/rumiaxis/hooks/working_memory.py`, `src/rumiaxis/hooks/auditor.py`, `src/rumiaxis/hooks/code_auditor.py`, `src/rumiaxis/hooks/recovery.py`, `src/rumiaxis/hooks/loop_guard.py`, `src/rumiaxis/hooks/fault_injector.py`, `src/rumiaxis/hooks/tracer.py`
- **Eklentiler & LLM & Orkestratör:** `src/rumiaxis/extensions/fs_core.py`, `src/rumiaxis/extensions/memory_fts.py`, `src/rumiaxis/extensions/shell_sandbox.py`, `src/rumiaxis/extensions/mcp_bridge.py`, `src/rumiaxis/llm/ollama_client.py`, `src/rumiaxis/llm/react_parser.py`, `src/rumiaxis/orchestrator/manager_executor.py`
- **Otomatik Testler (44/44):** `tests/` (`pytest -q`)

---

## Lisans

```text
ÖZEL LİSANS — TÜM HAKLAR SAKLIDIR

Telif Hakkı (c) 2026 Seydi Eryılmaz (@seydivakkas)

Bu yazılım ve ilgili tüm dosyalar ("Yazılım") yalnızca görüntüleme ve eğitim
amaçlı olarak paylaşılmıştır.

YASAKLAR:
  1. Kopyalanamaz, çoğaltılamaz, dağıtılamaz veya yeniden yayınlanamaz.
  2. Ticari veya ticari olmayan hiçbir projede kullanılamaz, değiştirilemez.
  3. Alt lisanslanamaz, satılamaz veya devredilemez.
  4. Tersine mühendislik yapılamaz.

İZİN VERİLEN KULLANIM:
  - GitHub üzerinde görüntüleme ve okuma.
  - Kişisel öğrenim amacıyla kodu inceleme (kopyalamadan).

YAZARIN AÇIK YAZILI İZNİ OLMAKSIZIN HİÇBİR KULLANIM HAKKI TANINMAZ.
İzin talepleri için: GitHub @seydivakkas
```
