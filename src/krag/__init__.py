"""k-rag — bitemporal agent memory on a single PostgreSQL.

Package modules (Turkish domain names are part of the public API):
  cli            the `krag` command-line interface (former bellek.py)
  config         single source of paths/ports/thresholds (config.toml + env)
  krag_pg        PostgreSQL access layer (sqlite3-compatible facade)
  krag_ets       retrieval engine (BM25 + vector + graph + temporal channels)
  krag_router    query routing (deterministic rules + optional LLM R6)
  krag_embed_daemon  embedding daemon (:8091)
  mcp_server     MCP (Model Context Protocol) stdio server
"""

__version__ = "0.1.0"
