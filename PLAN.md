# k-rag — Community Release Plan

Approved 2026-12-15 by the project owner. This file tracks the preparation of
the community-ready repository. Publication happens only after every phase
passes its acceptance gate.

## Fixed decisions (owner)

| Item | Decision |
|---|---|
| Code license | Apache-2.0 |
| PyPI name | `k-rag` (checked: `krag` was taken by an unrelated Korean evaluation package) |
| GitHub repo | `Selim-KESGIN/k-rag` (doğrulandı: boş) |
| Embedding model | HF `gated` will be **opened** at publication so anyone can download it anonymously |
| Model license | CC BY-NC 4.0 + commercial contact (model card; separate from code) |
| Training recipe | not published (results only) |
| Out of scope | `tools/` (owner's agent tools), `krag_inject.py` (kv/RAFTA add-on), personal memory data |

## Repository layout

```
LICENSE  NOTICE  README.md  INSTALL.md  USAGE.md  CONTRIBUTING.md  CODE_OF_CONDUCT.md  ROADMAP.md
pyproject.toml            # deps + pins (sentence-transformers 6.1.0, psycopg2, networkx, ...)
docker-compose.yml        # PostgreSQL 18 + pgvector
schema.sql                # extracted from live DB (tables, fts trigger, fihrist, pgvector)
config.example.toml       # ALL machine-specific values live here
src/krag/                 # package (modules renamed: ets.py, pg.py, router.py, ...)
  config.py               # NEW: single source of paths/ports/tau/hub threshold (toml + env)
  cli.py                  # former bellek.py
  mcp_server.py           # MCP stdio server
tests/                    # unit tests against seeded demo DB
demo/                     # synthetic seed data + demo script (no personal records)
docs/                     # architecture, spec (EN)
scripts/                  # maintenance scripts (no personal paths)
.github/workflows/ci.yml  # fresh clone -> docker PG -> tests green
```

## Phases

- **P0 skeleton** — copy code, strip personal data/artifacts, LICENSE, git init. *(done)*
- **P1 config refactor** — `krag_config.py` → `config.py`; remove every hardcoded
  `/home/gm`, `/mnt/...`, port, socket path from `src/krag/`; module renames with
  package-relative imports. Gate: `ruff`/`black`/`mypy` clean, no absolute personal
  paths remain.
- **P2 isolated runtime** — `pyproject.toml`, `docker-compose.yml` (PG18+pgvector),
  `demo/` synthetic seed, unit tests green **inside docker only** (no host DB).
  Gate: `docker compose up && pip install -e . && pytest`-equivalent passes on a clean
  checkout.
- **P3 docs** — README (30-second value, positioning sentence, "what k-rag is not"),
  INSTALL (compose + pip + model download), USAGE (all CLI commands + MCP setup for
  Claude Desktop/Cursor), CONTRIBUTING, CODE_OF_CONDUCT, ROADMAP (from audit items
  M10/M120/M122/... as good-first-issues), benchmark status section (LongMemEval:
  documented limitation, English-embedder caveat).
- **P4 verification** — follow INSTALL.md verbatim on a throwaway clone; tests green;
  then the repo is "publication ready" and waits for the owner's publish command.

## Known limitations to document (not hide)

- LongMemEval score not measured yet; benchmark requires an English embedder
  (system is tuned for Turkish FTS + Turkish-legal embeddings).
- Gold-matrix evaluation set is owner-personal; community ships a synthetic demo set.
- Optional LLM add-ons (reasoning/R6/referent) need an OpenAI-compatible server;
  core memory operations are deterministic and work without any LLM.
