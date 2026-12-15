# Contributing

Thanks for helping. Small, focused PRs with tests are preferred.

## Dev environment

```bash
git clone <your-fork> && cd k-rag
docker compose up -d
python -m venv .venv && source .venv/bin/activate
pip install -e ".[mcp,dev]"
cp config.example.toml config.toml
python demo/seed.py --reset
```

## Before opening a PR

```bash
isort src tests
ruff check --fix src tests
black src tests
mypy src                       # tests/ are scripts; src/ must stay clean
python tests/birim_test.py     # must stay 0 FAIL
python tests/lazy_import_test.py
```

All four lint steps and both test scripts must pass — CI runs the same chain.

## Conventions

- **Turkish is the domain language.** Public identifiers (`baslik`, `konu`,
  `ekle`, `ara`, …), CLI verbs and user-facing log lines are Turkish and are
  part of the public API; docs and code comments for *new* code may be English
  or Turkish. Don't rename existing identifiers for style reasons.
- **Fail-safe doctrine:** an optional subsystem (daemon, LLM, reranker) must
  never break a core write/read path — degrade, warn, continue.
- **No hidden magic:** thresholds and calibration values come from
  `config.py`/`config.toml`, never from a new hardcode.
- **Evidence over claims:** behavior changes need a test in `birim_test.py`
  (or a measured artifact) — the project's audit culture.
- Keep personal/owner data out of the repo; demo data lives in `demo/seed.py`.

## What needs help (good first issues)

See [ROADMAP.md](ROADMAP.md) — items marked `good-first-issue` are small,
self-contained, and have acceptance criteria written down.

## Reporting issues

Include: OS, Python version, `krag istatistik` output, and the exact command
that failed. For retrieval issues, add `krag krag "<query>"` output.
