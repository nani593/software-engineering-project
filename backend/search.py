"""Repository-scoped search for evaluation, answer generation and API callers."""

import re
from collections import Counter
from dataclasses import dataclass
from urllib.parse import quote
from uuid import UUID

from sqlalchemy.orm import sessionmaker

from backend.core.observability import trace_span, update_observation
from backend.ingestion.embedder import CodeEmbedder
from backend.ingestion.github_loader import normalize_repository_url
from backend.storage.retrieval import search_hybrid_code_chunks


@dataclass(frozen=True)
class SearchHit:
    repository_id: UUID
    chunk_id: str
    file_path: str
    start_line: int
    end_line: int
    name: str | None
    parent_name: str | None
    chunk_type: str
    content: str
    score: float
    source_url: str | None = None


def _rank_candidates(results, query: str, top_k: int):
    """Apply bounded rank penalties, preserving raw fusion scores."""
    test_query = re.search(
        r"\b(?:tests?|testing|pytest|fixtures?|coverage)\b|\btest_", query, re.I
    )
    if test_query:
        return results[:top_k]

    ranked = []
    counts = Counter()
    for rank, (chunk, score) in enumerate(results):
        path = chunk.file_path.lower().replace("\\", "/")
        *directories, filename = path.split("/")
        is_test = (
            any(part in {"test", "tests"} for part in directories)
            or filename.startswith("test_")
            or filename.endswith("_test.py")
            or filename == "conftest.py"
        )
        symbol = (path, chunk.parent_name, chunk.name)
        counts[symbol] += 1
        # Keep complementary pieces of a split method, then favor other symbols.
        penalty = (5 if is_test else 0) + (3 if counts[symbol] > 2 else 0)
        ranked.append((rank + penalty, chunk, score))
    ranked.sort(key=lambda item: item[0])
    return [(chunk, score) for _, chunk, score in ranked[:top_k]]


def search_repository(
    repository_url: str,
    query: str,
    session_factory: sessionmaker,
    *,
    embedder: CodeEmbedder,
    top_k: int = 5,
) -> list[SearchHit]:
    """Return ranked source excerpts that remain usable after the session closes."""
    url = normalize_repository_url(repository_url)
    if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k < 1:
        raise ValueError("top_k must be a positive integer.")
    pool_size = top_k + 8
    with trace_span(
        "retrieval", as_type="retriever", metadata={"top_k": top_k}
    ) as span:
        with trace_span("query-embedding", as_type="embedding"):
            vector = embedder.embed_query(query)
        with session_factory() as session:
            with trace_span(
                "hybrid-search", metadata={"candidate_k": max(20, pool_size)}
            ) as hybrid:
                results = search_hybrid_code_chunks(
                    session,
                    query,
                    vector,
                    repository_url=url,
                    top_k=pool_size,
                    candidate_k=max(20, pool_size),
                )
                update_observation(hybrid, metadata={"candidate_count": len(results)})
            with trace_span("rank-candidates"):
                hits = [
                    SearchHit(
                        repository_id=chunk.repository_id,
                        chunk_id=chunk.chunk_id,
                        file_path=chunk.file_path,
                        start_line=chunk.start_line,
                        end_line=chunk.end_line,
                        name=chunk.name,
                        parent_name=chunk.parent_name,
                        chunk_type=chunk.chunk_type,
                        content=chunk.content,
                        score=score,
                        source_url=(
                            f"{url}/blob/HEAD/{quote(chunk.file_path)}"
                            f"#L{chunk.start_line}-L{chunk.end_line}"
                        ),
                    )
                    for chunk, score in _rank_candidates(results, query, top_k)
                ]
        update_observation(span, metadata={"returned_count": len(hits)})
        return hits
