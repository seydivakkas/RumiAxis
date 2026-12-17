# RumiAxis Hata Taksonomisi (Pilot Ablasyon Bulguları)

> Model: `qwen3.5:4b` (`num_ctx=8192`, `temperature=0.2`, `think=false`) · 45 koşu (`sum_3`, `chain_3`, `report_3` × `none`, `transient`, `silent_drop` × 5 koşul × 1 seed).

## Pilot Hata Dağılımı (`analysis/failure_taxonomy.csv`)

| Koşul | `false_completion` | `loop` | `stall_max_steps` | `escalated` | Toplam Başarısız |
|---|---:|---:|---:|---:|---:|
| `baseline` | 2 | 0 | 0 | 0 | 2 / 9 |
| `stateful` | 3 | 0 | 0 | 0 | 3 / 9 |
| `no_audit` | 2 | 0 | 0 | 0 | 2 / 9 |
| `no_recovery` | 3 | 0 | 0 | 0 | 3 / 9 |
| `full` | 4 | 0 | 0 | 0 | 4 / 9 |
| **Toplam** | **14** | **0** | **0** | **0** | **14 / 45** |

## 1. `false_completion`
Ajan görevin bittiğini bildirir (`status == "done"`), ancak dosya sistemi doğrulayıcısı (`task.verify`) başarısız olur. Pilot koşudaki 14 başarısızlığın tamamı bu kategoridedir.

- **Örnek iz 1 (`baseline__transient__sum_3__s0`, Adım 1–4):** Adım 1'de `read_file("data_1.txt")` çağrısı `TimeoutError('tool timed out')` aldı. `RecoveryHook` kapalı olduğu için model `data_1.txt`'i yeniden okumadan atladı, yalnızca `data_2.txt` (27) ve `data_3.txt` (17) değerlerini toplayıp `total.txt` dosyasına `44` yazdı ve `done` döndü. *(Karşılaştırma: `no_audit__transient__sum_3__s0` koşusunda aynı hata `RecoveryHook` `RETRY_SAME` ile kurtarılıp `success=1` elde edildi.)*
- **Örnek iz 2 (`full__silent_drop__report_3__s0`, Adım 3–10):** Model Adım 3'te `note_1.txt` ilk kelimesini `taş` olarak okudu; ancak Adım 8'de `WorkingMemoryHook` (`keep_last_turns=4`) önceki turu budadığı için `summary.txt` dosyasına hatalı olarak `note_1: elma` yazdı. Adım 9'da `AuditorHook` denetimi `"auditor JSON geçersiz" (conclusive=false)` dönerek **fail-open** (`passed=true`) kabul etti ve hata kaçırıldı.
- **Örnek iz 3 (`stateful__none__sum_3__s0`, Adım 1–10):** Planlama (`set_plan` + `complete_subtask`) ek adımları sırasında bağlam budaması nedeniyle ara sayılardan biri kayboldu; `AuditorHook` kapalı olduğundan yanlış toplam `total.txt`'e yazılarak `done` ile sonlandı.

## 2. `loop`
Ajan aynı araç + argüman çağrısını 3 kezden fazla tekrarlar. `LoopGuardHook` etkinleştirildiğinde `planning_loop` olarak yakalanıp `REPLAN` / `ESCALATE` zincirine aktarılır.
- Pilot koşuda (`n=3`, 45 koşu): **0 olay** gözlemlendi.

## 3. `stall_max_steps`
Ajan döngüye girmeden ancak hedefe ulaşamadan `max_steps` sınırına çarpar.
- Pilot koşuda (`n=3`, 45 koşu): **0 olay** gözlemlendi.

## 4. `escalated`
`RecoveryHook` yeniden planlama (`max_replans`) sınırını aştığında görevi kontrollü olarak durdurur.
- Pilot v1 (`n=3`, 45 koşu): **0 olay**.
- İkinci ablasyon v2 (`n=5, 8`, 90 koşu): **1 olay** (`full__none__chain_8__s0` — sessiz yanlış tamamlama yerine kontrollü eskalasyon).

---

## v2 İyileştirmeleri Sonrası Hata Dağılımı (`n=5, 8`, 90 Koşu — `analysis/v2_n5_n8/failure_taxonomy.csv`)

`WorkingMemoryHook` (`read_file` olgu koruması) ve `Auditor` (yapılandırılmış JSON + `fail_closed=True`) sonrasında:

| Koşul | `false_completion` | `escalated` | `loop` | `stall_max_steps` | Toplam Başarısız |
|---|---:|---:|---:|---:|---:|
| `baseline` | 5 | 0 | 0 | 0 | 5 / 18 |
| `stateful` | 1 | 0 | 0 | 0 | 1 / 18 |
| `no_audit` | 1 | 0 | 0 | 0 | 1 / 18 |
| `no_recovery` | 2 | 0 | 0 | 0 | 2 / 18 |
| **`full`** | **0** | **1** | **0** | **0** | **1 / 18** |
| **Toplam** | **9** | **1** | **0** | **0** | **10 / 90** |
