# HAFS: Scope (Fase 0)

## Apa itu HAFS
Platform tempat orang membuat **harness agent** mereka sendiri (loop agent, tool, izin, konteks, batas).
Harness didefinisikan sebagai **data** (YAML, lihat `spec/harness.schema.json`), bukan kode.

## Proposisi nilai
Merekayasa harness boros token. HAFS menyediakan model lokal (Qwen 3.5-9B modifikasi) sebagai
**model dev gratis** untuk iterasi, sehingga harness yang rusak tidak membakar biaya LLM API.
Produksi memakai LLM API pilihan pengguna (BYOK).

## Prinsip
1. Harness yang belum lolos di `dev` tidak boleh menyentuh `prod` (promotion gate).
2. Qwen menangkap bug **struktural** (loop, format, tool, izin). Bug **perilaku** hanya terlihat di model prod.
   Karena itu `prod` tetap wajib punya budget cap dan circuit breaker.
3. Sandbox adalah syarat sebelum ada pengguna eksternal.

## Target (asumsi default, belum dikonfirmasi)
- Pengguna: developer (spec YAML).
- Hosted, engine open-source.
- Qwen di vLLM, 1 GPU, 5-10 pengguna bersamaan.

## Non-goals (MVP)
- Multi-agent / sub-agent, marketplace, billing, builder visual, fine-tuning sebagai layanan.

## MVP
Engine inti (constrained decoding + repair loop) · Harness Spec dev/prod · gateway Qwen dengan antrean ·
sandbox · trace + record/replay · promotion gate + budget cap + circuit breaker · UI minimal.

## Status
- [x] Fase 0: scope, skema spec, skrip benchmark
- [x] Fase 1: engine inti (loop, provider adapter, tool registry, repair loop, circuit breaker, compaction)
- [x] Fase 2: CLI terminal, trace JSONL, record/replay, promotion gate dev→prod
- [x] Fase 3: sandbox terisolasi (`bubblewrap` + `prlimit`) & gateway antrean/kuota Qwen
- [x] Fase 4: eval harness otomatis (`hafs eval`, `hafs compare`, integrasi promotion gate)
- [x] Fase 5: platform multi-tenant terminal (SQLite store, encrypted BYOK vault, versioning, public fork, API `hafs serve`)
- [x] Fase 6: ekstensi lengkap — Skills (`SKILL.md`), Modes (`plan`/`build`/`orchestrator` + kustom & dinamis), MCP Client (stdio & HTTP), Sub-Agent (`call_subagent` dengan budget bersama), `edit_file`, dan dokumentasi `README.md` / `TUTORIAL.md`
