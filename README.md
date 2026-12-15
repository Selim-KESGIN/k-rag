# k-rag

[![CI](https://github.com/Selim-KESGIN/k-rag/actions/workflows/ci.yml/badge.svg)](https://github.com/Selim-KESGIN/k-rag/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/krag-memory)](https://pypi.org/project/krag-memory/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://pypi.org/project/krag-memory/)

**k-rag gives AI a sense of time — memory that knows what was true when, how beliefs changed, and what the present grew from.**

Bitemporal agent memory on a single PostgreSQL: hybrid retrieval (BM25 + vector +
graph + temporal) with an MCP server. Every record is valid-time and
transaction-time aware (`--as-of` queries), linked into an entity graph, and
reachable through six retrieval channels fused into one answer set. Everything
lives in one PostgreSQL database — no external vector DB, no graph engine, no
Redis.

Memory tools store facts. An agent that works for months *accumulates a past* —
decisions get superseded, thresholds get recalibrated, contradictions appear.
k-rag treats that past as first-class: queryable, auditable, and time-aware.

```
 ┌─────────────────────────────── k-rag ────────────────────────────────┐
 │  CLI / MCP server                                                    │
 │      │                                                               │
 │      ▼                                                               │
 │  Router (deterministic rules; optional LLM fallback)                 │
 │      │                                                               │
 │      ▼                                                               │
 │  ETS retrieval: BM25 ─ vector ─ graph ─ temporal ─ tree ─ fihrist    │
 │      │                        (fused into one set)                   │
 │      ▼                                                               │
 │  PostgreSQL + pgvector  (bitemporal records, entity graph,        │
 │                             vectors, full-text, audit trail)         │
 └──────────────────────────────────────────────────────────────────────┘
```

## Why this exists

Agent memory tools usually pick one lane: embeddings-only recall (loses time
semantics), or a knowledge graph (loses lexical precision), or "append to a file"
(loses everything at scale). k-rag's position — **temporal awareness is the
feature; storage is the substrate**:

- **Bitemporal by default** — "what did we believe on 2026-09-17?" is a first-class
  query (`zaman-durum`, `--as-of`), not a post-hoc filter. Superseded decisions stay
  auditable; contradictions are detected, not silently overwritten.
- **Hybrid multi-channel retrieval** — lexical (Turkish-aware FTS/BM25), vector
  (HNSW via pgvector), entity graph (1-hop + chain expansion), temporal slices, and
  a topic tree, fused per query type by a deterministic router.
- **Single PostgreSQL** — one `docker compose up` gives you the whole stack; HNSW,
  full-text, and graph edges are all just tables.
- **Deterministic core** — add/query/consolidate paths need **no LLM and no GPU**.
  An OpenAI-compatible server is an *optional* add-on (R6 routing fallback,
  consolidation summaries, reasoning).
- **MCP server included** — drop-in memory for Claude Desktop, Cursor, or any MCP
  client; the tool surface mirrors the CLI 1:1.

## What k-rag is *not*

- Not a chat application or an LLM host — it is the memory layer *under* an agent.
- Not embeddings-only RAG — vector search is one of six channels.
- Not a legal-QA system (the separate `krag_hukuk` pipeline is not part of this repo).
- The optional LLM add-ons (reasoning, R6, consolidation summaries) are **not**
  required for core memory operations.

## Quickstart (5 minutes)

```bash
git clone https://github.com/Selim-KESGIN/k-rag && cd k-rag
docker compose up -d                     # PostgreSQL 17 + pgvector on :5437
python -m venv .venv && source .venv/bin/activate
pip install -e ".[mcp]"                  # package + MCP extras
# (PyPI'dan kurulum: pip install krag-memory[mcp] — paket adı krag-memory, proje adı k-rag)
cp config.example.toml config.toml       # defaults match docker-compose
python demo/seed.py --reset              # 24 synthetic demo records
krag ara "Atlas motoru kararı"           # deterministic BM25 search
krag krag "Atlas motoru ile bağlantılı diğer kayıtlar neler?"   # full ETS pipeline
```

Vector mode (optional): start the embedding daemon and the vectors fill on write:

```bash
python -m krag.krag_embed_daemon         # downloads model from HF on first run
krag fihrist-sync                        # backfill missing vectors
```

## Evidence & measurements (honesty section)

| Claim | Evidence |
|---|---|
| Unit tests | `tests/birim_test.py` — 57 assertions incl. CLI smoke, green on a fresh docker DB with the synthetic demo seed; `tests/lazy_import_test.py` — 2/2 (core imports without torch/transformers) |
| Internal gold set | Owner's 60-query matrix: vector-channel recall 5/10 after the 2026-12-15 re-curation (was 3/10 with stale labels). Remaining misses are retrieval-side (recent-dialogue saturation), documented in `docs/` |
| τ threshold | 0.6546, re-calibrated 2026-12-15: measured 0.6590, drift +0.0044 (stable) |
| Hub threshold | 61 = measured P90 entity degree (A/B on 1637 entities) |
| Benchmark | **LongMemEval not yet run** — see `ROADMAP.md`. The system is tuned for Turkish (FTS stemmer + Turkish-legal embedder); an English benchmark requires swapping the embedder first |

## Model

Default embedder: `bge-m3-turkish-legal` (1024-dim, Hugging Face,
public). Any SentenceTransformer-compatible model can be configured
(`config.toml [embed]`); dimension must match `EXPECTED_DIM` (1024) until
pluggable-dimension support lands (see ROADMAP).

## Documentation

- [INSTALL.md](INSTALL.md) — full setup (docker, pip, model, MCP)
- [docs/FEATURES.md](docs/FEATURES.md) — full feature spec with audit status
- [AUTHORS_NOTE.md](AUTHORS_NOTE.md) — why k-rag exists (the road from PagedKV to temporal memory)
- [USAGE.md](USAGE.md) — every CLI command + MCP configuration
- [CONTRIBUTING.md](CONTRIBUTING.md) — dev environment, lint chain, PR flow
- [ROADMAP.md](ROADMAP.md) — open work, good-first-issues
- [LICENSE](LICENSE) — Apache-2.0 (code); model card carries its own terms

## License

Code: Apache-2.0. The embedding model is distributed under CC BY-NC 4.0 with a
separate commercial-use contact — see the [model card](https://huggingface.co/SelimKeskin/bge-m3-turkish-legal).
