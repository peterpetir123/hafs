# Tutorial HAFS: Membuat Harness dari Nol (Terminal)

## 0. Persiapan (sekali saja)

```bash
# Dari direktori repo hafs:
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
hafs --help        # pastikan perintah dikenali
```

Nyalakan model lokal OpenAI-compatible (mis. `llama-server` / vLLM / Ollama) dan gateway di 2 terminal terpisah:

```bash
# Terminal A: server model lokal (sesuaikan path binary & file GGUF Anda)
llama-server \
  -m /path/to/Qwen3.5-9B.gguf \
  --port 8000 --host 127.0.0.1 -c 8192

# Terminal B: gateway (antrean + kuota)
hafs gateway --upstream http://127.0.0.1:8000/v1 --port 8080 --max-concurrency 1
```

Terminal kerja Anda (C):

```bash
export HAFS_QWEN_URL=http://127.0.0.1:8080/v1
mkdir -p ~/proyek-harness && cd ~/proyek-harness     # folder kerja = workspace agent
```

> Tanpa gateway, lewati Terminal B dan pakai `HAFS_QWEN_URL=http://127.0.0.1:8000/v1`.

## 1. Buat harness

```bash
hafs init my-harness.yaml
hafs validate my-harness.yaml      # harus mencetak VALID
```

Edit `my-harness.yaml`. Bagian yang Anda ubah:

| Field | Fungsi |
|---|---|
| `name` | huruf kecil, angka, `-` |
| `system_prompt` | instruksi agent (inti harness Anda) |
| `tools` | pilih dari: `read_file`, `list_dir`, `grep`, `write_file`, `edit_file`, `bash`, `call_subagent` |
| `default_mode` / `modes` | mode default (`plan`, `build`, `orchestrator`) + mode kustom cukup isi `description` kegunaan |
| `skills` | folder/file `SKILL.md` atau inline (`load_skill` otomatis tersedia untuk agent) |
| `mcp_servers` | server MCP stdio (`command`) atau HTTP (`url`), tool muncul sebagai `mcp__<server>__<tool>` |
| `subagents` | aktifkan `call_subagent` dengan batas `max_depth`, `max_calls`, `max_steps_per_call` |
| `permissions.default` | `allow` / `ask` (tanya Anda `[y/N]`) / `deny` |
| `permissions.rules` | aturan per tool, mis. `write_file: ask`, `bash: deny` |
| `permissions.paths` | agent hanya boleh menyentuh path ini (relatif ke workspace) |
| `context` | batas konteks dan pemotongan output tool |
| `models.dev` | `provider: hafs-qwen` (gratis, lokal) |
| `models.prod` | API berbayar Anda (isi nanti, lihat langkah 6) |
| `limits` | `max_steps`, `max_tokens_per_run`, batas ulang panggilan/error (circuit breaker) |

Contoh harness "pemeriksa kode" (ganti isi file):

```yaml
version: 1
name: pemeriksa-kode
system_prompt: |
  Kamu pemeriksa kode. Selalu baca file dengan tool sebelum menjawab.
  Jawab singkat dalam Bahasa Indonesia.
tools: [read_file, list_dir, grep]
permissions:
  default: deny
  rules: {read_file: allow, list_dir: allow, grep: allow}
  paths: [.]
context: {max_tokens: 6000, tool_output_max_chars: 4000, compaction: truncate}
models:
  dev:  {provider: hafs-qwen}
  prod: {provider: gemini, id: GANTI_NAMA_MODEL, key_ref: "secret://GEMINI_API_KEY"}
limits:
  max_steps: 15
  max_tokens_per_run: 50000
  budget_usd_per_run: 1.0
  budget_usd_per_day: 10.0
```

## 2. Jalankan di `dev` (Qwen lokal, gratis)

```bash
mkdir -p src && echo "def add(a,b): return a-b" > src/calc.py   # file contoh

hafs run my-harness.yaml "Baca src/calc.py dan jelaskan bug-nya" --profile dev
```

> Default `--max-tokens` sekarang `768` agar token "berpikir" Qwen tidak menghabiskan ruang jawaban akhir.

Opsi berguna:

- `--mode plan|build|orchestrator|<kustom>` : pilih mode awal
- `--define-mode "auditor=Audit keamanan tanpa ubah file"` : tambah mode kustom langsung dari CLI (bisa diulang)
- `--yes` : setujui otomatis tool berizin `ask`
- `--dry-run` : batasi 2 langkah
- `--trace-out file.jsonl` : pilih lokasi trace

## 2b. Memakai Mode, Skill, MCP, dan Sub-Agent

Buat harness orchestrator lengkap langsung dari template:

```bash
hafs init orch.yaml --template orchestrator
hafs mode list --spec orch.yaml
hafs skill create code-reviewer --description "Audit bug dan keamanan kode"
```

Atau lihat contoh siap pakai di `spec/orchestrator-example.yaml` (sudah menyertakan `modes`, `skills: [./examples/skills]`, `mcp_servers.calc` via `examples/mcp_calc.py`, dan `subagents`).

Saat berjalan, agent otomatis bisa:
- Memanggil `create_mode(name, description, read_only?, tools?)` untuk membuat mode baru dari deskripsi kegunaan, dan `switch_mode(mode)` untuk berpindah (mode `plan` memblokir `write_file`/`edit_file`/`bash`, mode `orkes`/`orchestrator` untuk delegasi).
- Memanggil `load_skill(name)` untuk membaca instruksi lengkap `SKILL.md` saat dibutuhkan.
- Memanggil tool MCP (`mcp__<server>__<tool>`) dengan izin dikontrol lewat `permissions.rules: {"mcp:<server>": allow|ask|deny}`.
- Memanggil `call_subagent(task, mode, role)` dengan token & budget USD otomatis masuk ke batas run induk.

## 2c. Konsol Interaktif & Slash Commands (`/`)

Jalankan harness dalam mode interaktif REPL:

```bash
hafs chat orch.yaml
# atau:
hafs run orch.yaml
```

Di dalam konsol:
- Ketik **`/`** atau tekan **Tab** $\rightarrow$ langsung memunculkan menu semua fitur & perintah.
- Ketik **`/mode plan`** $\rightarrow$ beralih ke mode read-only (analisis codebase tanpa ubah file).
- Ketik **`/mode build`** $\rightarrow$ beralih ke mode coding, edit file & sandbox test.
- Ketik **`/mode orkes`** $\rightarrow$ beralih ke mode orkestrator (delegasi subtugas ke sub-agent).
- Ketik **`/modes`** $\rightarrow$ daftar lengkap semua mode aktif & kustom.
- Ketik **`/tools`** $\rightarrow$ daftar tool yang aktif dan diizinkan pada mode saat ini.
- Ketik **`/skills`** $\rightarrow$ daftar skill terpasang, atau `/skill load <nama>` untuk memuat instruksi.
- Ketik **`/mcp`** $\rightarrow$ status server MCP dan tool eksternal yang terhubung.
- Ketik **`/subagent`** $\rightarrow$ batas kedalaman & kuota delegasi sub-agent.
- Ketik **`/status`** $\rightarrow$ info model, profil, dan token terpakai.
- Ketik **`/clear`** $\rightarrow$ reset riwayat percakapan.
- Ketik **`/exit`** $\rightarrow$ selesai.

## 3. Debug tanpa token: replay

```bash
hafs replay .hafs/runs/pemeriksa-kode/*-dev.jsonl --spec my-harness.yaml
```

Memutar ulang respons model yang direkam dengan **0 panggilan LLM**, tetapi tool dan izin dijalankan
ulang dengan spec **saat ini**. Cara cepat menguji perubahan `permissions`/`tools`: ubah YAML, replay,
lihat apakah hasilnya berubah.

## 4. Uji otomatis: eval

Buat `eval.yaml`:

```yaml
name: smoke
cases:
  - id: baca-calc
    prompt: "Baca src/calc.py dan sebutkan bug-nya."
    expect_tools: [read_file]
    expect_contains: ["a-b"]
    max_steps: 4
    max_tool_errors: 0
```

```bash
hafs eval my-harness.yaml eval.yaml --profile dev --max-tokens 768
```

Cek yang tersedia: `expect_status`, `expect_tools`, `expect_contains`, `expect_not_contains`,
`max_steps`, `max_tool_errors`. Hasil JSON di `.hafs/evals/`.

## 5. Promotion gate (pengaman biaya)

```bash
hafs promote my-harness.yaml --eval-report .hafs/evals/pemeriksa-kode/<file>.json --usd-per-1k 0.002
```

`prod` **ditolak** kecuali: trace `dev` terakhir selesai bersih, **spec tidak berubah** sejak itu
(hash sama), tidak ada tool error, dan (jika diberikan) eval `dev` 100% lulus. Mengubah
`system_prompt`/`tools`/`permissions`/`limits` membatalkan status lulus, jadi jalankan `dev` lagi.
Mengubah `models.prod` tidak membatalkannya.

## 6. Jalankan di `prod` (API berbayar, BYOK)

```bash
export GEMINI_API_KEY="isi-key-anda"          # nama = bagian setelah secret://
hafs run my-harness.yaml "Baca src/calc.py dan jelaskan bug-nya" --profile prod --dry-run
```

Mulai dengan `--dry-run` (maks 2 langkah) untuk melihat biaya. Provider siap pakai: `gemini`,
`openai`, `openrouter`; provider lain wajib mengisi `base_url:` (endpoint OpenAI-compatible). Key
tidak pernah ditulis di YAML (hanya `secret://NAMA`) dan tidak masuk trace.

## 7. Mode platform multi-user (opsional)

```bash
export HAFS_MASTER_KEY="string-acak-minimal-16-karakter"
hafs tenant budi                               # cetak token, simpan
hafs secret set --tenant budi GEMINI_API_KEY --from-env GEMINI_API_KEY
hafs push my-harness.yaml --tenant budi --public     # versi otomatis v1, v2, ...
hafs list --public ; hafs fork budi/pemeriksa-kode --tenant sari --as salinan
hafs serve --port 9000                         # API HTTP multi-tenant
```

## Batasan saat ini (jujur)

- `bash` berjalan di sandbox tanpa jaringan (tidak bisa `pip install`/`curl`).
- Pada server multi-tenant `hafs serve`, MCP berbasis stdio (`command`) dinonaktifkan secara default demi keamanan host (hanya MCP HTTP `url` yang diizinkan kecuali diaktifkan admin).
- Qwen lokal sekitar 2 token/detik di CPU: satu run bisa 2–5 menit. Untuk `orchestrator` + `call_subagent`, gunakan prompt singkat atau jalankan Qwen di GPU agar lebih cepat.
- Hasil di Qwen tidak menjamin kualitas di model prod (hanya menangkap bug struktural). Jalankan `eval`
  di `prod` juga lalu `hafs compare dev.json prod.json`.
- Antarmuka hanya terminal (sesuai permintaan Anda).
- Lisensi bobot Qwen belum saya cek, perlu jika dibuka ke publik.
