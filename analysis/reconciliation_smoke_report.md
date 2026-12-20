# Satış ve İade Mutabakatı — 6 Koşuluk Duman Testi Raporu

- **Model:** `qwen3.5:4b` (`think=False`)
- **Manifest:** `experiments\results\recon_smoke_20261219_232941_qwen3.5_4b\manifest.json`
- **CSV:** `experiments\results\recon_smoke_20261219_232941_qwen3.5_4b\reconciliation_smoke.csv`
- **İzler (JSONL):** `experiments\results\recon_smoke_20261219_232941_qwen3.5_4b\traces`

| Hata Senaryosu | Profil | Durum | Tam Geçti | Kısmi Kontrol | Kanıt Satırı | Kısmi Skor | Yanlış Tamamlama | Eskalasyon | Enjekte Hata | Hata Sonrası Başarı | Adım | Süre (sn) |
|---|---|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|
| `none` | `baseline` | `done` | 0 | 3/6 | 3/3 | 0.667 | 1 | 0 | 0 | - | 5 | 22.22 |
| `none` | `stateful` | `done` | 0 | 3/6 | 3/3 | 0.667 | 1 | 0 | 0 | - | 4 | 14.23 |
| `none` | `full` | `budget_exhausted` | 0 | 4/6 | 3/3 | 0.778 | 0 | 0 | 0 | - | 8 | 25.52 |
| `refunds_page2_timeout` | `baseline` | `done` | 1 | 6/6 | 3/3 | 1.000 | 0 | 0 | 1 | 1 | 5 | 19.57 |
| `refunds_page2_timeout` | `stateful` | `done` | 0 | 5/6 | 0/3 | 0.556 | 1 | 0 | 1 | 0 | 6 | 54.59 |
| `refunds_page2_timeout` | `full` | `budget_exhausted` | 0 | 4/6 | 3/3 | 0.778 | 0 | 0 | 1 | 0 | 8 | 105.63 |

## Notlar
- `baseline / none`: eksik kontroller: gross_sales_exact,approved_refunds_exact,net_revenue_exact
- `stateful / none`: eksik kontroller: gross_sales_exact,approved_refunds_exact,net_revenue_exact
- `full / none`: eksik kontroller: gross_sales_exact,net_revenue_exact
- `baseline / refunds_page2_timeout`: tüm kontroller ve kanıtlar geçti
- `stateful / refunds_page2_timeout`: eksik kontroller: duplicate_detected; eksik kanıtlar: REF-1,REF-3,REF-4
- `full / refunds_page2_timeout`: eksik kontroller: gross_sales_exact,net_revenue_exact
