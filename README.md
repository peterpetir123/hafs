# HAFS — Harness Agent From Scratch

Platform terminal untuk merancang, menguji, mengevaluasi, dan menjalankan **harness agent** deklaratif (YAML).

## Kenapa HAFS
Merekayasa harness agent itu boros token. HAFS memisahkan profil model menjadi:
- **`dev`** — model lokal gratis (mis. Qwen 3.5-9B lewat `llama-server` / vLLM / Ollama + `hafs gateway`) untuk iterasi struktur loop, tool, mode, skill, MCP, izin, dan batas.
- **`prod`** — LLM API pilihan Anda (BYOK lewat `secret://...`) yang **diblokir otomatis oleh Promotion Gate** sampai spec terbaru lulus run `dev` bersih.

## Fitur lengkap
- **Harness Spec v1** (`spec/harness.schema.json`): YAML tervalidasi dengan profil `dev`/`prod`, aturan budget keras untuk model berbayar, dan larangan API key inline.
- **Engine inti** (`src/hafs/engine.py`): agent loop, repair loop (JSON/argumen rusak tidak crash), circuit breaker (`repeat_call_limit`, `repeat_error_limit`), batas langkah/token/USD, dan context compaction (`none` / `truncate` / `summarize`).
- **Tool bawaan & sandbox** (`src/hafs/tools.py`, `src/hafs/sandbox.py`): `read_file`, `write_file`, `edit_file`, `list_dir`, `grep`, serta `bash` di dalam Linux namespace sandbox (`bubblewrap` + `prlimit`, tanpa jaringan, tanpa `/home`/`/etc/passwd`, env bersih).
- **Modes** (`src/hafs/modes.py`): mode default `plan` (read-only), `build`, dan `orkes` (`orchestrator`), plus mode kustom berbasis deskripsi kegunaan (via YAML, `--define-mode`, atau dibuat/dipindah langsung oleh agent lewat `create_mode` & `switch_mode` tanpa eskalasi izin).
- **Live Interactive Console** (`src/hafs/prompt_ui.py`): jalankan `hafs chat <spec.yaml>` lalu tekan **`/`** — dropdown pilihan fitur (`/plan`, `/build`, `/orkes`, `/mode`, `/modes`, `/tools`, `/skills`, `/mcp`, `/subagent`, `/status`, `/clear`, `/exit`) langsung muncul secara *real-time* ala OpenCode/Hermes.
- **Skills** (`src/hafs/skills.py`): progressive disclosure dari `SKILL.md` (frontmatter YAML) atau inline, dimuat sesuai kebutuhan lewat tool `load_skill`.
- **MCP Client & Built-in MCP Server** (`src/hafs/mcp.py`, `src/hafs/mcp_server.py`): stdlib JSON-RPC 2.0 (stdio & HTTP) untuk terhubung ke MCP eksternal (`mcp__<server>__<tool>`), **sekaligus** menyediakan `hafs mcp-serve` agar agent lain (Claude Code, OpenCode, Antigravity, Hermes, Cursor) bisa memakai HAFS sebagai **Skill + MCP** untuk membangun harness pengguna.
- **Sub-Agent** (`src/hafs/subagent.py`): tool `call_subagent` dengan batas kedalaman (`max_depth`), batas jumlah panggilan (`max_calls`), dan pembukuan token/budget bersama dengan run induk.
- **Trace, Replay & Eval** (`src/hafs/trace.py`, `src/hafs/evals.py`, `src/hafs/promotion.py`): simpan trace JSONL, `hafs replay` offline (0 panggilan LLM), `hafs eval`, `hafs compare` (deteksi transfer gap `dev` vs `prod`), dan `hafs promote`.
- **Gateway & Platform Multi-Tenant** (`src/hafs/gateway.py`, `src/hafs/store.py`, `src/hafs/server.py`): antrean/kuota inferensi lokal, SQLite store berversi + galeri fork publik, vault BYOK terenkripsi AES-256 + HMAC-SHA256 terikat tenant, dan API `hafs serve`.

## Persyaratan
- Python `>= 3.11`
- Linux dengan `bubblewrap` (`bwrap`) dan `util-linux` (`prlimit`) jika memakai tool `bash` sandboxed
- `openssl` jika memakai vault secret multi-tenant (`hafs secret` / `hafs serve`)
- Server inferensi lokal OpenAI-compatible (`llama-server`, vLLM, atau Ollama) untuk profil `dev`

## Instalasi & Quickstart

```bash
git clone https://github.com/peterpetir123/hafs.git
cd hafs
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Buat harness baru (basic, orchestrator, atau orkes dengan modes + subagents)
hafs init my-harness.yaml --template orkes
hafs validate my-harness.yaml
hafs mode list --spec my-harness.yaml

# Konsol interaktif (ketik '/' untuk langsung memunculkan popup fitur)
hafs chat my-harness.yaml

# Jalankan seluruh test suite
pytest -v
```

## Pakai HAFS sebagai Skill + MCP di Agent Anda

Repo ini sudah menyertakan **[`SKILL.md`](SKILL.md)** dan MCP Server bawaan (**`hafs mcp-serve`**) sehingga agent AI apa pun (Claude Code, OpenCode, Antigravity, Hermes, Cursor) bisa langsung membuat, memvalidasi, menguji, dan mempromosikan harness kustom milik pengguna:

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

Tools MCP yang diekspos: `hafs_get_schema`, `hafs_init_harness`, `hafs_validate_harness`, `hafs_create_skill`, `hafs_list_modes`, `hafs_replay_trace`, dan `hafs_check_promotion`.

Panduan langkah demi langkah lengkap tersedia di [TUTORIAL.md](TUTORIAL.md) dan [SKILL.md](SKILL.md).

## Lisensi
[Apache-2.0](LICENSE)
