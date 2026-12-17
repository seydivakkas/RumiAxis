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
