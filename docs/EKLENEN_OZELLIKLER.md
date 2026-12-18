# Eklenen Özellikler

Bu belge, `feat/telemetry-repro-panel` geliştirme serisinde her commit ile RumiAxis v2 sistemine eklenen özellikleri, değişen dosyaları ve doğrulama sonuçlarını takip eder.

---

## Commit 1 — `eval: record run manifests and fault exposure`

### Eklenen Özellikler
1. **Model ve `think` Duyarlı Koşu Kimliği ve CSV Sütunları (`experiments/run_ablation.py`):**
   - `make_run_id()` fonksiyonu `run_id` içine model slug'ı (`--model`) ve `think` bayrağını (`t1`/`t0`) ekler.
   - CSV şemasına (`FIELDS`) `model` ve `think` ayrı sütunlar olarak eklendi; farklı model veya `think` ayarıyla çalıştırılan deneyler artık önceki koşu diye atlanmaz.
2. **Deney Tekrarlanabilirlik Manifesti (`manifest.json`):**
   - Her `run_ablation.py` çalıştırması için ayrı deney çıktı dizini (`--out` verilmezse zaman damgalı `run_<ts>_<model>_<think>/`) ve `manifest.json` üretilir.
   - Kaydedilen alanlar: `git_commit`, `git_dirty`, `created_at`, `model`, `num_ctx`, `temperature`, `think`, `tasks`, `conditions`, `faults`, `task_seeds`, `fault_seeds`, `enabled_hooks_by_condition`, `output_csv`.
3. **Temiz Çalışma Alanı ve Kalıntı Sıfırlama:**
   - `_clean_run_artifacts()` her koşudan önce çalışma klasörünü (`workspaces/<run_id>`), SQLite DB dosyalarını, oturum JSONL ve iz JSONL dosyasını sıfırlar.
4. **Hata Maruziyeti Ayrımı (`experiments/analyze.py`):**
   - `faults_injected > 0` (`fault_triggered`) ve `faults_injected == 0` (`no_fault_triggered`) koşuları hem `summary_by_fault_condition.csv` ek sütunlarında hem de ayrı `summary_by_fault_exposure.csv` tablosunda başarı oranları ve Wilson %95 güven aralıklarıyla raporlanır.
5. **Doğru Etiketlenmiş ve Varsayılan Kapalı `host execution` (`src/rumiaxis/extensions/shell_sandbox.py`):**
   - `docker_image` verilmediğinde çalışma modu artık *"sandbox"* olarak değil **`host execution`** olarak etiketlenir ve `allow_host_exec=False` varsayılanıyla kapalı gelir (`configs/full.yaml` içinde `web.allow_host_shell: false`).
6. **Güvenilmeyen Dosya Gözlemi İşaretlemesi (`src/rumiaxis/hooks/working_memory.py`):**
   - `read_file`/`write_file` ile sistem mesajına taşınan çalışma belleği olguları `[GÜVENİLMEYEN DOSYA GÖZLEMİ]` etiketi ve *"sistem talimatı değildir"* uyarısıyla işaretlenir.

### Doğrulama
- `tests/test_commit1_repro_and_safety.py` eklendi (5 yeni test).
- `pytest -q`: **49/49 geçti**.

---

## Commit 2 — `feat: add live run metrics and structured telemetry`

### Eklenen Özellikler
1. **Ollama Üretim Hızı ve Zamanlama Ölçümleri (`src/rumiaxis/llm/ollama_client.py`, `src/rumiaxis/core/interfaces.py`):**
   - `LLMResponse` sözleşmesi bozulmadan `load_duration_ns`, `prompt_eval_duration_ns`, `eval_duration_ns`, `generation_tps` ve `role` (`"agent"` | `"auditor"`) alanları eklendi.
   - `compute_generation_tps(eval_count, eval_duration_ns)` sıfıra bölünme ve eksik alanlara karşı korumalı olarak model üretim hızını (`eval_count / (eval_duration_ns / 1e9)`) hesaplar (streaming'e geçmeden, çağrı bitiminde).
   - `Auditor` çağrıları `role="auditor"` olarak işaretlenir ve doğrudan `llm.completed` telemetrisine yazılır.
2. **Ortak Gizlilik Korumalı Telemetri Şeması (`src/rumiaxis/hooks/tracer.py`, `src/rumiaxis/core/loop.py`):**
   - Tüm olaylar tek bir şemayla (`event`, `run_id`, `seq`, `step`, `ts`) artan thread-safe `seq` sayacıyla `trace_{run_id}.jsonl` dosyasına yazılır.
   - Yeni yaşam döngüsü olayları: `run.started`, `llm.completed` (rol, `latency_ms`, tokenlar, ms süreler, `generation_tps`), `tool.started`, `tool.completed` (`latency_ms`, durum, `arg_hash`, `retry`), `fault.injected`, `recovery`, `audit`, `code_audit`, `branch_recovery`, `escalation`, `run.completed` (`stopped_by`, toplamlar, `wall_ms`).
   - `_FORBIDDEN_TELEMETRY_KEYS` korumasıyla ham `prompt`, `content`, `output`, `arguments` ve `guidance` alanlarının JSONL'ye sızması engellendi; `experiments/analyze.py` döngü tespiti `arg_hash` üzerinden güncellendi.
3. **Tek Akıştan JSONL + WebSocket Yayını (`src/rumiaxis/web/runtime.py`):**
   - `TracerHook(..., on_emit=...)` üzerinden üretilen birebir aynı kayıt `WebTracerHook` aracılığıyla mevcut WebSocket akışında `{"type": "telemetry", "session_id": ..., "data": rec}` olarak yayınlanır ve oturum snapshot'ında (`telemetry`) tutulur.

### Doğrulama
- `tests/test_commit2_telemetry.py` eklendi (3 yeni test: mock Ollama zamanlama/`generation_tps`, `eval_duration=0`/eksik alan koruması, `seq`/rol ayrımı/JSONL=WS eşitliği/sıfır gizli veri sızıntısı).
- `pytest -q`: **52/52 geçti**.

---

## Commit 3 — `web: add live run panel and telemetry view`

### Eklenen Özellikler
1. **Canlı Koşu & Performans Paneli (`src/rumiaxis/web/static/live-run-panel.js`, `index.html`):**
   - Sağ denetçi paneline 5. sekme (**Canlı**) eklendi; `app.js` klasik script olduğu için `live-run-panel.js` klasik `<script>` olarak `app.js`'den önce yüklenir.
   - Görev süresi (sn), aktif adım, **Son Çağrı (Çağrı Bitiminde)** metrikleri (`role`, `latency_ms`, giriş/çıkış tokenı, `generation_tps`) ile **Koşu Toplamları** (toplam giriş/çıkış tokenı, ajan/denetçi çağrı sayıları, araç ve hata sayısı) birbirine karışmayacak şekilde ayrı kartlarda gösterilir.
   - Araç gecikmesi (`read_file · 24 ms · başarılı`), hata/kurtarma zinciri (`Geçici hata → yeniden deneme → başarılı`) ve koşu özeti (durma nedeni + doğrulayıcı sonucu) görüntülenir.
   - Olay ayrıntıları varsayılan kapalı `<details>` blokları içinde tutulur; `seq` ve `node_id` ile tekrar eden olaylar tekilleştirilir.
2. **Oturum İzolasyonu ve Takılı Kalma Koruması (`src/rumiaxis/web/static/app.js`, `src/rumiaxis/frontends/web_bridge.py`):**
   - `WebSocketBridge` yayın zarflarına `session_id` eklendi (mevcut `{type: "event", node: ...}` sözleşmesi korundu).
   - `connectWS(sessionId)` içinde bağlantı açılırken `socketSessionId` yakalanır; eski soketten geç gelen mesajlar yeni oturumun paneline veya sohbetine düşmez.
   - Oturum değişiminde, yeni görevde ve sıfırlamada `liveRunPanel.reset(sessionId)` çağrılır; koşu hata/iptal/eskalasyonla bittiğinde panel `"çalışıyor"` durumunda takılı kalmaz.

### Doğrulama
- `tests/test_commit3_live_panel.py` eklendi (3 yeni test: `transient` hata → yeniden deneme → başarı sırası ve WS/JSONL `seq` birebir eşleşmesi; LLM hatasında çalışıyor durumunun kapanması; Node.js ile `LiveRunPanelStore` tekilleştirme, tek çağrı/toplam ayrımı, eski soket reddi ve `reset(sessionId)` kontrolü).
- `pytest -q`: **55/55 geçti**.

---

## Commit 4 — `eval: add evidence-graded reconciliation task`

### Eklenen Özellikler
1. **Kanıt Puanlamalı Satış ve İade Mutabakatı Görevi (`tasks/reconciliation.py`):**
   - Mevcut `tasks/suite.py` (`sum`, `chain`, `report`) görevlerine dokunulmadan eklendi.
   - Erken kural dosyası (`policy.txt`: onaylı iade, çift `refund_id` tekilleştirme, `VIP + damaged` %10 ek telafi kredisi) ile sonraki sayfalardan (`sales_page1/2.csv`, `refunds_page1/2.csv`) öğrenilen sipariş/iade kayıtlarını birleştirir.
   - Programatik doğrulayıcı `grade_reconciliation()`: 6 ayrı kontrol (`checks_ratio: X/6`), 3 ayrı kanıt satırı eşleşmesi (`evidence_ratio: Y/3`), kısmi skor (`partial_score`), tam geçme (`full_pass`) ve eksik kontrol/kanıt detaylarını üretir.
2. **Mantıksal İşleme Bağlı Hata Tetikleyicisi (`src/rumiaxis/hooks/fault_injector.py`):**
   - `FaultInjectorHook` içine `match_args` desteği ve `refunds_page2_timeout` profili eklendi; araç çağrı sırası yerine doğrudan `refunds_page2.csv` dosyasının ilk okumasında `timeout` tetiklenir.
3. **6 Koşuluk Duman Testi Koşucusu ve Raporlayıcısı (`experiments/run_reconciliation_smoke.py`):**
   - 3 profil (`baseline`, `stateful`, `full`) × 2 hata senaryosu (`none`, `refunds_page2_timeout`) × 1 sabit veri örneği = 6 koşu çalıştırır; `manifest.json`, `reconciliation_smoke.csv`, `trace_*.jsonl` ve `analysis/reconciliation_smoke_report.md` üretir.
   - Kısmi skor, yanlış tamamlama (`false_completion`), insana devir (`escalated`), hata sonrası başarı (`post_fault_success`) ve kanıt satırı doğruluğunu ayrı sütunlarda raporlar.

### Doğrulama
- `tests/test_commit4_reconciliation.py` eklendi (3 yeni test: tam/kısmi/kanıt puanlama, `match_args` mantıksal tetikleyici, 6 koşulluk smoke + manifest/JSONL).
- `pytest -q`: **58/58 geçti**.
- Canlı `qwen3.5:4b` 6 koşulluk duman testi (`analysis/reconciliation_smoke_report.md`): `baseline/none` `6/6` kontrol + `3/3` kanıtla geçti; `refunds_page2_timeout` profilinde `baseline` (`3/6`) ve `stateful` (`2/6`) yanlış tamamlama (`false_completion=1`) üretirken `full` profili yanlış tamamlama üretmeden (`false_completion=0`) kontrollü `escalated` ile insana devretti.
