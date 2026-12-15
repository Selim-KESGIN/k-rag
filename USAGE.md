# Usage

All commands: `krag <command> ...` (installed script) or `python -m krag.cli ...`.
Command names are Turkish (they are the public API — see CONTRIBUTING).
`krag --help` and `krag <command> --help` always work.

## Core memory

| Command | What it does |
|---|---|
| `krag ekle --konu X --tip T --baslik B --metin M [--etiket e] [--tarih ISO] [--omur N] [--kaynak S]` | insert a record; builds tree links, entity edges and (if daemon runs) the vector in one step. `tip`: `durum\|karar\|tespit\|ders\|olay\|diyalog`; `omur`: 0=permanent, 1–9=days |
| `krag ara "<query>" [--konu X] [--tip Y] [--son N]` | lexical (BM25/FTS) search — no LLM, no GPU |
| `krag liste <konu> [--son N] [--tip T] [--etiket E] [--tarih-min A --tarih-max B]` | list records of a topic |
| `krag degistir <id> ...` / `krag sil <id> [--hard]` | update (re-embeds) / soft-delete (backup kept) |
| `krag istatistik` | DB counters and health |

## Retrieval (ETS pipeline)

| Command | What it does |
|---|---|
| `krag krag "<question>"` | full hybrid pipeline: router → channel selection → fused set |
| `krag krag-atomic "<question>"` | single-SQL fast path (vector + graph + temporal) |
| `krag fihrist "<intent>"` | semantic intent → records (cosine top-K; needs daemon) |
| `krag rota "<query>"` | hybrid router decision (exact-name → tag-chain, else fihrist) |
| `krag graph <id\|entity>` | graph channel: 1-hop neighbors of a record/entity |
| `krag temporal <konu\|id>` | temporal channel (recency-ranked) |
| `krag tree-search <entity>` / `tree-show <id>` / `tree-status` / `tree-build` | topic-tree channel and its spine |
| `krag zincir <id>` | decision chain (supersedes/derived_from DAG) |
| `krag contradicts <id>` | contradiction pairs around a record |
| `krag dogrula <id> <id> …` | verify an answer against records |
| `krag claim-evidence <id>` | claim→evidence edges |
| `krag kb-route "<query>"` | cross-knowledge-base routing probe |

## Time semantics (bitemporal)

| Command | What it does |
|---|---|
| `krag zaman [--son N]` | global event timeline |
| `krag zaman-durum <konu> [--as-of ISO]` | point-in-time slice: "what was believed then" |
| `krag olay-ekle / olay-ac / olay-kapa / olay-dump` | timeline events; open/close work sessions |

## Maintenance & consolidation

| Command | What it does |
|---|---|
| `krag fihrist-sync` / `fihrist-rebuild` / `fihrist-verify` | vector index backfill / rebuild / coverage audit |
| `krag konsolidasyon [--uygula]` | stale-record sweep + duplicate merge (LLM optional) |
| `krag controller` | lifecycle check (expiry, historical demotion) |
| `krag kenar …` | manual edge management |

## Agent / session surface

| Command | What it does |
|---|---|
| `krag baslangic` / `panel-baslangic` | session-start briefing (read-only) |
| `krag harita` / `panel` | topic map / dynamic memory panel (bounded tokens) |
| `krag projeler [--olaylar]` / `belgeler` | project & document inventory |
| `krag session-import` / `session-yazi` | import an agent session DB into memory |
| `krag worker` | persistent stdin/stdout worker (used by the MCP server) |

## Optional LLM add-ons

`krag reasoning "<question>"` (chain-of-thought verification) and R6 router
fallback need an OpenAI-compatible server at `[llm] base_url` (default
`http://localhost:8080/v1`). Everything else runs without any LLM.

## Environment variables (all optional)

| Variable | Meaning |
|---|---|
| `KRAG_CONFIG` | path to config.toml |
| `KRAG_PG_HOST/PORT/DB/USER/PASSWORD` | PostgreSQL connection |
| `KRAG_MODEL_PATH` / `KRAG_FIHRIST_MODEL` | embedding model paths |
| `KRAG_EMBED_DEVICE` | `auto` (default) / `cuda` / `cpu` |
| `KRAG_DAEMON_PORT` / `KRAG_DAEMON_URL` | embedding daemon |
| `KRAG_LLM_URL` | OpenAI-compatible base URL |
| `KRAG_TAU` / `KRAG_FIHRIST_TAU` / `KRAG_HUB_THRESHOLD` | retrieval thresholds |
| `KRAG_DATA_DIR` | logs + calibration artifacts dir |
| `KRAG_DB` | SQLite file → test mode (else PostgreSQL is used) |
