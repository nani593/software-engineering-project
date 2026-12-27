"""Keyword, vector, and reciprocal-rank-fused code retrieval."""

import os
import re
from collections.abc import Sequence
from itertools import pairwise

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.storage.models import EMBEDDING_DIMENSION, CodeChunk, Repository


def _validated_query_embedding(query_embedding) -> list[float]:
    vector = np.asarray(query_embedding, dtype=np.float32)
    if vector.shape != (EMBEDDING_DIMENSION,):
        raise ValueError(f"Query embedding must have {EMBEDDING_DIMENSION} dimensions.")
    if not np.isfinite(vector).all():
        raise ValueError("Query embedding must contain only finite values.")
    norm = float(np.linalg.norm(vector))
    if not np.isclose(norm, 1.0, atol=1e-4):
        raise ValueError("Query embedding must be L2-normalized.")
    return vector.tolist()


def _validate_top_k(top_k: int, label: str = "top_k") -> None:
    if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k <= 0:
        raise ValueError(f"{label} must be a positive integer.")


def _candidate_filter(
    statement, repository_url: str | None, documentation: bool | None
):
    if documentation is not None:
        is_doc = CodeChunk.chunk_type == "documentation"
        statement = statement.where(is_doc if documentation else ~is_doc)
    if repository_url is not None:
        statement = statement.join(Repository).where(Repository.url == repository_url)
    return statement


def search_code_chunks(
    session: Session,
    query_embedding,
    top_k: int = 5,
    repository_url: str | None = None,
    *,
    documentation: bool | None = None,
) -> list[tuple[CodeChunk, float]]:
    """Return (chunk, cosine similarity) pairs ordered by similarity."""
    _validate_top_k(top_k)
    vector = _validated_query_embedding(query_embedding)

    distance = CodeChunk.embedding.cosine_distance(vector)
    statement = select(CodeChunk, (1.0 - distance).label("similarity"))
    statement = _candidate_filter(statement, repository_url, documentation)
    statement = statement.order_by(distance, CodeChunk.chunk_id).limit(top_k)

    return [
        (chunk, float(similarity))
        for chunk, similarity in session.execute(statement).all()
    ]


def search_code_chunks_by_keyword(
    session: Session,
    query: str,
    top_k: int = 5,
    repository_url: str | None = None,
    *,
    documentation: bool | None = None,
) -> list[tuple[CodeChunk, float]]:
    """Search code identifiers, metadata, paths, and source using PostgreSQL FTS.

    The PostgreSQL simple configuration avoids stemming. Underscores are
    normalized to spaces in indexed text and queries, allowing identifier searches
    by complete names or constituent words.
    """
    _validate_top_k(top_k)
    if not isinstance(query, str):
        raise TypeError("query must be a string.")
    if not query.strip():
        raise ValueError("query must not be empty.")

    tsquery = func.websearch_to_tsquery("simple", func.replace(query, "_", " "))
    rank = func.ts_rank_cd(CodeChunk.search_vector, tsquery).label("rank")
    statement = select(CodeChunk, rank).where(CodeChunk.search_vector.op("@@")(tsquery))
    statement = _candidate_filter(statement, repository_url, documentation)
    statement = statement.order_by(rank.desc(), CodeChunk.chunk_id).limit(top_k)

    return [(chunk, float(score)) for chunk, score in session.execute(statement).all()]


def reciprocal_rank_fusion(
    ranked_lists: Sequence[Sequence[tuple[CodeChunk, float]]],
    top_k: int = 5,
    rrf_k: int = 60,
) -> list[tuple[CodeChunk, float]]:
    """Fuse ranked result lists, deduplicating chunks by database identity."""
    _validate_top_k(top_k)
    if not isinstance(rrf_k, int) or isinstance(rrf_k, bool) or rrf_k <= 0:
        raise ValueError("rrf_k must be a positive integer.")

    scores: dict[object, float] = {}
    chunks: dict[object, CodeChunk] = {}
    for ranked_list in ranked_lists:
        seen_in_list: set[object] = set()
        for rank, (chunk, _) in enumerate(ranked_list, start=1):
            identity = chunk.id
            if identity in seen_in_list:
                continue
            seen_in_list.add(identity)
            chunks.setdefault(identity, chunk)
            scores[identity] = scores.get(identity, 0.0) + 1.0 / (rrf_k + rank)

    ordered_ids = sorted(
        scores,
        # Database UUIDs change on refresh. Prefer the stable source location.
        key=lambda identity: (
            -scores[identity],
            chunks[identity].chunk_id,
            str(identity),
        ),
    )
    return [(chunks[identity], scores[identity]) for identity in ordered_ids[:top_k]]


def _term_pair_query(query: str) -> str:
    """Relax prose into a bounded disjunction of neighboring word pairs."""
    if re.search(r'"|(?:^|\s)-|\bor\b', query, re.I) or not re.search(r"\s", query):
        return ""
    terms = re.findall(r"[^\W_]{3,}", query.casefold())[:16]
    ignored = {
        "how",
        "why",
        "where",
        "which",
        "what",
        "when",
        "are",
        "the",
        "does",
        "for",
        "and",
        "with",
        "from",
        "this",
        "that",
    }
    pairs = dict.fromkeys(
        f"{a} {b}"
        for a, b in pairwise(terms)
        if a != b and a not in ignored and b not in ignored
    )
    return " OR ".join(pairs)


def search_hybrid_code_chunks(
    session: Session,
    query: str,
    query_embedding,
    top_k: int = 5,
    candidate_k: int = 20,
    repository_url: str | None = None,
    rrf_k: int = 60,
    *,
    documentation: bool | None = None,
) -> list[tuple[CodeChunk, float]]:
    """Combine PostgreSQL keyword and pgvector candidates using RRF."""
    _validate_top_k(top_k)
    _validate_top_k(candidate_k, "candidate_k")
    if not isinstance(query, str):
        raise TypeError("query must be a string.")
    if not query.strip():
        raise ValueError("query must not be empty.")
    vector = _validated_query_embedding(query_embedding)

    # At READ COMMITTED each SELECT takes a fresh snapshot. Hold a shared
    # parent lock across both rankings while refresh takes an exclusive lock.
    if repository_url is not None:
        repository_statement = select(Repository.id).where(
            Repository.url == repository_url
        )
        # Read-only REPEATABLE READ already supplies one stable snapshot, and
        # PostgreSQL row locks require UPDATE permission even for FOR SHARE.
        if session.info.get("atlas_read_only_snapshot") is not True:
            repository_statement = repository_statement.with_for_update(read=True)
        repository_id = session.scalar(repository_statement)
        if repository_id is None:
            return []

    keyword_results = search_code_chunks_by_keyword(
        session,
        query,
        top_k=candidate_k,
        repository_url=repository_url,
        documentation=documentation,
    )
    # Natural questions often have no all-words match. Give one strong partial
    # match a vote, without flooding RRF with weak matches on common terms.
    if (
        not keyword_results
        and documentation is False
        and os.getenv("RETRIEVAL_TERM_PAIR_FALLBACK", "").strip().lower() == "true"
    ):
        relaxed = _term_pair_query(query)
        if relaxed:
            partial = search_code_chunks_by_keyword(
                session,
                relaxed,
                top_k=2,
                repository_url=repository_url,
                documentation=False,
            )
            if len(partial) == 1 or (
                len(partial) == 2 and partial[0][1] >= 3 * partial[1][1]
            ):
                keyword_results = partial[:1]
    vector_results = search_code_chunks(
        session,
        vector,
        top_k=candidate_k,
        repository_url=repository_url,
        documentation=documentation,
    )
    return reciprocal_rank_fusion(
        [keyword_results, vector_results], top_k=top_k, rrf_k=rrf_k
    )
