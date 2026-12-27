# Conversational RAG regression gates

This suite reproduces the reported informal overview question ("tellme about
this project") and separates the application contract from a semantic-quality
benchmark.

## Fast offline gate

`configs/conversational_rag_regressions.json` contains 12 synthetic cases and
a tiny synthetic repository corpus. Each case records the task input, expected
outcome/claims/source identities, and review metadata separately. Cases cover
README-enabled and Python-only project overview, implementation guidance,
same-repository follow-ups, explicit new topics, search vs. cited answer,
first-use citation remapping, malformed citations, and abstention.

Run:

```powershell
python -m pytest -q backend/test_conversational_rag_regressions.py
```

The suite exercises FastAPI request validation, the retrieval-to-answer boundary,
actual prompt packing/response validation, and source links with fake retrieval
results and a scripted model. No GitHub requests, database, embedding model,
Groq, or Langfuse credentials are needed. A passing suite **does not measure
live-model groundedness, retrieval recall, or natural-language answer quality**.
The mocked claims are reference examples for review, not evidence that the
provider generates the same claims. It also checks both default local and
hosted mentor HTTP execution contracts, and the unchanged direct legacy generator.

## Pinned corpus for optional measured evaluation

`configs/rag_quality_v1.json` preserves the earlier 56-case CPU-friendly,
Python-only corpus draft unchanged: 30 historical regressions, 16 held-out
supported cases, and 10 held-out unsupported cases across four pinned GitHub
commits. The offline tests validate its metadata and alignment with the historical
labels. SHA-256 of the preserved file:
`082a793aba021fec2356f13eb18446431afbc77fce6f491dd3d864e0aadeae37`.

The Phase 4 roadmap (`QUALITY_PHASE4.md`) specifies the optional benchmark:
verify the actual pinned source blobs and exact evidence ranges, index those
snapshots locally with the pinned model, compare retrieval modes with equal
candidate budgets, and report paired Hit@K, MRR, evidence-group coverage,
citation path/range/SHA integrity, and latency. Review expected factual claims
before using the held-out cases to decide a release; do not tune on holdout.
This file does not fetch those repos or run their retrieval benchmark.

Real generation evaluations are separately opt-in and require a small approved
budget; no routine CI should call Groq. Record observed factual correctness,
citation support, abstention, and actionability of mentor guidance separately
from provider errors or rate limits. Keep README-enabled tests separate from
the Python-only corpus. Do not upload this dataset to Langfuse or capture user
queries or source contents by default.

Dataset design follows the separation of input, expected output, and metadata
in the [Langfuse datasets guide](https://langfuse.com/academy/datasets).