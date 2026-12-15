# Roadmap

Honest status: the core (bitemporal store, six-channel retrieval, MCP server,
CLI) is working and tested. The items below are the known open work, ordered by
leverage. Audit IDs (`M…`) refer to the internal 151-item audit spreadsheet.

## Now (highest leverage)

| Item | Notes |
|---|---|
| **Entity-graph backfill command** | Today edges are only created incrementally; a fresh DB needs `demo/seed.py`'s backfill step. Ship it as `krag entity-backfill` so self-hosted users can bootstrap from an existing corpus. `good-first-issue` |
| **Configurable text-search config** | The FTS trigger hardcodes the `turkish` configuration; make it `[pg] fts_config` (default `turkish`, e.g. `english`/`simple`). `good-first-issue` |
| **Pluggable embedder dimension** | `EXPECTED_DIM = 1024` is a module constant; read it from the model at daemon start so non-Turkish embedders can be swapped in. Prerequisite for English benchmarks |
| **LongMemEval adaptation** | No standard benchmark score yet (see README honesty section). Plan: run a 100-question subset with an English embedder, publish as preliminary. Needs the two items above |

## Next

| Item | Audit ref |
|---|---|
| Multi-dimensional memory value (access counters + importance, on top of existing decay) | M10 |
| Percentile-relative hub threshold (auto-recompute from degree distribution instead of fixed 61) | M137 follow-up |
| Consolidation v2: deterministic duplicate detection without LLM (LLM merge stays optional) | M105 |
| `reasoning` add-on hardening (needs OpenAI-compatible server; optional) | M106 |
| Session-import ergonomics (one-shot import from OpenCode/Claude session DBs) | — |

## Later / ideas

- Read-replica friendly deployment (hot standby PG)
- Prometheus metrics exporter for the daemon
- Windows support report (currently developed/tested on Linux)
- Translations of the docs (currently EN; code domain language is Turkish)

## Explicitly out of scope

- `tools/` (the owner's agent tooling — sonar, pyprobe, loomscan, tree-sitter)
- The kv-cache/PagedKV add-on (`krag_inject`) — separate publication candidate
- The legal-QA pipeline (`krag_hukuk`) — separate project
- Training recipe of the embedding model (results published, recipe private)
