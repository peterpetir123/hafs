---
name: hafs-harness-builder
description: >
  Bangun, konfigurasi, uji, dan promosikan AI agent harness buatan sendiri dari nol menggunakan
  HAFS (Harness Agent From Scratch) beserta MCP Server dan tool bawaannya. Gunakan skill ini
  setiap kali pengguna ingin membuat agent harness kustom (YAML deklaratif), mengatur mode kerja
  (plan, build, orkes/orchestrator, kustom), memasang skill/MCP/sub-agent, menguji di sandbox
  Bubblewrap, melakukan replay offline, atau mempromosikan harness dari dev (model lokal gratis)
  ke prod (BYOK API).
---

# HAFS Harness Builder Skill (Tools + MCP)

Skill ini membekali agent AI (OpenCode, Claude Code, Antigravity, Hermes, Cursor, dll.) untuk
membantu pengguna merancang dan membangun **agent harness** mereka sendiri dari nol menggunakan
**HAFS (Harness Agent From Scratch)**.

## 1. Instalasi & Koneksi MCP Server

Pastikan `hafs` sudah terpasang:

```bash
git clone https://github.com/peterpetir123/hafs.git
cd hafs
pip install -e .
```

Hubungkan MCP Server HAFS (`hafs mcp-serve`, stdio JSON-RPC 2.0, zero dependency tambahan) ke agent Anda:

```json
{
  "mcpServers": {
    "hafs": {
      "command": "hafs",
      "args": ["mcp-serve", "--workspace", "."]
    }
  }
}
```

Atau via `python3 -m hafs mcp-serve --workspace .`.

## 2. Daftar MCP Tools Tersedia

Setelah MCP `hafs` terhubung, gunakan tool berikut:

| Tool MCP | Kegunaan |
| :--- | :--- |
| `hafs_get_schema` | Membaca `harness.schema.json` lengkap agar tidak menebak field YAML |
| `hafs_init_harness` | Membuat file harness YAML baru (`basic`, `orchestrator`, atau `orkes`) lengkap dengan mode, skills, MCP servers, permissions, dan limits |
| `hafs_validate_harness` | Memvalidasi spec YAML terhadap JSON Schema dan mengembalikan hash, tools, modes, skills, dan daftar MCP |
| `hafs_create_skill` | Membuat folder skill baru (`SKILL.md`) untuk dipasang ke harness pengguna |
| `hafs_list_modes` | Melihat semua mode bawaan (`plan`, `build`, `orkes`, `orchestrator`) dan mode kustom pada spec |
| `hafs_replay_trace` | Memutar ulang trace JSONL secara offline (0 token LLM) untuk menguji perubahan izin/mode/tool |
| `hafs_check_promotion` | Menjalankan Promotion Gate sebelum harness boleh dijalankan pada profil `prod` (BYOK) |

Jika MCP belum aktif, seluruh operasi yang sama juga tersedia langsung lewat CLI `hafs`:
`hafs init`, `hafs validate`, `hafs skill create`, `hafs mode list`, `hafs chat`, `hafs run`, `hafs replay`, `hafs eval`, `hafs promote`.

## 3. Alur Kerja Membangun Harness untuk Pengguna

Ikuti langkah ini secara berurutan:

1. **Pahami Kebutuhan Pengguna (singkat & konkret):**
   - Tujuan utama agent (mis. coding assistant, reviewer read-only, orchestrator multi-agent, otomasi DevOps).
   - Mode awal & mode tambahan: bawaan `plan` (read-only), `build` (coding + sandbox), `orkes` (delegasi sub-agent), plus mode kustom bila diperlukan.
   - Skill tambahan (`SKILL.md`) dan server MCP eksternal (`command` stdio atau `url` HTTP) yang dibutuhkan.
   - Profil `dev` (default: model lokal `hafs-qwen` gratis) dan `prod` (BYOK via `secret://...`, mis. Gemini/OpenAI/OpenRouter).

2. **Scaffold Harness & Skill:**
   - Panggil `hafs_init_harness` (atau `hafs init my-agent.yaml --template orkes`) dengan `tools`, `custom_modes`, `skills`, `mcp_servers`, dan `permissions` sesuai prinsip *least privilege* (`read_file`/`grep`/`list_dir` → `allow`, `write_file`/`edit_file`/`bash` → `ask` atau sesuai izin pengguna, MCP per-server via `"mcp:<nama>": allow|ask|deny`).
   - Bila pengguna butuh keahlian spesifik, buat dengan `hafs_create_skill` dan daftarkan direktorinya di field `skills:`.

3. **Validasi & Inspeksi:**
   - Panggil `hafs_validate_harness` untuk memastikan YAML 100% sesuai schema (`harness.schema.json`).
   - Panggil `hafs_list_modes` untuk memastikan mode `plan`, `build`, `orkes`, dan mode kustom terbaca.

4. **Uji di Lokal (`dev`) & Replay Offline:**
   - Jalankan konsol interaktif dengan live `/` dropdown menu:
     ```bash
     hafs chat my-agent.yaml
     ```
     Di dalam konsol, pengguna cukup tekan **`/`** untuk membuka menu pilihan langsung (`/plan`, `/build`, `/orkes`, `/mode`, `/modes`, `/tools`, `/skills`, `/mcp`, `/subagent`, `/status`, `/clear`, `/exit`).
   - Atau jalankan one-shot run / eval suite:
     ```bash
     hafs run my-agent.yaml "Analisis struktur proyek ini" --profile dev
     hafs replay .hafs/runs/<nama>/*-dev.jsonl --spec my-agent.yaml
     ```

5. **Promotion Gate ke `prod`:**
   - Panggil `hafs_check_promotion` (atau `hafs promote my-agent.yaml`) untuk memverifikasi hash spec cocok dengan dev-run bersih, bebas circuit-breaker, dan berada dalam batas budget USD sebelum mengaktifkan `--profile prod`.

## 4. Aturan Keamanan Wajib
- Jangan pernah menaruh API key asli di dalam YAML; selalu gunakan referensi `secret://NAMA_KEY`.
- Jangan menonaktifkan isolasi sandbox Bubblewrap atau Promotion Gate demi melewati error.
- Gunakan mode `plan` (read-only) untuk inspeksi awal dan `build` / `orkes` saat eksekusi.
