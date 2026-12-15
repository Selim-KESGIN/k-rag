# Install

## Requirements

| Component | Version | Needed for |
|---|---|---|
| Python | ≥ 3.11 (`tomllib`) | everything |
| Docker + Compose | any recent | PostgreSQL + pgvector (recommended) |
| PostgreSQL | 17+ with `pgvector` | alternative to Docker (your own install) |
| GPU (optional) | CUDA | faster embedding daemon (CPU works too) |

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

First start downloads `SelimKeskin/bge-m3-turkish-legal-selimkeskin` from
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
