"""Evaluate hybrid search against file-level relevance judgments."""

import argparse
import json
from pathlib import Path
from statistics import mean
from time import perf_counter

from sqlalchemy.orm import sessionmaker

from backend.ingestion.embedder import CodeEmbedder
from backend.ingestion.github_loader import normalize_repository_url
from backend.search import search_repository
from backend.storage.database import create_database_engine, create_session_factory


def validate_cases(cases: object) -> None:
    if not isinstance(cases, list) or not cases:
        raise ValueError("Expected a nonempty JSON array of search cases.")
    for index, case in enumerate(cases, 1):
        if not isinstance(case, dict) or set(case) != {"query", "expected_files"}:
            raise ValueError(f"Case {index} requires query and expected_files.")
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
) -> dict:
    """Measure file coverage while preserving the original chunk ranks."""
    validate_cases(cases)
    results = []
    for case in cases:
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
        missing = expected.difference(paths)
        rank = next((i for i, path in enumerate(paths, 1) if path in expected), None)
        results.append(
            {
                "query": case["query"],
                "retrieval_ms": elapsed_ms,
                "retrieved_files": paths,
                "missing_files": sorted(missing),
                "first_relevant_rank": rank,
                "recall": (len(expected) - len(missing)) / len(expected),
            }
        )

    ranks = [row["first_relevant_rank"] for row in results]
    return {
        "repository_url": repository_url,
        "top_k": top_k,
        "mean_retrieval_ms": mean(row["retrieval_ms"] for row in results),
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
    args = parser.parse_args()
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
        )
        print(json.dumps(report, indent=2))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
