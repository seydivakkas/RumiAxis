# RumiAxis: Küçük Yerel Modellerde Modüler Harness ile Uzun Ufuklu Görev Güvenilirliği

## 1. Özet (5 cümle)
Sorun, yöntem (Mini-SWE-agent sadeliği + Pi hook/ağaç oturum modülerliği + Goose eklenti arayüzü), ana bulgu (sayısal fark ve Wilson %95 GA) ve temel sınırlamalar.

## 2. Motivasyon
- 8 GB VRAM ve 8K bağlam sınırında model ağırlıklarını değiştirmeden sistem düzeyinde güvenilirlik artışı.

## 3. Sistem Mimarisi
- Yalın `AgentLoop` çekirdeği + `SessionTree` (`id`/`parent_id`) + aşamalı yüklenen `ExtensionManager`.
- Donanım ve model: 8 GB VRAM, `qwen3.5:4b`, `num_ctx=8192`, `temperature=0.2`.
- Ablasyon koşulları: `baseline` | `stateful` | `no_audit` | `no_recovery` | `full`.

## 4. Deney Tasarımı
- Görev seti: 3 aile (`sum`, `chain`, `report`) × 3 uzunluk (`n=3, 5, 8`), otomatik dosya sistemi doğrulayıcısı.
- Hata profilleri: `none` / `transient` / `silent_drop` / `corrupt` (`FaultInjectorHook`).
- Metrikler: tamamlama oranı (Wilson %95 GA), adım sayısı, prompt/completion token, duvar saati süresi, hata taksonomisi.

## 5. Sonuçlar
- Tablo 1: `analysis/summary_by_fault_condition.csv`
- Şekil 1: `analysis/success_by_fault.png`
- Şekil 2: `analysis/horizon_curve.png`
- Tablo 2: `analysis/failure_taxonomy.csv`

## 6. Analiz
- Hangi hook hangi hata profilinde en büyük farkı yarattı?
- `AuditorHook` yanlış ret ve kaçırma oranı; küçük modelin `set_plan` / `complete_subtask` kullanım oranı.
- Maliyet/fayda dengesi: ek token ve gecikmeye karşılık güvenilirlik kazancı.

## 7. Sınırlamalar ve Sonraki Adımlar
- Düşük sıcaklık nedeniyle düşük çıktı varyansı, sentetik hata profilleri, tek yerel model.
- Sonraki adımlar: etkileşimli TUI, `shell_sandbox` + `mcp_bridge` eklentileri, vektör bellek (`sqlite-vec`) kolu ve daha uzun görev ufukları (`n=12, 16`).
