"""Repository-scoped search for evaluation, answer generation and API callers."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import sessionmaker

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
    vector = embedder.embed_query(query)
    with session_factory() as session:
        results = search_hybrid_code_chunks(
            session, query, vector, repository_url=url,
            top_k=top_k, candidate_k=max(20, top_k),
        )
        return [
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
            )
            for chunk, score in results
        ]
