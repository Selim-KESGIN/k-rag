# Install

## Requirements

| Component | Version | Needed for |
|---|---|---|
| Python | ≥ 3.11 (`tomllib`) | everything |
| Docker + Compose | any recent | PostgreSQL + pgvector (recommended) |
| PostgreSQL | 17+ with `pgvector` | alternative to Docker (your own install) |
| GPU (optional) | CUDA | faster embedding daemon (CPU works too) |

## Dependencies (full list)

Everything below is installed automatically by `pip install -e ".[mcp]"` —
listed here so nothing is a surprise:

| Layer | Component | Version | Notes |
|---|---|---|---|
| Python | `psycopg2-binary` | ≥ 2.9.9 | PostgreSQL driver |
| Python | `numpy` | ≥ 1.26 | vector math |
| Python | `networkx` | ≥ 3.0 | graph channel |
| Python | `sentence-transformers` | ≥ 6.1, < 7 | embedder runtime (model artifact was created with 6.1.0); pulls `torch` + `transformers` |
| Python (extra `mcp`) | `mcp` | ≥ 1.0 | MCP server |
| Python (extra `dev`) | `ruff`, `black`, `isort`, `mypy` | latest | lint/type chain for contributors |
| Container | `pgvector/pgvector:pg17` | pg17 | PostgreSQL 17 + pgvector (HNSW) |
| Model | `SelimKeskin/bge-m3-turkish-legal` | 1024-dim | downloaded from Hugging Face on first daemon start (~2.2 GB, measured); public, no login required |

Optional services (auto-skipped when absent — fail-safe): embedding daemon
(:8091), reranker (:8090), OpenAI-compatible LLM server (`[llm] base_url`).
The core memory path needs none of them.

## 1. Database

```bash
docker compose up -d          # pgvector/pgvector:pg17, host port 5437
docker compose ps             # STATUS should become "healthy"
```

Port 5437 busy? `KRAG_PG_HOST_PORT=15437 docker compose up -d` and set
`KRAG_PG_PORT=15437` (or `[pg] port` in `config.toml`).

Using your own PostgreSQL instead: create a database and role, then load the schema:

```bash
createdb krag_v3
psql -d krag_v3 -f schema.sql     # creates pgvector extension, tables, triggers
```

## 2. Package

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[mcp]"           # add ".[dev]" for lint/type tools
# From PyPI instead of a clone: pip install krag-memory[mcp]
# (PyPI package name is krag-memory; the project is k-rag)
```

## 3. Configuration

```bash
cp config.example.toml config.toml
```

Search order: `$KRAG_CONFIG` → `./config.toml` → `~/.config/k-rag/config.toml`.
Every key can also be set via environment variables (`KRAG_PG_HOST`,
`KRAG_PG_PORT`, `KRAG_PG_DB`, `KRAG_PG_USER`, `KRAG_PG_PASSWORD`,
`KRAG_MODEL_PATH`, `KRAG_DAEMON_URL`, `KRAG_LLM_URL`, `KRAG_TAU`,
`KRAG_HUB_THRESHOLD`, `KRAG_DATA_DIR`, …) — see `src/krag/config.py`.

The Docker defaults (`krag`/`krag` on `localhost:5437`) already match
`config.example.toml`.

## 4. Demo data (optional but recommended)

```bash
python demo/seed.py --reset     # 24 synthetic records + entity graph + chains
```

## 5. Embedding daemon (optional — vector mode)

```bash
python -m krag.krag_embed_daemon        # port 8091; device auto/cuda/cpu
```

First start downloads `SelimKeskin/bge-m3-turkish-legal` from
Hugging Face (public, no login required). CPU-only machines work
(`KRAG_EMBED_DEVICE=cpu`, ~2 GB RAM, ~0.3 s/record). Without the daemon every
lexical channel still works; vector mode and `fihrist` are skipped.

Backfill vectors of existing records: `krag fihrist-sync`.

## 6. Verify

```bash
krag istatistik                       # DB reachable?
krag ara "Atlas motoru kararı"        # BM25 path
krag krag "Atlas motoru ile bağlantılı diğer kayıtlar neler?"   # ETS pipeline
python tests/birim_test.py            # 57 PASS, 0 FAIL (needs seeded DB)
python tests/lazy_import_test.py      # 2 PASS, 0 FAIL
```

## MCP server

Add to your MCP client config (Claude Desktop / Cursor / OpenCode):

```json
{
  "mcpServers": {
    "krag": {
      "command": "/path/to/k-rag/.venv/bin/python",
      "args": ["-m", "krag.mcp_server"],
      "cwd": "/path/to/k-rag"
    }
  }
}
```

The server spawns a persistent `krag.cli worker` process; tools map 1:1 to CLI
commands (`krag_sorgu`, `krag_atomic`, `bellek_ekle`, `bellek_panel`, …).
