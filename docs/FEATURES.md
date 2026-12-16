# k-rag — feature specification & audit status

This is the public view of the project's internal audit: a 155-item canonical
inventory built by scanning 20+ planning documents and mapping every item to
code and to a run with output. Since the 2026-12-16 external review, each
implemented item also carries an **evidence level** — because "it ran" is not
the same claim as "it was verified". Audit IDs (`M…`) are kept for
traceability with [ROADMAP.md](../ROADMAP.md). 17 items outside the K-RAG
engine (the separate legal-QA pipeline, the owner's agent tooling, docs
hygiene, legacy environment) are tracked in the audit but excluded from the
counts below.

**Distribution (2026-12-16, K-RAG engine scope, 139 items):** 79 implemented ·
12 decisions · 6 awaiting parallel work · 23 open · 22 not implemented.

**Evidence levels of the 79 implemented items:**

| Level | Meaning | Count |
|---|---|---|
| ★★ KABUL | passed a measured quality/performance criterion | 10 |
| ★ FONK | output compared against known expected data | 24 |
| ✅ KOS | ran in a real environment, produced output | 40 |
| 🟡 ENT | integrated in the main flow, run verification pending | 5 |

Honest reading: only 10 of the 79 implemented features have passed a measured
acceptance criterion; 40 are "ran with observed output" without comparison
against expected values. Closing that verification gap is the top roadmap
priority. Source-only items (present in code, never run — level `KOD`) are
tracked in the audit but are **not counted as implemented**; the 75-item
implemented set contains none.

Status legend: ✅ = implemented, run-verified · ★ / ★★ = additionally
functionally verified / acceptance-tested · 🟡 = integrated in the main flow
(level `ENT`), run verification pending · 🔜 = planned (see ROADMAP).
Each item is classified at the **highest level it can prove only**
(`KOD < ENT < KOS < FONK < KABUL`); the categories are mutually exclusive.

## Bitemporal core

| ID | Feature | Status |
|---|---|---|
| M01 | Bitemporal record model (`recorded_at` + `valid_from`/`valid_to`) | ✅ |
| M02 | Record-level point-in-time queries (`--as-of`) | ✅ |
| M03 | `zaman-durum` — point-in-time state reconstruction per topic | ✅ |
| M04 | `zaman-cikarim` — temporal ordering inference between records | ✅ |
| M06 | Record lifecycle: `active / historical / deleted / contradicted` | ✅ ★ |
| M07 | Append-only ledger — nothing is destroyed; `supersedes / contradicts / corrects / derived_from` edges carry the history | ✅ |
| M09 | Epistemic confidence column (`guven`) used as a score multiplier | 🟡 |
| M10 | Multi-dimensional memory value (access counters, importance) | ✅ |
| M12 | Content hash + change detection (`sha256`, backfilled) | ✅ ★ |
| M65 | Decay (half-life based recency weighting) | ✅ |
| M66 | Event hyper-edges (work sessions as first-class timeline objects) | ✅ |

## Retrieval (ETS)

| ID | Feature | Status |
|---|---|---|
| M46 | Hybrid channel set: BM25 + vector + graph + temporal + tree + tag + event | ✅ |
| M47 | Set selection with τ threshold gating and channel fusion | ✅ |
| M48 | In-set contradiction check (conflicting records flagged, not hidden) | ✅ |
| M51 | Turkish-aware full-text search (stemming: "kayitlar" ≡ "kayit") | ✅ ★ |
| M52 | HNSW vector index (pgvector, cosine) | ✅ |
| M49 | R6 LLM router fallback (optional; deterministic rules first) | 🟡 |
| M106 | `reasoning` add-on (LLM chain-of-thought verification; optional) | 🟡 |
| M133 | Standard benchmark adaptation (LongMemEval) | 🔜 |
| M137 | Graph hub threshold — measured P90 entity degree (61); absolute thresholds age with DB growth → percentile-relative planned | ✅ ★★ / 🔜 |
| M142 | Confidence-gated set admission — explicit abstention with reason codes, bootstrap-calibrated threshold | ✅ ★★ |

## Write path

| ID | Feature | Status |
|---|---|---|
| M29 | Self-contained `ekle`: record + tree link + entity edges + vector in one call (each step fail-safe) | ✅ ★ |
| M30 | Duplicate gate — exact duplicates rejected at insert | ✅ ★ |
| M31 | Separate transactions per step (a vector failure never loses a record) | 🟡 |
| M35 | Incremental edge updates with dynamic linking | ✅ |
| M36 | Deterministic entity extraction + variant merging (case-insensitive canonical forms) | ✅ |
| M37 | Per-entity edge ceiling with hub warning (prevents edge explosions) | ✅ ★ |
| M38 | `degistir` / `sil` cascade: soft delete default, hard delete with cascade, re-embed on edit | ✅ |
| M42 | Vector gap backfill (`fihrist-sync`; measured zero-gap) | ✅ ★ |
| — | Entity-graph bootstrap/backfill for fresh corpora (today: demo seed step) | 🔜 (issue #1) |

## Knowledge graph & tree

| ID | Feature | Status |
|---|---|---|
| M23 | Hot-path indexes on graph tables (measured ~128× on a sample query) | ✅ ★★ |
| M24 | Fihrist indexes | ✅ |
| M25 | Canonical lower-cased entity matching via functional index | ✅ ★ |
| M117 | Event schema + `olay-ac` / `olay-kapa` session lifecycle with auto-linking | ✅ |
| — | T-RAG topic tree: deterministic spine, `tree-build/status/search/show` | ✅ |

## Consolidation & control

| ID | Feature | Status |
|---|---|---|
| M105 | Consolidation: duplicate merging + episodic→semantic transformation (LLM optional) | ✅ ★ |
| M107 | Memory controller: lifecycle sweep (expiry, historical demotion) + leak check | ✅ ★ |
| — | Scheduled (sleep-batch) consolidation runs (follow-up to M105) | 🔜 |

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
| M111 | Panel hard-guarantee hook (auto-injected after context compaction) | ✅ ★ |
| M112 | MCP server (persistent worker; tools mirror the CLI 1:1) | ✅ |
| M39/M40 | Session import + ongoing capture plugin (agent dialogues into memory) | ✅ |
| M121 | Project & document inventory commands | ✅ ★ |
| — | 43-command CLI (Turkish domain verbs as public API) | ✅ |

## Quality & operations

| ID | Feature | Status |
|---|---|---|
| M113 | Unit test layer incl. CLI smoke (57 assertions, green on fresh installs) | ✅ ★★ |
| M114 | Type-clean `src/` (mypy, pinned toolchain, CI-enforced) | ✅ ★★ |
| M116 | Lazy-import doctrine verified: core imports without torch/transformers/numpy | ✅ ★★ |
| M125 | Format-invariant regression tests (robust to content changes) | ✅ ★ |
| M19 | Read-only guard on the legacy SQLite archive path | 🟡 |
| M20 | Single shared PostgreSQL access layer (13 modules) | ✅ |
| — | Config single-source doctrine (paths/ports/thresholds in `config.toml`) | ✅ |
| — | Docker compose + CI (pgvector service, lint chain, seeded tests) | ✅ |

## Open verification & integrity items (2026-12-16 audit)

| ID | Item | Why it matters |
|---|---|---|
| M138 | Write-path reconciliation (outbox / pending-job + periodic check) | Separate transactions allow partial success (record written, vector failed); `fihrist-sync` is a manual safety net, not an automatic retry |
| M139 | Immutable audit ledger vs. working projection | Hard delete (cascade) weakens the strict append-only guarantee; deletion needs an explicit exception policy |
| M140 | Behavior-level test layer | Format invariants (M125) protect the output contract but do not catch behavioral regressions; both layers are needed |
| M141 | Measurement provenance | Every published number should carry commit SHA, DB snapshot, dataset version, embedder identity and command — so audits are reproducible |

Retrieval acceptance is reported as **two independent gates**:

- **Gate A — positive retrieval** (does it find information that exists):
  Hit@K, Recall@K, MRR, nDCG. Status: acceptance contract **v1.0 frozen**
  (coverage ≥ 40%, end-to-end Hit@3 ≥ 35%, conditional Hit@1 ≥ 80%,
  end-to-end MRR ≥ 0.35). The current 19-query holdout has been used for
  error analysis and is treated as **diagnostic**; the final GO decision
  belongs to the new M134 holdout.
- **Gate B — negative retrieval / abstention** (does it refrain when nothing
  supports an answer): false-acceptance rate, coverage-risk curve (what
  fraction of queries are answered at each confidence level, and the error
  rate among answered). Status: `GEÇTİ_GÖZLENEN` — observed false-acceptance
  2.5% (1/40 holdout) meets the predefined 5% point-estimate ceiling;
  `CI_UPPER_BOUND_PASS` is pending (Wilson 95% upper bound 12.9% > 5% at
  current sample size).

Threshold calibration and the final acceptance test must not reuse the same
queries — a separate holdout set is kept. The gold-set expansion (M134:
~500 family-grouped queries; holdout ≥50 positive, ≥150 negative including
≥60 hard negatives) explicitly tags three NO_MATCH subtypes: out-of-corpus,
semantically close but unsupported (**hard negatives** — the main source of
real false matches), and temporally unsupported.

Two reporting rules follow from this design: false-acceptance rate is
reported **per NO_MATCH subtype**, not only in aggregate — easy negatives
must not mask hard negatives in an average; and sample adequacy is judged by
the confidence intervals of the reported metrics, not by a fixed query count.
Independent reproducibility is defined by **pre-declared metric tolerances
and preservation of expected sources**, not exact equality of raw rankings
(GPU/ANN ordering is not deterministic).

### Confidence-gated retrieval and explicit abstention

KRAG V3 now includes a final cluster-score admission gate that enables
**explicit abstention** when the retrieved result set does not meet the
configured confidence threshold.

The mechanism allows the system to abstain instead of presenting an
insufficiently supported result. Intentional abstention, an empty retrieval
pool, and technical exceptions are recorded as distinct outcomes.

In the initial evaluation, one false acceptance was observed among 40
negative holdout queries, corresponding to a 2.5% observed false-acceptance
rate. This meets the predefined 5% point-estimate threshold. However, the
current sample does not establish with 95% confidence that the true
false-acceptance rate is below 5%.

On the positive holdout set, coverage was 42.1%, end-to-end Hit@3 was 36.8%,
conditional Hit@1 was 87.5%, and end-to-end MRR was 0.368.

Error analysis showed that, among 11 abstentions in the positive holdout
set, six had relevant records retrieved but were rejected by the final
cluster-score threshold, while five relevant records were not retrieved. One
additional query received an incorrect answer.

These results demonstrate why retrieval quality and abstention behavior must
be evaluated separately. Positive retrieval acceptance and statistical
confidence validation remain ongoing.


## Explicitly not in this repository

- `tools/` agent tooling (sonar, pyprobe, loomscan, tree-sitter) — owner's separate tools
- kv-cache / PagedKV injection add-on (`krag_inject`) — dormant, separate publication candidate
- Legal-QA pipeline (`krag_hukuk`) — separate project
- Embedding model training recipe — results published, recipe private
