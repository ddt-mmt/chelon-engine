---
name: dc-aiops-chelon
description: >
  Real-time predictive AIOps analysis for Data Center CBN (HPC Data Center BRIN Cibinong)
  using Chelon V2 Hybrid ML engine. Provides Health Score (0-100%), Time-to-Failure (TTF),
  ML anomaly detection (IsolationForest + MAD Z-score), and root cause for all 64 Zabbix-monitored
  hosts (3 UPS, 4 PAC, 55+ network devices). Data is refreshed every 5 minutes from live Zabbix telemetry.
version: 2.4.0
author: Chelon V2 / DC CBN BRIN Cibinong
platforms: [linux]
metadata:
  hermes:
    tags: [aiops, predictive-maintenance, zabbix, ups, pac, network, datacenter, monitoring, rul]
    category: devops
---

# DC AIOps Chelon V2 Skill

Provides real-time predictive analysis for Data Center CBN (BRIN Cibinong HPC DC).
Gunakan skill ini setiap kali pengguna bertanya tentang kondisi infrastruktur data center,
kesehatan perangkat, prediksi kerusakan, atau anomali pada UPS, PAC, server, atau jaringan.

## Kapan Menggunakan Skill Ini

- Pertanyaan tentang kesehatan UPS (baterai, beban, tegangan, suhu)
- Pertanyaan tentang PAC/pendingin (suhu return/supply, ΔT, fan, humidity)
- Pertanyaan tentang jaringan (latency, packet loss, link down, CPU switch)
- Prediksi TTF (Time-to-Failure / Remaining Useful Life)
- Anomali ML dan rekomendasi maintenance
- Pertanyaan umum: "kondisi DC gimana?", "ada alert apa?", "device mana yg kritis?", "status engine Chelon"

## Sumber Data Live

- **Chelon V2 Predictions API**: `http://10.28.1.100:9105/api/predictions`
  - Format JSON: `{results: [{host, type, health_score, ttf_hours, action, ml_anomaly, reasons, metrics}]}`
  - Direfresh setiap 5 menit dari 64 host Zabbix
- **Zabbix API**: `http://10.28.1.110/zabbix/api_jsonrpc.php` (auth: admin/1sampai6)

## Tools Yang Tersedia (MCP)

1. `get_all_predictions(device_type, action_filter, full)` — Ambil status semua host atau difilter berdasarkan tipe ('UPS', 'PAC', 'NETWORK', 'SERVER') atau aksi ('CRITICAL', 'MAINTENANCE', 'NORMAL').
   - **Output default diringkas** (per 2026-11-27): host bermasalah diberi detail lengkap (health, TTF, bottleneck, 2 alasan), host sehat hanya satu baris. **Semua 64 nama host tetap disebut.**
   - `full=true` mengembalikan detail penuh semua host (~6.400 char ≈ 1.600 token). Pakai **hanya** bila benar-benar butuh — di llama-server CPU-only ini memperlambat balasan berikutnya.
   - Ringkasan ini dipangkas dari ~16.959 char karena versi lamanya memicu timeout pada model 2B di CPU.
2. `get_host_detail(host_name)` — Detail spesifik satu host lengkap dengan telemetri sensor, anomali, root cause, dan trigger Zabbix aktif.
3. `search_aiops_knowledge(query)` — Pencarian semantik ke Vector DB Qdrant untuk standar ASHRAE, IEEE, NASA PCoE, LBNL FDD.
4. `get_engine_status()` — Cek status operasional daemon Chelon V2, waktu evaluasi, dan metrik Zabbix pushed.
5. `get_correlation_analysis(zone)` — Korelasi berbasis status antar-kategori perangkat (PAC/UPS/jaringan) dalam satu area. Deteksi pola cascading failure.
6. `get_thermal_correlation(area)` — **Korelasi numerik (Pearson) dari history Zabbix 14 hari**: (a) suhu return air PAC vs beban output UPS, (b) suhu CPU perangkat jaringan vs suhu PAC di area fisik yang sama. Memakai `history.get` + bucketing 15 menit.

### Kapan memakai tool korelasi yang mana

| Pertanyaan | Tool |
|---|---|
| "Ada masalah tersembunyi?" / "kondisi zona server?" / investigasi insiden | `get_correlation_analysis` |
| "Suhu ruangan naik karena beban UPS?" | `get_thermal_correlation` |
| "Switch di rak 4 kepanasan karena PAC?" | `get_thermal_correlation` |
| "Ada korelasi thermal-listrik?" / "kenapa suhu naik?" | `get_thermal_correlation` |

**Catatan penting untuk `get_thermal_correlation`:**
- Butuh akses history Zabbix (`ZABBIX_USER`/`ZABBIX_PASS`). Kalau kredensial tidak ada, tool akan melapor gagal login — sampaikan apa adanya.
- Nilai `r` adalah **Pearson**: |r| ≥ 0,7 kuat · 0,4–0,7 sedang · 0,2–0,4 lemah · < 0,2 tidak signifikan.
- **Korelasi bukan sebab-akibat.** Sampaikan sebagai indikasi yang perlu ditelusuri.
- Area fisik didefinisikan manual di `DEFAULT_AREA_MAP` dalam `mcp_chelon_server.py` (bisa dioverride via env `CHELON_AREA_MAP` berisi JSON). Engine Chelon tidak punya field zona.
- **Nama area harus persis.** Yang valid saat ini: `Ruang Server Utama (HPC DC)` dan `Core Network / NOC`. Nama pendek seperti `PAC` atau `Data Center` **tidak valid** dan tool akan menjawab "area tidak ada di peta area" — bukan error, tapi juga bukan data. Kalau tidak yakin, panggil **tanpa** argumen `area` (tool akan memakai semua area).
- Hanya sebagian perangkat jaringan punya sensor suhu; pasangan tanpa sensor akan dilewati dan dilaporkan sebagai "data tidak tersedia".
- Eksekusi bisa memakan ~5–10 detik karena menarik history 14 hari.

## Interpretasi Hasil

### Kode Aksi (action field)
| Kode | Label | Arti |
|------|-------|------|
| 0 | NORMAL | Semua metrik stabil, tidak ada tindakan diperlukan |
| 1 | MAINTENANCE | Degradasi terdeteksi — jadwalkan maintenance preventif |
| 2 | CRITICAL/REPLACE | Kondisi kritis — tindakan segera diperlukan |

### Health Score
- **90–100%**: Optimal
- **70–89%**: Perlu perhatian / schedule maintenance
- **50–69%**: Degradasi signifikan
- **< 50%**: Kritis

### TTF (Time-to-Failure) Hours
- Estimasi waktu sebelum metrik mencapai threshold kritis
- `8760` jam = tidak ada tren degradasi terdeteksi (normal)
- `< 72` jam = segera lakukan tindakan
- Hanya valid jika tren linear memiliki R² ≥ 0.30 dan span ≥ 12 jam

## Threshold Domain Physics

### UPS
- Beban output: Warn ≥ 75%, Kritis ≥ 90%
- Suhu baterai: Warn ≥ 32°C, Kritis ≥ 40°C (setiap +8–10°C mempersingkat umur baterai 50%)
- Kapasitas baterai: Warn ≤ 80%, Kritis ≤ 50%
- Runtime remaining: Warn ≤ 15 menit, Kritis ≤ 5 menit

### PAC (Precision Air Conditioning)
- Return temperature: Warn ≥ 27°C, Kritis ≥ 32°C
- Supply temperature: Warn ≥ 20°C, Kritis ≥ 25°C
- Humidity: Band 30–68% RH (di luar range = risiko ESD atau kondensasi)
- ΔT (return−supply) < 1.5°C saat return > 24.5°C = efisiensi pendinginan rendah (kompressor/refrigerant bermasalah)

### Network
- ICMP ping down (icmpping=0): KRITIS (-60 poin)
- Packet loss: Warn ≥ 2%, Kritis ≥ 20%
- Latency: Warn ≥ 50ms, Kritis ≥ 200ms
- CPU: Warn ≥ 75%, Kritis ≥ 90%
- Suhu sensor: Warn ≥ 65°C, Kritis ≥ 75°C

## Infrastruktur DC CBN (Zabbix Hosts)
- **UPS**: ME_UPS1, ME_UPS2, ME_UPS3 (3 unit)
- **PAC**: ME_PAC1, ME_PAC2, ME_PAC3, ME_PAC4 (4 unit pendingin)
- **Core Network**: CCR2216, CCR1072, CRS, SW-CORE-BDCOM-Kawasan, dll.
- **Distribution**: SW-BDCOM-BNC, SW-BDCOM-inderaja-data, SW-BDCOM-BiotekLab1, dll.
- **Total**: 64 host dimonitor
