# k-rag — feature specification & audit status

This is the public view of the project's internal audit: a 151-item canonical
inventory built by scanning 20+ planning documents and then mapping every item
to code and, where possible, to a **run with output** ("evidence over claims").
Audit IDs (`M…`) are kept for traceability with [ROADMAP.md](../ROADMAP.md).

**Distribution (2026-12-15):** 81 implemented & run-verified · 13 decisions ·
9 awaiting parallel work · 20 open · 28 not implemented.

Status legend: ✅ implemented (verified) · 🟡 partial · 🔜 planned (see ROADMAP).

## Bitemporal core

| ID | Feature | Status |
|---|---|---|
| M01 | Bitemporal record model (`recorded_at` + `valid_from`/`valid_to`) | ✅ |
| M02 | Record-level point-in-time queries (`--as-of`) | ✅ |
| M03 | `zaman-durum` — point-in-time state reconstruction per topic | ✅ |
| M04 | `zaman-cikarim` — temporal ordering inference between records | ✅ |
| M06 | Record lifecycle: `active / historical / deleted / contradicted` | ✅ |
| M07 | Append-only ledger — nothing is destroyed; `supersedes / contradicts / corrects / derived_from` edges carry the history | ✅ |
| M09 | Epistemic confidence column (`guven`) used as a score multiplier | ✅ |
| M10 | Multi-dimensional memory value (access counters, importance) | 🔜 |
| M12 | Content hash + change detection (`sha256`, backfilled) | ✅ |
| M65 | Decay (half-life based recency weighting) | ✅ |
| M66 | Event hyper-edges (work sessions as first-class timeline objects) | ✅ |

## Retrieval (ETS)

| ID | Feature | Status |
|---|---|---|
| M46 | Hybrid channel set: BM25 + vector + graph + temporal + tree + tag + event | ✅ |
| M47 | Set selection with τ threshold gating and channel fusion | ✅ |
| M48 | In-set contradiction check (conflicting records flagged, not hidden) | ✅ |
| M51 | Turkish-aware full-text search (stemming: "kayitlar" ≡ "kayit") | ✅ |
| M52 | HNSW vector index (pgvector, cosine) | ✅ |
| M49 | R6 LLM router fallback (optional; deterministic rules first) | 🟡 |
| M106 | `reasoning` add-on (LLM chain-of-thought verification; optional) | 🟡 |
| M133 | Standard benchmark adaptation (LongMemEval) | 🔜 |
| M137 | Graph hub threshold — measured P90 entity degree (61); absolute thresholds age with DB growth → percentile-relative planned | ✅ / 🔜 |

## Write path

| ID | Feature | Status |
|---|---|---|
| M29 | Self-contained `ekle`: record + tree link + entity edges + vector in one call (each step fail-safe) | ✅ |
| M30 | Duplicate gate — exact duplicates rejected at insert | ✅ |
| M31 | Separate transactions per step (a vector failure never loses a record) | ✅ |
| M35 | Incremental edge updates with dynamic linking | ✅ |
| M36 | Deterministic entity extraction + variant merging (case-insensitive canonical forms) | ✅ |
| M37 | Per-entity edge ceiling with hub warning (prevents edge explosions) | ✅ |
| M38 | `degistir` / `sil` cascade: soft delete default, hard delete with cascade, re-embed on edit | ✅ |
| M42 | Vector gap backfill (`fihrist-sync`; measured zero-gap) | ✅ |
| — | Entity-graph bootstrap/backfill for fresh corpora (today: demo seed step) | 🔜 (issue #1) |

## Knowledge graph & tree

| ID | Feature | Status |
|---|---|---|
| M23 | Hot-path indexes on graph tables (measured ~128× on a sample query) | ✅ |
| M24 | Fihrist indexes | ✅ |
| M25 | Canonical lower-cased entity matching via functional index | ✅ |
| M117 | Event schema + `olay-ac` / `olay-kapa` session lifecycle with auto-linking | ✅ |
| — | T-RAG topic tree: deterministic spine, `tree-build/status/search/show` | ✅ |

## Consolidation & control

| ID | Feature | Status |
|---|---|---|
| M105 | Consolidation: duplicate merging + episodic→semantic transformation (LLM optional) | ✅ |
| M107 | Memory controller: lifecycle sweep (expiry, historical demotion) + leak check | ✅ |
| M105b | Scheduled (sleep-batch) consolidation runs | 🔜 |

## Verification & cross-KB

| ID | Feature | Status |
|---|---|---|
| M108 | `dogrula` — answer-level verification against records | ✅ |
| M109 | `kb-route` — cross-knowledge-base routing probe | ✅ |
| — | `claim-evidence` edges + `contradicts` queries | ✅ |

## Agent surface

| ID | Feature | Status |
|---|---|---|
| M110 | Memory panel (bounded-token navigation: route, focus, recent events, decisions) | ✅ |
| M111 | Panel hard-guarantee hook (auto-injected after context compaction) | ✅ |
| M112 | MCP server (persistent worker; tools mirror the CLI 1:1) | ✅ |
| M39/M40 | Session import + ongoing capture plugin (agent dialogues into memory) | ✅ |
| M121 | Project & document inventory commands | ✅ |
| — | 43-command CLI (Turkish domain verbs as public API) | ✅ |

## Quality & operations

| ID | Feature | Status |
|---|---|---|
| M113 | Unit test layer incl. CLI smoke (57 assertions, green on fresh installs) | ✅ |
| M114 | Type-clean `src/` (mypy, pinned toolchain, CI-enforced) | ✅ |
| M116 | Lazy-import doctrine verified: core imports without torch/transformers/numpy | ✅ |
| M125 | Format-invariant regression tests (robust to content changes) | ✅ |
| M19 | Read-only guard on the legacy SQLite archive path | ✅ |
| M20 | Single shared PostgreSQL access layer (13 modules) | ✅ |
| M24 | Config single-source doctrine (paths/ports/thresholds in `config.toml`) | ✅ |
| — | Docker compose + CI (pgvector service, lint chain, seeded tests) | ✅ |

## Explicitly not in this repository

- `tools/` agent tooling (sonar, pyprobe, loomscan, tree-sitter) — owner's separate tools
- kv-cache / PagedKV injection add-on (`krag_inject`) — dormant, separate publication candidate
- Legal-QA pipeline (`krag_hukuk`) — separate project
- Embedding model training recipe — results published, recipe private
