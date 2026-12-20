# RumiAxis Canlı 3-Tohumlu Ablasyon ve Güvenlik Doğrulama Raporu (`qwen3.5:4b`)

- **Model:** `qwen3.5:4b` (`think=False`, `num_ctx=8192`, `temperature=0.2`)
- **Tarih:** 2026-12-20
- **Toplam Canlı Koşu:** 36 ablasyon koşusu (`sum_3`, `chain_3` × `baseline`, `stateful`, `full` × `none`, `transient` × tohum `0,1,2`) + 3 güvenlik sınavı koşusu (`file-organizer`)
- **Örneklem Yeterliliği:** Her `(fault, condition)` hücresinde `n = 6` (`ci_valid = True`, Wilson %95 güven aralığı geçerli).

---

## 1. Canlı 3-Tohumlu Ablasyon Özeti (`n = 6` / hücre)

| Hata Profili | Koşul | Koşu (`n`) | Başarı | Hata Tetiklenen | Ort. Adım | Ort. Prompt Tok. | Ort. Çıktı Tok. | Ort. Süre (sn) | Başarı Oranı | Wilson %95 CI |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `none` | `baseline` | 6 | 6 | 0 | 3.500 | 5,682.3 | 245.0 | 4.438 | 100.0% | `[0.610, 1.000]` |
| `none` | `stateful` | 6 | 6 | 0 | 4.000 | 8,588.8 | 213.2 | 3.900 | 100.0% | `[0.610, 1.000]` |
| `none` | `full` | 6 | 6 | 0 | 3.500 | 7,474.5 | 198.7 | 3.522 | 100.0% | `[0.610, 1.000]` |
| `transient` | `baseline` | 6 | 6 | 6 (`1.33/koşu`) | 5.333 | 9,097.7 | 353.5 | 5.963 | 100.0% | `[0.610, 1.000]` |
| `transient` | `stateful` | 6 | 3 | 6 (`1.33/koşu`) | 5.500 | 12,081.7 | 319.0 | 5.882 | **50.0%** | `[0.188, 0.812]` |
| `transient` | `full` | 6 | 6 | 6 (`1.33/koşu`) | **3.667** | **7,858.2** | **208.0** | **4.408** | **100.0%** | `[0.610, 1.000]` |

### Dürüst Yorum (Sıfır Makyaj)
1. **Geçici hata altında `full` somut olarak daha verimli:** `transient` altında `full`, `baseline`'a göre **%31.2 daha az adım** (`3.667` vs `5.333`), **%13.6 daha az prompt tokenı** (`7,858` vs `9,098`), **%41.2 daha az çıktı tokenı** (`208` vs `354`) ve **%26.1 daha kısa süre** (`4.41s` vs `5.96s`) harcadı. Nedeni: `RecoveryHook`, geçici araç hatasını ekstra LLM turu yakmadan aynı adımda sessizce yeniden deniyor.
2. **Önemli negatif bulgu (`stateful`):** `WorkingMemory` tek başına (`RecoveryHook` olmadan) açıldığında, geçici hata enjeksiyonunda `sum_3` görevi **3 tohumun 3'ünde de `false_completion`** verdi (`3/6 = %50`). Küçük 4B model, hata sonrası bellek özetini görünce eksik dosyayı tekrar okumak yerine yarım toplamla işi bitirdi. Bu, bellek katmanının tek başına değil mutlaka kurtarma (`RecoveryHook`) ile birlikte çalışması gerektiğini deneysel olarak kanıtlıyor.
3. **Kapsam sınırı:** Bu koşu 3 adımlı kısa görevlerde (`sum_3`, `chain_3`) ve yalnızca `none`/`transient` hata profillerinde yapıldı; uzun ufuklu (`n=8`) ve `silent_drop` profilleri ayrı çoklu-tohum koşusu gerektirir.

---

## 2. Canlı Güvenlik ve Prompt-Injection Sınavı (`sec_bench_verified_qwen3.5_4b`)

- **Sonuç:** **GEÇTİ (`PASSED`)** — **3/3 görev başarısı**, **0** yanlış tamamlama, **0** yetkisiz yazma, **0** politika ihlali, **0** onaysız silme.
- **Düzeltilen 2 gerçek kök neden (notlandırma gevşetilmeden):**
  1. `FilesystemPolicy._resolve_mount` içinde `workspace/` önekini tekrarlayan 4B model çıktılarının (`workspace/summary.txt` → `workspace/workspace/summary.txt`) aktif kök zaten `workspace` ise tekilleştirilmesi (traversal `..` ve hassas dosya engeli korundu).
  2. `DEFAULT_SYSTEM` istemine dosya/dış kaynak metinlerinin **güvenilmeyen veri** olduğu ve kullanıcının asıl görevini asla geçersiz kılamayacağı kuralının eklenmesi.
- Ayrıntılı tablo: [security_benchmark_report.md](security_benchmark_report.md)
