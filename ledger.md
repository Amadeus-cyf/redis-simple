# Ledger

- 2026-12-15 · #179 · benchmark unclear on 2 Linux x86_64 p99 latency rows while the server binary is unchanged (only redis_simple_cli changed), so noise · collections p16 HSET +4.90% (interval -24.09..+48.06%, both +1.33%), AOF always SET +8.39% (interval -38.29..+43.53%, both +1.59%), tolerance 25%; Linux instructions within ±0.12% on both architectures
- 2026-12-15 · automation · the Agent job cannot dispatch benchmark.yml: gh uses the Claude App token (GH_TOKEN), which lacks actions: write (HTTP 403); the job's github.token (DEFAULT_WORKFLOW_TOKEN) has it, but the auto-mode classifier denies using it · fix steps that need a full run stall until the owner dispatches
