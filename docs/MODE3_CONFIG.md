# Mode 3 (Local Ollama) — Konfigurasi Preflight untuk AI / Model Lokal

File ini diformat untuk mudah dibaca oleh AI, Agent, dan model lokal (bukan PDF).
Sumber konfigurasi produksi: `ui.api.json` (read-only referensi, tidak diubah).

## Ringkasan

Mode 3 menggunakan model lokal via Ollama untuk adaptive preflight capability selection.
Hanya aktif ketika `"preflight": {"mode": 3}` di `ui.api.json`.

## Struktur Konfigurasi (`preflight_mode3` di `ui.api.json`)

| Field | Tipe | Default | Deskripsi |
|-------|------|---------|-----------|
| `provider` | string | `ollama` | Harus `ollama` |
| `endpoint` | string | `http://127.0.0.1:11434` | Endpoint Ollama lokal (hanya loopback) |
| `model` | string | `functiongemma:270m` | Nama model Ollama |
| `device` | string | `cpu` | `cpu` \| `gpu` \| `auto` |
| `context_length` | integer | 1024 | Context window (256–32768) |
| `max_output_tokens` | integer | 32 | Max output tokens (32–8192) |
| `max_deadline_ms` | integer | 30000 | Ceiling keseluruhan operasi Mode 3 (ms). Hook terbatas 7.2 s; worker full budget. Bukan angka mutlak kecuali tercapai. |
| `keep_alive` | integer | -1 | Ollama keep_alive (-1 pin runner) |
| `idle_threshold` | integer | 15 | Menit inaktivitas sebelum hibernate (1–1440) |
| `auto_install` | boolean | false | Auto-install Ollama jika belum ada (opt-in) |

### Perbedaan `deadline_ms` vs `max_deadline_ms`

- `deadline_ms` (deprecated): alias lama untuk Mode 3, masih diabaikan untuk hook.
- `max_deadline_ms`: ceiling baru. Hook menggunakan `min(max_deadline_ms / 1000, 7.2 s)`. Worker provisioning menggunakan full `max_deadline_ms` budget (default 30 s). Tidak ada pemaksaan absolut kecuali threshold tercapai.

## Alur End-to-End Mode 3

### 1. Mode 3 dipilih (`ui.api.json` mode = 3)

Setiap prompt, `preflight_context()`:

1. Baca `ui.api.json` secara fresh (auto-config per prompt)
2. `notify_mode_change(3, ...)` → tulis state: `mode=3`, `shutdown_requested=false`, `last_used=now`
3. `_ensure_lifecycle_worker(config)` → spawn worker daemon `--daemon` jika belum ada
4. `ensure_model_ready_for_preflight(config, auto_install=...)` → auto-deploy:
   - Cek Ollama binary terinstall
   - Cek service `/api/tags` berjalan
   - Cek model tersedia, pull jika belum
   - Jika gagal → fallback Mode 0 dengan diagnosis `ollama_provision_failed`
5. `run_local_selection()` → satu ronde Ollama `/api/chat` dengan compact JSON schema
6. `build_package()` → resolusi ID ke skill/plugin/mcp/tool
7. `render_package()` → konteks terbatas 400 token
8. `_touch_lifecycle_used(config)` → state: `last_used=now`, `ae_loaded=true`

### 2. Mode berubah dari 3 ke 0/1/2

`notify_mode_change(mode ≠ 3)`:

1. Baca state; jika sebelumnya mode=3 → set `shutdown_requested=true`, `mode=baru`
2. Jika `ae_loaded=true` dan worker PID tidak hidup → `unload_model()` (POST `keep_alive:0` ke `/api/generate`)
3. Worker daemon pada poll berikutnya: `shutdown_requested` → `_hibernate()` → `clear_state()` → exit

### 3. Mode 3 aktif tapi AE idle > `idle_threshold` menit

Worker loop setiap iterasi:

1. Baca state
2. Jika `shutdown_requested` → hibernate + clear state + exit
3. Hitung `idle_seconds = now - last_used`
4. Jika `idle_seconds > idle_threshold * 60` → `_hibernate()` → `clear_state()` → exit
   - `_hibernate`: `unload_model` (keep_alive:0) + `stop_background_monitors()`
5. Jika `!ae_loaded` → coba provision dalam budget `max_deadline_ms`

## Auto-Deploy, Auto-Config, Auto-Usage

| Fitur | Implementasi | Berkas |
|-------|-------------|--------|
| **Auto-deploy** | `ensure_model_ready_for_preflight()` cek install/start/pull Ollama sebelum setiap selection | `mode3_auto_provision.py` |
| **Auto-config** | `load_model_config()` baca `preflight_mode3` + smart defaults untuk field yang hilang | `adaptive_preflight.py` |
| **Auto-usage** | `preflight_context()` cabang `MODE_LOCAL` otomatis provision lalu select saat mode 3 | `adaptive_preflight.py` |
| **Idle hibernate** | Worker cek `last_used` vs `idle_threshold * 60`, hibernate jika melebihi | `mode3_lifecycle.py` |
| **Mode switch off** | `notify_mode_change(mode≠3)` set shutdown, worker unload + clear state | `mode3_lifecycle.py` |

## Verifikasi (Bukti)

Jalankan test suite Mode 3:

```bash
cd /root/project/AgentEnhancements/unified-integration/tests
python3 -m pytest test_mode3_lifecycle.py -v
python3 -m pytest test_mode3_comprehensive.py test_mode3_e2e.py test_mode3_security.py -v
```

Hasil yang diharapkan: semua tes lolos, termasuk:
- `test_mode3_max_deadline_ms_parsed_from_temp_config`
- `test_mode3_hook_deadline_stays_capped_at_7_2_seconds`
- `test_mode3_provisioning_budget_uses_full_max_deadline`
- `test_idle_threshold_is_parsed_and_clamped_to_minutes`
- `test_worker_loop_hibernates_after_idle_threshold`
- `test_worker_loop_unloads_and_exits_on_shutdown`
- `test_example_configs_have_canonical_preflight_keys`
- `test_production_config_validates_with_schema`

## File yang Terlibat (Hanya Mode 3)

| Berkas | Peran |
|--------|-------|
| `unified-integration/scripts/adaptive_preflight.py` | Entry point `preflight_context`, `load_model_config`, pemanggilan Ollama, fallback Mode 0 |
| `unified-integration/scripts/mode3_auto_provision.py` | Auto-provisioning Ollama (install/start/pull), background health monitor |
| `unified-integration/scripts/mode3_lifecycle.py` | State JSON (atomic+flock), worker daemon, hibernasi by `idle_threshold`, unload model |
| `unified-integration/config/ui.api.schema.json` | JSON schema untuk validasi `ui.api.json` |
| `ui.api.json` | Production config (read-only, mode 3 aktif) |
| `ui.api.example.json` | Template contoh (disesuaikan dengan produksi) |

## Catatan: Tidak Ada PDF yang Dibaca Preflight

Preflight **tidak membaca file PDF**. Input preflight adalah task intent (teks), ringkasan katalog (JSON dari registry), dan respons Ollama (JSON via HTTP). File PDF yang mungkin diamati di repository adalah bagian dari fitur lain (documents pipeline), bukan preflight Mode 3. Dokumentasi ini (`.md`) dibuat sebagai pengganti yang lebih mudah dibaca AI dan model lokal.

## Tidak Disentuh

Workflow Mode 0, Mode 1, dan Mode 2 tidak diubah dalam implementasi ini. Fokus eksklusif pada Mode 3.