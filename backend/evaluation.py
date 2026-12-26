"""Evaluate hybrid search against file-level relevance judgments."""

import argparse
import json
from contextlib import nullcontext
from math import ceil
from pathlib import Path
from statistics import mean
from time import perf_counter
from uuid import uuid4

from sqlalchemy.orm import sessionmaker

from backend.core.observability import flush_langfuse, score_trace, trace_span
from backend.ingestion.embedder import CodeEmbedder
from backend.ingestion.github_loader import normalize_repository_url
from backend.search import search_repository
from backend.storage.database import create_database_engine, create_session_factory


def validate_cases(cases: object) -> None:
    if not isinstance(cases, list) or not cases:
        raise ValueError("Expected a nonempty JSON array of search cases.")
    for index, case in enumerate(cases, 1):
        if not isinstance(case, dict) or set(case) - {"expected_section"} != {
            "query",
            "expected_files",
        }:
            raise ValueError(f"Case {index} requires query and expected_files.")
        if "expected_section" in case and (
            not isinstance(case["expected_section"], str)
            or not case["expected_section"].strip()
        ):
            raise ValueError(f"Case {index} requires a nonempty section.")
        query, files = case["query"], case["expected_files"]
        if not isinstance(query, str) or not query.strip():
            raise ValueError(f"Case {index} requires a nonempty query.")
        if (
            not isinstance(files, list)
            or not files
            or not all(isinstance(path, str) and path.strip() for path in files)
        ):
            raise ValueError(f"Case {index} requires a list of nonempty file paths.")


def evaluate_repository(
    repository_url: str,
    cases: list[dict],
    session_factory: sessionmaker,
    *,
    embedder: CodeEmbedder,
    top_k: int = 5,
    langfuse_scores: bool = False,
) -> dict:
    """Measure file coverage while preserving the original chunk ranks."""
    validate_cases(cases)
    session_id = uuid4()
    results = []
    for case_id, case in enumerate(cases, 1):
        context = (
            trace_span(
                "retrieval-evaluation-case",
                session_id=session_id,
                metadata={"case_id": case_id, "top_k": top_k},
                as_type="span",
            )
            if langfuse_scores
            else nullcontext()
        )
        with context as observation:
            started = perf_counter()
            hits = search_repository(
                repository_url,
                case["query"],
                session_factory,
                embedder=embedder,
                top_k=top_k,
            )
            elapsed_ms = (perf_counter() - started) * 1000
            paths = [hit.file_path for hit in hits]
            expected = set(case["expected_files"])
            section = case.get("expected_section")
            relevant = {
                i: hit.file_path
                for i, hit in enumerate(hits, 1)
                if hit.file_path in expected
                and (
                    not section
                    or (hit.chunk_type == "documentation" and hit.name == section)
                )
            }
            missing = expected.difference(relevant.values())
            rank = next(iter(relevant), None)
            recall = (len(expected) - len(missing)) / len(expected)
            results.append(
                {
                    "query": case["query"],
                    "retrieval_ms": elapsed_ms,
                    "retrieved_files": paths,
                    "missing_files": sorted(missing),
                    "first_relevant_rank": rank,
                    "recall": recall,
                }
            )
            if langfuse_scores:
                score_trace(observation, "retrieval-recall", recall)
                score_trace(observation, "retrieval-hit", float(rank is not None))
                score_trace(
                    observation, "retrieval-reciprocal-rank", 1 / rank if rank else 0.0
                )

    ranks = [row["first_relevant_rank"] for row in results]
    latencies = sorted(row["retrieval_ms"] for row in results)
    return {
        "repository_url": repository_url,
        "top_k": top_k,
        "mean_retrieval_ms": mean(latencies),
        "p95_retrieval_ms": latencies[ceil(0.95 * len(latencies)) - 1],
        "hit_rate": mean(rank is not None for rank in ranks),
        "mean_reciprocal_rank": mean(1 / rank if rank else 0 for rank in ranks),
        "mean_recall": mean(row["recall"] for row in results),
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository_url")
    parser.add_argument("cases", type=Path)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument(
        "--langfuse-scores",
        action="store_true",
        help="Attach deterministic scores to configured Langfuse traces.",
    )
    parser.add_argument("--min-recall", type=float)
    parser.add_argument("--min-mrr", type=float)
    parser.add_argument("--min-hit-rate", type=float)
    args = parser.parse_args()
    thresholds = {
        "mean_recall": args.min_recall,
        "mean_reciprocal_rank": args.min_mrr,
        "hit_rate": args.min_hit_rate,
    }
    if any(value is not None and not 0 <= value <= 1 for value in thresholds.values()):
        parser.error("Metric thresholds must be between 0 and 1.")
    if args.top_k < 1:
        parser.error("--top-k must be positive")
    try:
        normalize_repository_url(args.repository_url)
        cases = json.loads(args.cases.read_text(encoding="utf-8-sig"))
        validate_cases(cases)
    except (OSError, ValueError) as error:
        parser.error(str(error))

    engine = create_database_engine()
    try:
        report = evaluate_repository(
            args.repository_url,
            cases,
            create_session_factory(engine),
            embedder=CodeEmbedder(),
            top_k=args.top_k,
            langfuse_scores=args.langfuse_scores,
        )
        print(json.dumps(report, indent=2))
        failed = [
            metric
            for metric, threshold in thresholds.items()
            if threshold is not None and report[metric] < threshold
        ]
        if failed:
            raise SystemExit("Retrieval regression: " + ", ".join(failed))
    finally:
        try:
            flush_langfuse()
        finally:
            engine.dispose()


if __name__ == "__main__":
    main()
