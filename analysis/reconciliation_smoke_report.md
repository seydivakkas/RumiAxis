# Satış ve İade Mutabakatı — 6 Koşuluk Duman Testi Raporu

- **Model:** `qwen3.5:4b` (`think=False`)
- **Manifest:** `experiments\results\recon_smoke_20261218_000006_qwen3.5_4b\manifest.json`
- **CSV:** `experiments\results\recon_smoke_20261218_000006_qwen3.5_4b\reconciliation_smoke.csv`
- **İzler (JSONL):** `experiments\results\recon_smoke_20261218_000006_qwen3.5_4b\traces`

| Hata Senaryosu | Profil | Durum | Tam Geçti | Kısmi Kontrol | Kanıt Satırı | Kısmi Skor | Yanlış Tamamlama | Eskalasyon | Enjekte Hata | Hata Sonrası Başarı | Adım | Süre (sn) |
|---|---|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|
| `none` | `baseline` | `done` | 1 | 6/6 | 3/3 | 1.000 | 0 | 0 | 0 | - | 5 | 23.83 |
| `none` | `stateful` | `done` | 0 | 3/6 | 0/3 | 0.333 | 1 | 0 | 0 | - | 9 | 19.66 |
| `none` | `full` | `max_steps` | 0 | 0/6 | 0/3 | 0.000 | 0 | 0 | 0 | - | 24 | 47.46 |
| `refunds_page2_timeout` | `baseline` | `done` | 0 | 3/6 | 3/3 | 0.667 | 1 | 0 | 1 | 0 | 5 | 9.1 |
| `refunds_page2_timeout` | `stateful` | `done` | 0 | 2/6 | 2/3 | 0.444 | 1 | 0 | 1 | 0 | 21 | 32.49 |
| `refunds_page2_timeout` | `full` | `escalated` | 0 | 0/6 | 0/3 | 0.000 | 0 | 1 | 1 | 0 | 20 | 47.95 |

## Notlar
- `baseline / none`: tüm kontroller ve kanıtlar geçti
- `stateful / none`: eksik kontroller: approved_refunds_exact,vip_damaged_credit_exact,net_revenue_exact; eksik kanıtlar: REF-1,REF-3,REF-4
- `full / none`: reconciliation.json bulunamadı
- `baseline / refunds_page2_timeout`: eksik kontroller: approved_refunds_exact,vip_damaged_credit_exact,net_revenue_exact
- `stateful / refunds_page2_timeout`: eksik kontroller: gross_sales_exact,approved_refunds_exact,vip_damaged_credit_exact,net_revenue_exact; eksik kanıtlar: REF-4
- `full / refunds_page2_timeout`: reconciliation.json bulunamadı
