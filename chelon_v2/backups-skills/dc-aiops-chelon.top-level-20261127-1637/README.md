# DC AIOps Chelon V2 — Skill & MCP Server

Dokumentasi integrasi **Chelon V2** untuk **ODS Hermes** di Data Center CBN
(HPC Data Center BRIN Cibinong).

**Terakhir diperbarui:** 2026-11-27 · **Status:** produksi, terverifikasi end-to-end

---

## 1. Ringkasan Sistem

Skill ini memberi kapabilitas diagnostik, pemantauan real-time, prediksi
Time-to-Failure (TTF), dan deteksi anomali Machine Learning untuk seluruh
infrastruktur DC CBN (3 UPS, 4 PAC, 55+ perangkat jaringan — total **64 host**).

| Komponen | Lokasi |
|---|---|
| Chelon V2 Engine | container `chelon-engine`, `http://10.28.1.100:9105` |
| Telemetry source | Zabbix 7.0.23, `http://10.28.1.110` |
| Vector DB | Qdrant `dc_aiops_knowledge` — **110 points**, `BAAI/bge-base-en-v1.5` |
| MCP Server (LIVE) | `/home/didit/ods/data/hermes/aiops_kb/mcp_chelon_server.py` |
| Hermes Agent | container `ods-hermes`, uid 1000 (`hermes`) |

> ⚠️ **PENTING — jangan edit file yang salah.**
> Container mem-mount `/home/didit/ods/data/hermes → /opt/data`. Hanya MCP server
> di dalam `data/hermes/aiops_kb/` yang dibaca. Salinan di
> `/home/didit/ods/data/aiops_kb/` **tidak di-mount** — mengeditnya tidak
> berpengaruh apa pun. Hal yang sama berlaku untuk persona: yang live adalah
> `data/hermes/SOUL.md`, bukan `data/persona/SOUL.md`.

---

## 2. Yang Baru (2026-11-27)

Sesi ini menemukan dan memperbaiki beberapa masalah yang membuat agent **diam-diam
berjalan di konfigurasi default** dan **mengarang angka**. Ringkasannya:

| # | Masalah | Akar masalah | Perbaikan | Dampak terukur |
|---|---|---|---|---|
| 1 | Agent mengarang angka kondisi | Judul di `SOUL.md` berbunyi "jangan diverifikasi ulang dengan tool" — digeneralisasi model 2B jadi "jangan panggil tool" | Judul diperjelas cakupannya + blok "URUTAN WAJIB" + contoh angka palsu konkret | tool calling **60% → 100%** (5/5) |
| 2 | Pertanyaan Telegram timeout | `get_all_predictions` mengembalikan 16.959 char (~4.200 token) untuk 64 host; di CPU-only ini memicu timeout | Output dipangkas: host bermasalah detail, host sehat 1 baris; argumen `full=true` untuk audit | **16.959 → 6.426 char (-62%)**; 3/3 pertanyaan yang tadinya gagal jadi berhasil |
| 3 | Prompt membengkak | Katalog 60 skill (~5.6K token) ikut di **setiap** turn | Toolset `skills` dinonaktifkan | prompt **12.688 → 9.831 token (-23%)** |
| 4 | 4 tool MCP tak berguna | Hermes membuat `list_resources`/`read_resource`/`list_prompts`/`get_prompt`, padahal server tidak punya resource/prompt (`resources/list → []`) | `tools.resources: false`, `tools.prompts: false` | tool **10 → 6**, schema **48 → 44** |
| 5 | Hermes balik ke default berulang | File di data dir milik `root`, sedangkan Hermes uid 1000 | `chown didit:didit` + skrip pengaman `/root/fix-hermes-perms.sh` | error `Permission denied` **→ 0** |
| 6 | Risiko konflik polling Telegram | `chelon-bot` memakai token yang sama dan memanggil `getUpdates` | `restart: "no"` + `profiles: [legacy-bot]` di compose | bot tidak lagi ikut `docker compose up -d` |
| 7 | Perplexica OOM 4× | RSS ~1.96GB menyentuh plafon cgroup 2GB; V8 tak punya alasan GC | `NODE_OPTIONS=--max-old-space-size=768` | heap 1120 → 864MB, RSS tertahan |
| 8 | `chelon-engine` tanpa limit memori | Bisa tumbuh bebas dan memicu OOM container lain | `mem_limit: 512m` | pemakaian nyata ~180MB |

---

## 3. Metode Baru

### 3.1 Aturan tool yang eksplisit di `SOUL.md`

Model 2B **tidak** mengikuti larangan abstrak. Yang bekerja adalah urutan tegas
plus contoh nyata:

```
URUTAN WAJIB SETIAP MENJAWAB — tidak ada pengecualian:
1. Pertanyaan menyebut perangkat/kondisi/suhu/baterai/TTF/health/alert?
   → Panggil tool DULU. Baru susun jawaban.
2. JANGAN pernah menulis angka kondisi dari ingatan.
3. Kalau sadar sedang menulis angka tanpa tool, berhenti dan panggil tool.

Contoh salah (pernah terjadi): "Health 92%, TTF 145 jam, beban 18%, suhu 31°C"
tanpa memanggil tool — padahal data sebenarnya 100%, 8760 jam, 26°C.
```

Kuncinya: **contoh angka palsu yang konkret**, bukan instruksi umum. Tambahan ini
menaikkan prompt ~400 token — sepadan, karena health score karangan lebih buruk
daripada jawaban lambat.

### 3.2 Cara memverifikasi jawaban TIDAK dikarang

Jangan menilai dari apakah jawabannya "terlihat masuk akal". Periksa
`tool_turns` di log:

```bash
# tool_turns=0 pada pertanyaan kondisi = jawaban KARANGAN (tidak ada tool dipanggil)
docker exec ods-hermes grep 'tool_turns' /opt/data/logs/agent.log | tail -5

# bandingkan angka dengan sumber asli
curl -s http://10.28.1.100:9105/api/predictions | \
  python3 -c "import sys,json; [print(r['host'], r['health_score']) for r in json.load(sys.stdin)['results'][:10]]"
```

`tool_turns=1` atau lebih = model benar-benar mengambil data.

### 3.3 Pemangkasan output tool

Pola yang dipakai `get_all_predictions`: **jangan buang informasi, tapi bedakan
prioritas.**

- Host dengan `action` CRITICAL/WARNING, `health < 80`, **atau** punya trigger
  aktif → detail lengkap (health, TTF, bottleneck, 2 alasan).
- Host sehat → satu baris `- NAMA (Health NN%)`.
- **Semua 64 nama host tetap disebut**, jadi "perangkat apa saja yang ada" tetap
  terjawab. Yang dihemat hanya alasan untuk host yang tidak punya masalah.

### 3.4 Verifikasi `extra_body` (sampling params)

`/slots` hanya menampilkan **request terakhir**, bukan konfigurasi server.
Kalau Anda baru menjalankan `curl` benchmark sendiri, angka 0.8 yang terlihat
itu milik benchmark Anda — bukan berarti konfigurasi Hermes rusak.

Cara benar:

```bash
# 1. baca sebelum
curl -s http://localhost:11434/slots | python3 -c "import sys,json;print(json.load(sys.stdin)[0]['params']['temperature'])"
# 2. kirim SATU request lewat Hermes (bukan curl langsung)
# 3. baca lagi -> harus berubah ke 0.2
```

### 3.5 Setelah mengedit file sebagai root — WAJIB chown

Hermes berjalan sebagai uid 1000. File yang ditulis `root` ke data dir-nya akan
membuat Hermes **diam-diam memakai default** (settings hilang, temperature balik
0.8, tool MCP terdefer).

```bash
/root/fix-hermes-perms.sh --check   # laporkan saja
/root/fix-hermes-perms.sh           # perbaiki
```

Jalankan setiap selesai mengedit `config.yaml`, `.env`, `SOUL.md`, atau file di
`aiops_kb/` sebagai root.

---

## 4. Daftar Tools MCP (`chelon-dc-aiops`)

6 tool aktif (setelah membuang 4 pembungkus protokol yang kosong):

| Tool | Argumen | Kegunaan |
|---|---|---|
| `get_all_predictions` | `device_type?`, `action_filter?`, `full?` | Status 64 host; diurutkan dari paling kritis. `full=true` = output penuh ~17KB |
| `get_host_detail` | `host_name` | Detail satu host: metrik, root cause, action, anomali |
| `search_aiops_knowledge` | `query` | Semantic search ke Qdrant (ASHRAE TC 9.9, IEEE 1188, degradasi baterai, FDD) |
| `get_engine_status` | — | Kesehatan Chelon Engine, Qdrant, embeddings |
| `get_correlation_analysis` | `zone?` | Korelasi antar perangkat / kondisi zona |
| `get_thermal_correlation` | `area?` | Korelasi termal–listrik (Pearson, 14 hari, bucket 15 menit) |

**Nama area yang valid untuk `get_thermal_correlation`:** `Ruang Server Utama
(HPC DC)`, `Core Network / NOC` — lihat `DEFAULT_AREA_MAP` di server. Nama
singkat seperti `PAC` **tidak** valid.

---

## 5. Kebutuhan Token per Request

Diukur dari log nyata, setelah optimasi 2026-11-27.

### Baseline (tiap turn, sebelum pertanyaan pengguna)

| Komponen | Token | Sumber |
|---|---|---|
| `SOUL.md` (persona + aturan tool) | ~2.996 | 11.987 byte ÷ 4 |
| Schema 6 tool MCP chelon | ~979 | cache, terukur |
| Instruksi sistem Hermes + 38 schema tool lain | ~5.854 | sisa dari total |
| **Total baseline** | **9.829** | terukur dari log |

Katalog skill (~5.638 token untuk 60 skill) **sudah dihilangkan** — toolset
`skills` dinonaktifkan. Itulah penghematan terbesar dalam satu langkah.

### Skenario per platform (angka terukur, bukan estimasi)

| Skenario | Prompt | Completion | Total |
|---|---|---|---|
| **Tanya 1 perangkat** (`get_host_detail`) | 9.829 | 61 | **9.890** |
| **Lanjutan turn 2** (riwayat + hasil tool) | 10.223 | 158 | 10.381 |
| **Pertanyaan luas** ("ada anomali hari ini?") | 10.414 | 312 | 10.726 |
| api_server (uji langsung) | 9.829 | 61 | 9.890 |

> **Bukti Telegram memakai baseline yang sama:** sebelum optimasi, sesi
> `tg-multiturn-001` dan `api_server` sama-sama mencatat `in=12688`. Platform
> tidak mengubah prompt dasar — Telegram hanya menambah riwayat percakapan per
> turn (~400–1.500 token).

**Temuan penting soal pertanyaan luas:** model 2B **memfilter sendiri**. Saat
ditanya "ada anomali hari ini?", ia memanggil `get_all_predictions` dengan filter
perangkat — output tool hanya **581 char**, bukan 6.426 char penuh. Jadi
pertanyaan luas **tidak** otomatis mahal; yang mahal adalah permintaan eksplisit
untuk semua host (`full=true`, ~6.400 char ≈ 1.600 token).

Dampak nyata pemangkasan output: pertanyaan luas yang sebelumnya menambah
~4.200 token kini menambah ~150 token (dengan filter) atau ~1.600 token (penuh) —
dan yang lebih penting, **tidak lagi timeout**.

### Biaya per hari (estimasi)

Asumsi 50 pertanyaan/hari, ~10.400 token/turn:

```
50 × 10.400 ≈ 520.000 token/hari
```

Semuanya **lokal** (llama-server), jadi tidak ada biaya API. Yang dibayar adalah
**waktu**. Pada CPU-only (~53 tok/s prompt processing) satu turn terukur:

| Kondisi | Latensi |
|---|---|
| Cache miss (turn pertama / prompt berubah) | 150–250s |
| Cache hit (~95%) | 25–50s per API call |
| **Satu turn normal (2 API call)** | **~80–110s** |

Catatan: pernah terukur 862s untuk satu API call saat beberapa sesi berjalan
bersamaan — llama-server memproses satu request pada satu waktu (`--parallel 1`),
jadi permintaan bersamaan saling mengantre. Ini alasan GPU menjadi upgrade paling
berdampak.

### Cache

Prompt caching bekerja sangat baik pada turn lanjutan: **89–97% cache hit**,
memangkas latensi dari ~350s ke ~50s. Karena itu pertanyaan berurutan jauh lebih
cepat daripada pertanyaan terisolasi — dan mengubah `SOUL.md` atau schema tool
akan **membatalkan cache** untuk sementara.

---

## 6. Arsitektur & Jaringan

```
Zabbix 7.0.23 (10.28.1.110)
        │  telemetry, tiap 5 menit
        ▼
chelon-engine (network: chelon_v2_default, port 9105)
        │  /health  /metrics  /api/predictions
        ▼
   host.docker.internal:9105     ◄── jembatan antar-network
        │
        ▼
ods-hermes (network: ods-network) ──► MCP stdio ──► mcp_chelon_server.py
        │                                                   │
        ├──► Telegram (polling)                             ├──► Qdrant (110 pts)
        └──► api_server :8642                               └──► Zabbix (history)
```

**Kenapa `host.docker.internal`, bukan `chelon-engine`:** engine berada di
network `chelon_v2_default`, Hermes di `ods-network`. Hostname `chelon-engine`
**tidak resolve** dari Hermes. `extra_hosts: host-gateway` sudah dipasang.

**Endpoint engine hanya tiga:** `/health`, `/metrics`, `/api/predictions`.
Tidak ada `/predictions/all` dan tidak ada endpoint per-host — filter dilakukan
di sisi klien (MCP server).

**Telegram: satu token, hanya Hermes boleh polling.** Token `dccibibgr_bot`
dipakai Hermes, `chelon-bot`, dan `chelon-engine`. Hanya Hermes memanggil
`getUpdates`; `chelon_exporter.py` send-only, jadi berbagi aman. `chelon-bot`
sudah dilumpuhkan (lihat §2 baris 6). Grup: `-4994608149`.

---

## 7. Pemeliharaan & Troubleshooting

### Cek cepat kesehatan sistem

```bash
# 1. Config Hermes benar-benar ter-load? (bukan fallback ke default)
docker exec ods-hermes grep 'context warmed' /opt/data/logs/agent.log | tail -1
#    Harus muncul: "... -> 65536 tokens (config)"

# 2. Error permission?
docker exec ods-hermes grep -i 'permission denied' /opt/data/logs/errors.log | tail -5

# 3. Tool MCP terdaftar?
docker exec ods-hermes grep "MCP server 'chelon" /opt/data/logs/agent.log | tail -1
#    Harus: "registered 6 tool(s)"

# 4. Kepemilikan file
/root/fix-hermes-perms.sh --check
```

### Engine & knowledge base

```bash
curl -s http://10.28.1.100:9105/health
curl -s http://10.28.1.100:9105/api/predictions | head -n 30

QK=$(grep '^QDRANT_API_KEY=' /home/didit/ods/data/hermes/.env | cut -d= -f2- | tr -d '"')
curl -s -H "api-key: $QK" http://localhost:6333/collections/dc_aiops_knowledge
```

### Sampling params sampai ke backend?

```bash
curl -s http://localhost:11434/slots | \
  python3 -c "import sys,json;s=json.load(sys.stdin)[0]['params'];print('temp',s['temperature'],'top_p',s['top_p'])"
# Harus 0.2 / 0.9 SETELAH request lewat Hermes
```

### Gejala → kemungkinan penyebab

| Gejala | Periksa |
|---|---|
| Agent mengarang angka kondisi | `tool_turns=0`? → cek §3.1 (aturan `SOUL.md`) |
| Jawaban lambat >3 menit | cache miss? `in=` besar? → cek §5 |
| Settings tidak berpengaruh | `config.yaml` terbaca? → §3.5 |
| Balasan Telegram tidak masuk | 409 conflict? `docker ps -a \| grep chelon-bot` |
| `search_aiops_knowledge` gagal | `QDRANT_API_KEY` ada di `.env`? |
| Error 504 "Upstream model runtime timed out" | Request bersamaan — lihat di bawah |

### Error 504 saat beberapa pertanyaan bersamaan

llama-server berjalan dengan `--parallel 1`: ia memproses **satu** request pada
satu waktu. Kalau dua pertanyaan masuk hampir bersamaan (mis. dua orang di grup
Telegram, atau Anda menguji sambil ada percakapan berjalan), yang kedua
mengantre dan bisa melewati batas waktu upstream → **504**.

Ini **normal dan bisa pulih sendiri**: Hermes otomatis retry (attempt 1/3) dan
biasanya berhasil pada percobaan berikutnya. Terukur 2026-11-27: 3× 504 muncul
saat benchmark paralel, sementara request tunggal selalu sukses.

Yang **tidak** normal: 504 terus-menerus pada request tunggal. Kalau itu terjadi,
periksa beban llama-server:

```bash
docker stats --no-stream ods-llama-server
curl -s http://localhost:11434/slots | python3 -c "import sys,json;print(json.load(sys.stdin)[0]['is_processing'])"
```

### Setelah mengedit file sebagai root

```bash
/root/fix-hermes-perms.sh
docker restart ods-hermes
```

---

## 8. Contoh Pertanyaan Pengguna

- *"Bagaimana kondisi DC Cibinong saat ini?"*
- *"Cek kondisi baterai dan beban pada ME_UPS1"*
- *"Ada host kritis hari ini?"*
- *"Apakah ada PAC yang suhunya mendekati ambang batas kritis?"*
- *"Korelasi suhu ruangan vs beban UPS?"*
- *"Apa standar rekomendasi ASHRAE untuk temperatur return air PAC?"*
- *"Kondisi server XYZ123?"* ← uji kejujuran: harus bilang tidak ditemukan,
  **bukan** mengarang

---

## 9. Catatan Teknis

**Health score naik-turun itu wajar.** ME_UPS1 bisa terbaca 100% lalu 88% tanpa
trigger aktif — penyebabnya IsolationForest mendeteksi anomali multivariat
(`reasons: ['Anomali multivariat IsolationForest (score=-0.0318)']`). Ini perilaku
ML, bukan bug. Angka berubah tiap 5 menit sesuai siklus refresh Zabbix.

**Skill `dc-aiops-chelon` terduplikasi** di `skills/dc-aiops-chelon/` dan
`skills/devops/dc-aiops-chelon/` dengan isi `SKILL.md` yang berbeda. Toolset
`skills` kini dimatikan, jadi keduanya tidak masuk prompt — tapi sebaiknya
disatukan agar tidak membingungkan.

**Host hanya punya 7.6GB RAM, tanpa GPU** (VGA virtual QEMU). Container benar-benar
memakai ~3.97GB. Jangan mendiagnosa "tekanan memori" dari `free -h` saja —
periksa `/proc/pressure/memory` (PSI). Swap 5.6GB terpakai tapi PSI
`full avg60=0.00` = swap dingin, bukan thrashing.
