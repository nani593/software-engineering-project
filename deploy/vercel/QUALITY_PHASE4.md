# Phase 4 proposal: measured RAG quality and FDE demonstration

This is the next planned workstream, not a measured result. Follow Phase 3
authentication and production-readiness gates before opening access.

## Question set

- Keep 30 existing exact-evidence regressions from
  `configs/retrieval_regressions.json` on pinned dotenv, schedule, and slugify.
- Add 16 held-out supported questions across those pinned repositories and
  the currently deployed sampleproject snapshot
  `621e4974ca25ce531773def586ba3ed8e736b3fc`.
- Add 10 reviewed unsupported/ambiguous questions. Distinguish a genuinely
  absent answer from a false claim refutable by evidence. A nearest vector hit
  does not establish support.
- A versioned manifest records query ID, repo URL/SHA, support class,
  required evidence groups with file paths and exact ranges, and factual
  expectations. Validate every range with the pinned checkout; keep README
  questions in a separate corpus/profile because hosted README is disabled.

Existing historical baseline from the stored 30 ranks (not measured on the
new hosted runtime): Hit@1 19/30 (63.3%), Hit@5 27/30 (90%), MRR@5 0.7328.
Three misses are known; retain them as diagnostic cases.

## Reproducible benchmark

1. Add `configs/rag_quality_v1.json` and a local benchmark module reusing the
   existing retrieval paths. Pin corpus SHAs and BGE ONNX model/tokenizer hashes,
   deterministic chunking, and identical candidate limits.
2. Compare PostgreSQL full-text ranking (not BM25), cosine vector retrieval,
   raw reciprocal-rank fusion, and actual production ranking at K=1 and K=5.
   Index each corpus once against a disposable local pgvector database. Record
   which repositories fit hosted limits; never loosen those limits for a test.
   Persist the actual Git SHA to verify source URLs; a pinned checkout alone
   does not imply stored citations are pinned.
3. Report Hit@1/5, MRR@5, required evidence group coverage, citation path/line/SHA
   integrity, warm p50/p95 and cold model initialization separately. Keyword
   latency excludes embedding; vector/hybrid include it.
4. Add deterministic unit tests for the metric calculations, invalid citation
   indices, irrelevant but syntactically valid citations, instruction-like
   comments inside source, unsupported questions, and no-hit no-generator
   behavior. Keep the existing no-regression test gate.
5. Run optional real ONNX/pgvector benchmark on workflow dispatch or locally,
   without production database or API keys, and publish JSON and Markdown as
   artifacts. Include dependency versions, runtime, source commit, model hash,
   corpus profile, failures, and paired comparisons.
6. Do not claim language-model groundedness from mocked output. If the owner
   wants live quality validation later, use a small controlled, human-scored
   generation evaluation within free provider quotas; record actual token use
   and failure modes independently. Routine PR CI uses no generation calls.

Initial goals: preserve existing successful regressions, target at least 90%
supported Hit@5 with every displayed citation resolving to the intended pinned
source range, publish warm and cold latency, and explain every failed case.
Adjust targets against measured hosted results rather than claim target
attainment in advance. Optional local metadata-only Langfuse traces can attach
ranks, latency and human-reviewed scores.

## FDE portfolio case study

Customer problem: a developer onboarding to an unfamiliar Python repository
needs an answer they can verify in source, quickly and inexpensively.

Demonstrate exact identifier retrieval, a semantic question, a citation to
the actual indexed commit, unsupported-question abstention, a permission
denial, a bounded refresh with consistent previous snapshot, and one isolated
failure/recovery rehearsal. Show measured before/after benchmark numbers,
a budget, a trace, trade-offs and limitations. Avoid architecture complexity
unless an actual measured bottleneck justifies it.

Separately prioritize recent-job history, durable stale reconciliation,
idempotent recovery, redacted operational events and a backup/restore
rehearsal before describing the app as a production service.
