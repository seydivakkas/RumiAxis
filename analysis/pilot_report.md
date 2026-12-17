# RumiAxis Pilot Ablasyon Raporu

## 1. Özet
Bu çalışma, 8 GB VRAM ve 8K bağlam sınırındaki küçük yerel modellerin (`qwen3.5:4b`) modüler bir ajan harness'ı (Mini-SWE-agent sadeliği + Pi hook/ağaç oturum modülerliği + Goose eklenti UX'i) ile hata altındaki güvenilirliğini ölçer. `sum_3`, `chain_3` ve `report_3` görevlerinde 3 hata profili (`none`, `transient`, `silent_drop`) ve 5 ablasyon koşulu (`baseline`, `stateful`, `no_audit`, `no_recovery`, `full`) üzerinden toplam **45 gerçek Ollama koşusu** gerçekleştirildi. Geçici zaman aşımı (`transient`) profilinde `baseline` başarı oranı **%33,3 (1/3, Wilson %95 GA [0,061–0,792])** iken, kurtarma ve durum katmanlı `no_audit` ile `no_recovery` koşulları **%100,0 (3/3, GA [0,438–1,000])**, `stateful` ve `full` ise **%66,7 (2/3, GA [0,208–0,939])** başarıya ulaştı. Buna karşılık kısa ufuklu (`n=3`) hatasız koşularda planlama/denetim adımlarının oluşturduğu bağlam yükü (3,3 adıma karşı 8,7–10,3 adım) ve `AuditorHook`'un 4B modelde JSON ayrıştırma hatasında **fail-open** davranışı `false_completion` oranını artırdı.

## 2. Motivasyon
Küçük yerel modeller (4B–8B) 8 GB VRAM bütçesinde düşük maliyetle ve tam veri gizliliğiyle çalışabilir; ancak araç zaman aşımı, sessiz yazma kaybı (`silent_drop`) ve bağlam taşması gibi durumlarda kırılganlık gösterir. Model ağırlıklarını değiştirmeden yalnızca harness seviyesinde (durum kontrol noktası, hata sınıflandırma/kurtarma, salt okunur denetim ve aşamalı eklenti yükleme) hangi katmanların gerçekten kazanç sağladığını ve nerede ek maliyet ürettiğini nicel olarak ölçmek hedeflenmiştir.

## 3. Sistem Mimarisi
- **Çekirdek:** UI'dan bağımsız `AgentLoop`, dallanabilen `SessionTree` (`id`/`parent_id`), aşamalı `ExtensionManager` (`fs_core`, `memory_fts`, `shell_sandbox`, `mcp_git`).
- **Model ve Donanım:** Yerel Ollama üzerinde `qwen3.5:4b`, `num_ctx=8192`, `temperature=0.2`, `think=false`, 8 GB VRAM.
- **Ablasyon Koşulları:** `baseline` | `stateful` | `no_audit` | `no_recovery` | `full`.

## 4. Deney Tasarımı
- **Görev Seti:** `sum_3` (3 dosyadaki sayıları topla), `chain_3` (3 adımlı işaretçi zincirini takip et), `report_3` (3 notun ilk kelimelerini özetle); her biri deterministik dosya sistemi doğrulayıcısıyla (`task.verify`) ölçülür.
- **Hata Profilleri (`FaultInjectorHook`):** `none`, `transient` (`read_file` ilk çağrıda `TimeoutError`, `write_file` p=0,2), `silent_drop` (`write_file` p=0,25 sessiz yazmama).
- **Ölçülen Metrikler:** Başarı oranı ve Wilson %95 güven aralığı, ortalama adım sayısı, prompt/completion token tüketimi, duvar saati süresi ve hata taksonomisi.

## 5. Sonuçlar

### Tablo 1 — Hata Profili ve Koşula Göre Özet (`analysis/summary_by_fault_condition.csv`)

| Hata Profili | Koşul | Koşu | Başarı | Oran | Wilson %95 GA | Ort. Adım | Prompt Tok. | Süre (sn) |
|---|---|---:|---:|---:|---|---:|---:|---:|
| `none` | `baseline` | 3 | 3 | **1.000** | [0.438, 1.000] | 3.33 | 2.207 | 4.04 |
| `none` | `stateful` | 3 | 2 | 0.667 | [0.208, 0.939] | 8.00 | 9.867 | 9.35 |
| `none` | `no_audit` | 3 | 2 | 0.667 | [0.208, 0.939] | 9.67 | 11.849 | 8.96 |
| `none` | `no_recovery` | 3 | 2 | 0.667 | [0.208, 0.939] | 9.67 | 11.893 | 13.96 |
| `none` | `full` | 3 | 2 | 0.667 | [0.208, 0.939] | 8.67 | 10.767 | 14.90 |
| `transient` | `baseline` | 3 | 1 | **0.333** | [0.061, 0.792] | 3.33 | 2.231 | 3.61 |
| `transient` | `stateful` | 3 | 2 | 0.667 | [0.208, 0.939] | 6.67 | 8.269 | 7.59 |
| `transient` | `no_audit` | 3 | 3 | **1.000** | [0.438, 1.000] | 8.00 | 9.964 | 8.78 |
| `transient` | `no_recovery` | 3 | 3 | **1.000** | [0.438, 1.000] | 8.33 | 10.387 | 10.80 |
| `transient` | `full` | 3 | 2 | 0.667 | [0.208, 0.939] | 9.67 | 11.836 | 14.09 |
| `silent_drop` | `baseline` | 3 | 3 | **1.000** | [0.438, 1.000] | 3.33 | 2.203 | 3.06 |
| `silent_drop` | `stateful` | 3 | 2 | 0.667 | [0.208, 0.939] | 8.67 | 10.866 | 10.40 |
| `silent_drop` | `no_audit` | 3 | 2 | 0.667 | [0.208, 0.939] | 9.33 | 11.432 | 8.81 |
| `silent_drop` | `no_recovery` | 3 | 1 | 0.333 | [0.061, 0.792] | 10.33 | 12.771 | 15.86 |
| `silent_drop` | `full` | 3 | 1 | 0.333 | [0.061, 0.792] | 10.33 | 12.784 | 16.22 |

![Hata Profiline Göre Başarı](success_by_fault.png)
![Görev Ufkuna Göre Başarı](horizon_curve.png)

## 6. Analiz ve Mühendislik Çıkarımları
1. **Geçici Hatalarda (`transient`) Net Güvenilirlik Kazancı:** `baseline` ilk `TimeoutError` sonrasında eksik dosyayı atlayarak `%33,3` başarıya düşerken, `no_audit` ve `no_recovery` `%100,0`, `stateful` ve `full` `%66,7` başarı elde etmiştir.
2. **Kısa Ufukta (`n=3`) Planlama + Budama Etkileşimi:** `WorkingMemoryHook(keep_last_turns=4)` ve `set_plan` + `complete_subtask` döngüsü 3 adımlık bir görevi 8–10 adıma uzattığında, erken okunan dosya içerikleri budama penceresinden düşebilmektedir (`full__silent_drop__report_3__s0` izinde `note_1.txt` değerinin unutulması). Kısa görevlerde planlama isteğe bağlı yapılmalı ve okunan dosya olguları `WorkingMemory.add_fact()` ile kalıcı özet bloğuna otomatik yazılmalıdır.
3. **`AuditorHook` Fail-Open Zafiyeti:** İz incelemesinde 4B denetçi modelin geçerli JSON döndüremediği durumlarda (`conclusive=False`) `Auditor._parse` fonksiyonunun `passed=True` (fail-open) döndüğü görülmüştür. Yapılandırılmış JSON şeması (Ollama `format` parametresi) veya kritik dosya görevlerinde programatik doğrulama ile bu zafiyet kapatılabilir.
4. **Maliyet/Fayda Dengesi:** `baseline` ortalama `2,2K` prompt token ve `~3,6 sn` ile çalışırken, `full` ortalama `11,8K` prompt token ve `~15,1 sn` harcamaktadır. Bu nedenle tam harness özellikle çok adımlı (`n=5, 8+`) ve yüksek hata oranlı iş akışlarında en yüksek getiriyi üretir.

## 7. Sınırlamalar ve Sonraki Adımlar (Pilot v1 → v2 Geçişi)
- Pilot v1 (`n=3`, 45 koşu) bulguları doğrultusunda iki somut mühendislik iyileştirmesi uygulandı:
  1. **`WorkingMemoryHook` olgu koruması (`capture_read_facts=True`):** `read_file` ve `write_file` çıktıları kısa tek satırlık `dosya[path] = ...` olguları olarak `WorkingMemory.state.facts` içine kaydedildi; böylece `keep_last_turns=4` budaması erken okunan değerleri artık kaybetmiyor.
  2. **`Auditor` yapılandırılmış JSON + `fail_closed=True`:** Ollama `format` (JSON Schema) destekli ikinci karar turu ve kesinleşmeyen denetimlerde `passed=False` (`fail-closed`) davranışı eklendi.

## 8. İkinci Ablasyon Koşusu (v2 İyileştirmeleri, `n=5, 8`, 90 Koşu)

Uzun ufuklu görevlerde (`sum_5`, `chain_5`, `report_5`, `sum_8`, `chain_8`, `report_8`) 3 hata profili (`none`, `transient`, `silent_drop`) × 5 koşul × 1 seed = **90 gerçek `qwen3.5:4b` koşusu** (`experiments/results/ablation_v2_n5_n8.csv`) çalıştırıldı.

### Tablo 2 — v2 (`n=5, 8`) Hata Profili ve Koşula Göre Özet (`analysis/v2_n5_n8/summary_by_fault_condition.csv`)

| Hata Profili | Koşul | Koşu | Başarı | Oran | Wilson %95 GA | Ort. Adım | Prompt Tok. | Süre (sn) |
|---|---|---:|---:|---:|---|---:|---:|---:|
| `none` | `baseline` | 6 | 6 | 1.000 | [0.610, 1.000] | 3.33 | 2.489 | 5.46 |
| `none` | `stateful` | 6 | 6 | 1.000 | [0.610, 1.000] | 19.67 | 27.121 | 19.46 |
| `none` | `no_audit` | 6 | 6 | 1.000 | [0.610, 1.000] | 19.33 | 26.846 | 19.75 |
| `none` | `no_recovery` | 6 | 6 | 1.000 | [0.610, 1.000] | 18.17 | 25.513 | 29.72 |
| `none` | `full` | 6 | 5 | 0.833 | [0.436, 0.970] | 17.33 | 24.301 | 30.03 |
| `transient` | `baseline` | 6 | 1 | **0.167** | **[0.030, 0.564]** | 3.67 | 2.742 | 5.78 |
| `transient` | `stateful` | 6 | 6 | 1.000 | [0.610, 1.000] | 16.33 | 23.079 | 17.27 |
| `transient` | `no_audit` | 6 | 5 | 0.833 | [0.436, 0.970] | 14.67 | 21.179 | 18.78 |
| `transient` | `no_recovery` | 6 | 4 | 0.667 | [0.300, 0.903] | 16.00 | 22.146 | 23.04 |
| `transient` | `full` | 6 | 6 | **1.000** | **[0.610, 1.000]** | 18.33 | 25.506 | 29.61 |
| `silent_drop` | `baseline` | 6 | 6 | 1.000 | [0.610, 1.000] | 3.33 | 2.499 | 5.18 |
| `silent_drop` | `stateful` | 6 | 5 | 0.833 | [0.436, 0.970] | 17.83 | 24.778 | 18.35 |
| `silent_drop` | `no_audit` | 6 | 6 | 1.000 | [0.610, 1.000] | 17.50 | 24.484 | 19.15 |
| `silent_drop` | `no_recovery` | 6 | 6 | 1.000 | [0.610, 1.000] | 14.00 | 19.931 | 28.55 |
| `silent_drop` | `full` | 6 | 6 | **1.000** | **[0.610, 1.000]** | 19.67 | 27.315 | 31.02 |

![v2 Hata Profiline Göre Başarı](v2_n5_n8/success_by_fault.png)
![v2 Görev Ufkuna Göre Başarı](v2_n5_n8/horizon_curve.png)

### v1 (`n=3`) → v2 (`n=5, 8`) Temel Kazanımlar
1. **İstatistiksel Olarak Anlamlı Kurtarma Farkı (`transient`):** Uzun ufuklu görevlerde `baseline` `%16,7` (1/6, Wilson GA `[0.030, 0.564]`) seviyesine çökerken, `full` koşusu **`%100,0` (6/6, Wilson GA `[0.610, 1.000]`)** başarı elde etti; iki güven aralığı kesişmemektedir (**+83,3 puan**).
2. **`full` Koşusunda Sıfır Sessiz Hata (`false_completion = 0/18`):** Pilot v1'de `full` koşusunda 4/9 `false_completion` gözlemlenirken, `read_file` olgu koruması + fail-closed yapılandırılmış `Auditor` sonrasında `n=5, 8` gibi çok daha uzun görevlerde **hiç `false_completion` yaşanmadı**. Tek başarısız koşu (`full__none__chain_8__s0`) sessiz yanlış çıktı üretmek yerine kontrollü **`escalated`** olarak durduruldu.
3. **`silent_drop` Sıçraması:** `full` koşusunda başarı `%33,3` (1/3) → **`%100,0` (6/6)** seviyesine yükseldi.
4. **Genel Başarı:** `baseline` 13/18 (`%72,2`, 5 `false_completion`) iken `full` **17/18 (`%94,4`, 0 `false_completion`)** elde etti.
