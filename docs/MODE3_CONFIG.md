# Mode 3 (Local Ollama) — Konfigurasi Preflight untuk AI / Model Lokal

File ini diformat agar mudah dibaca oleh AI, agent, dan model lokal.
Sumber konfigurasi produksi: `ui.api.json` (privat, tidak di-commit).
Kontrak lengkap: [ADAPTIVE_PREFLIGHT.md](ADAPTIVE_PREFLIGHT.md) dan
CONTRACT §8.5.

## Ringkasan

Mode 3 memakai model lokal via Ollama untuk adaptive preflight capability
selection. Hanya aktif ketika `"preflight": {"mode": 3}` di `ui.api.json`.
Hanya `mode` yang wajib; semua field lain punya default.

## Struktur Konfigurasi (`preflight_mode3` di `ui.api.json`)

- **`provider`** (string, default `ollama`): harus `ollama`; nilai lain
  → Mode 0 dengan diagnosis `mode3_settings_invalid:provider`.
- **`endpoint`** (string, default `http://127.0.0.1:11434`): hanya
  loopback (`127.0.0.0/8`, `localhost`, `::1`, IPv4-mapped loopback),
  port valid, tanpa kredensial, query atau fragment. Nama host yang
  sekadar resolve ke loopback (`*.nip.io`, `localtest.me`) ditolak.
  Endpoint tidak valid → Mode 0 (`mode3_settings_invalid:endpoint`).
- **`model`** (string, default `functiongemma:270m`): nama model Ollama;
  string kosong memakai default, tipe non-string → Mode 0.
- **`device`** (string, default `cpu`): `cpu`, `gpu` atau `auto`; nilai
  lain dinormalisasi menjadi `cpu`.
- **`context_length`** (integer, default 1024): rentang 256–32768.
- **`max_output_tokens`** (integer, default 32): rentang 32–8192; satu
  ronde selector tetap dibatasi 24 token.
- **`max_deadline_ms`** (integer, default 30000): ceiling seluruh operasi
  Mode 3. Hook dibatasi 7,2 s; worker mendapat budget penuh.
- **`keep_alive`** (integer, default -1): Ollama `keep_alive` (-1 menahan
  runner tetap dimuat).
- **`idle_threshold`** (integer, default 15): menit tanpa aktivitas
  sebelum hibernate (1–1440).
- **`auto_install`** (boolean, default false): izinkan worker meng-install
  Ollama bila belum ada (opt-in).

Integer di luar rentang di-clamp; nilai bukan integer memakai default.

### Perbedaan `deadline_ms` vs `max_deadline_ms`

- `deadline_ms` (deprecated): alias lama untuk Mode 3.
- `max_deadline_ms`: ceiling baru. Hook memakai
  `min(max_deadline_ms / 1000, 7.2 s)`; worker provisioning memakai
  budget `max_deadline_ms` penuh (default 30 s).

## Alur End-to-End Mode 3

### 1. Mode 3 dipilih (`ui.api.json` mode = 3)

Setiap prompt, `preflight_context()`:

1. Membaca dan memvalidasi `ui.api.json` secara fresh.
2. `notify_mode_change(3, ...)` → state `mode=3`,
   `shutdown_requested=false`.
3. `_ensure_lifecycle_worker(config)` → spawn worker `--daemon` jika
   belum ada (worker lama dengan fingerprint berbeda diminta berhenti;
   prompt berikutnya men-spawn worker baru).
4. `_mode3_readiness(config)` → cek cepat `/api/tags` (0,5 s). Jika
   service atau model belum siap: provisioning jalan di background dan
   prompt ini fallback ke Mode 0 (`ollama_provision_failed`).
5. `run_local_selection()` → satu ronde `/api/chat` dengan JSON schema
   (`id` ∈ enam kandidat teratas + `none`); tanpa kandidat → abstain
   tanpa memanggil model.
6. `build_package()` → resolusi ID ke skill/plugin/mcp/tool.
7. `render_package()` → konteks terbatas 400 token.
8. `_touch_lifecycle_used(config)` → `last_used=now`, `ae_loaded=true`.

### 2. Mode berubah dari 3 ke 0/1/2

`notify_mode_change(mode ≠ 3)`:

1. Baca state; jika sebelumnya mode=3 → set `shutdown_requested=true`.
2. Jika `ae_loaded=true` dan worker tidak hidup → `unload_model()`
   (POST `keep_alive: 0` ke `/api/generate`).
3. Worker pada poll berikutnya: `_hibernate()` → `clear_state()` → exit.

### 3. Mode 3 aktif tetapi AE idle > `idle_threshold` menit

Worker loop setiap iterasi:

1. Baca state.
2. Jika `shutdown_requested` → hibernate, clear state, exit.
3. Hitung `idle_seconds = now - last_used`.
4. Jika `idle_seconds > idle_threshold * 60` → `_hibernate()` →
   `clear_state()` → exit. `_hibernate` = `unload_model` + stop monitor.
5. Jika `!ae_loaded` → coba provision dalam budget `max_deadline_ms`.

## Auto-Deploy, Auto-Config, Auto-Usage

- **Auto-deploy** (`mode3_lifecycle.py`, `mode3_auto_provision.py`):
  worker detached menjalankan start service / pull model (install hanya
  dengan `auto_install: true`); jalur prompt tidak pernah menunggu.
- **Auto-config** (`adaptive_preflight.py`): `load_model_config()`
  membaca `preflight_mode3`, mengisi default, dan menolak setelan tidak
  aman (fail closed).
- **Auto-usage** (`adaptive_preflight.py`): cabang `MODE_LOCAL` di
  `preflight_context()` memilih kapabilitas saat model siap.
- **Idle hibernate** (`mode3_lifecycle.py`): worker membandingkan
  `last_used` dengan `idle_threshold * 60`.
- **Mode switch off** (`mode3_lifecycle.py`): `notify_mode_change` set
  shutdown; worker unload model dan clear state.

## Verifikasi (Bukti)

```bash
# Status live (konfigurasi, kesiapan Ollama, worker)
python3 unified-integration/scripts/adaptive_preflight.py --status x y
# Satu prompt nyata lewat mode yang dikonfigurasi (atau --mode 0|1|2|3)
python3 unified-integration/scripts/adaptive_preflight.py \
  claude-code "extract tables from a PDF invoice"
# Seluruh regression suite (unittest + suite pytest Mode 3)
python3 unified-integration/tests/run-tests.py
```

Suite pytest Mode 3 (`test_mode3_runtime.py`, `test_mode3_lifecycle.py`,
`test_mode3_e2e.py`, `test_mode3_security.py`,
`test_mode3_comprehensive.py`, `test_provision_ollama_comprehensive.py`)
bersifat hermetic: `tests/conftest.py` mencegah worker detached dan
provisioning background menyentuh jaringan.

## File yang Terlibat (Hanya Mode 3)

- `unified-integration/scripts/adaptive_preflight.py`: entry point
  `preflight_context`, validasi `load_model_config`, validator loopback
  kanonik, pemanggilan Ollama, fallback Mode 0.
- `unified-integration/scripts/mode3_auto_provision.py`: provisioning
  Ollama (start/pull, install opt-in) dan cek kesiapan cepat.
- `unified-integration/scripts/mode3_lifecycle.py`: state JSON
  (atomic + flock), worker daemon, hibernasi, unload model.
- `unified-integration/config/ui.api.schema.json`: JSON schema
  `ui.api.json`.
- `ui.api.example.json`: template contoh.

## Catatan: Preflight Tidak Membaca PDF

Input preflight hanya task intent (teks), ID kandidat dari registry lokal,
dan respons Ollama (JSON via HTTP). File PDF di repository milik fitur
lain, bukan preflight Mode 3.
