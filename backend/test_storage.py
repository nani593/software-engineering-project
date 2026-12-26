import uuid
from types import SimpleNamespace

import numpy as np
import pytest

from backend.storage.repository import _validated_embeddings
from backend.storage.retrieval import (
    _term_pair_query,
    reciprocal_rank_fusion,
    search_code_chunks,
    search_code_chunks_by_keyword,
    search_hybrid_code_chunks,
)


def test_embedding_validation_accepts_normalized_384_vectors():
    vectors = np.zeros((2, 384), dtype=np.float32)
    vectors[:, 0] = 1.0
    assert _validated_embeddings(vectors).shape == (2, 384)


def test_embedding_validation_accepts_empty_batch():
    assert _validated_embeddings([]).shape == (0, 384)


@pytest.mark.parametrize(
    "vectors",
    [
        np.zeros((1, 383)),
        np.zeros((1, 384)),
        np.full((1, 384), np.nan),
        np.ones((1, 384)),
    ],
)
def test_embedding_validation_rejects_invalid_vectors(vectors):
    with pytest.raises(ValueError):
        _validated_embeddings(vectors)


@pytest.mark.parametrize("top_k", [0, -1, True, 1.5])
def test_retrieval_rejects_invalid_top_k(top_k):
    query = np.zeros(384, dtype=np.float32)
    query[0] = 1.0
    with pytest.raises(ValueError, match="top_k"):
        search_code_chunks(None, query, top_k=top_k)


def test_retrieval_rejects_wrong_query_dimension():
    with pytest.raises(ValueError, match="384 dimensions"):
        search_code_chunks(None, np.ones(383, dtype=np.float32))


@pytest.mark.parametrize("query", ["", "   ", "\n\t"])
def test_keyword_retrieval_rejects_empty_query(query):
    with pytest.raises(ValueError, match="query"):
        search_code_chunks_by_keyword(None, query)


def test_keyword_retrieval_rejects_non_string_query():
    with pytest.raises(TypeError, match="query"):
        search_code_chunks_by_keyword(None, None)


def test_rrf_combines_rankings_and_deduplicates_chunks():
    first = SimpleNamespace(id=uuid.UUID(int=1), chunk_id="first")
    second = SimpleNamespace(id=uuid.UUID(int=2), chunk_id="second")
    third = SimpleNamespace(id=uuid.UUID(int=3), chunk_id="third")

    fused = reciprocal_rank_fusion(
        [
            [(first, 0.9), (second, 0.8)],
            [(second, 0.7), (third, 0.6)],
        ],
        top_k=3,
        rrf_k=60,
    )

    assert [chunk.chunk_id for chunk, _ in fused] == ["second", "first", "third"]
    assert fused[0][1] == pytest.approx(1 / 61 + 1 / 62)
    assert fused[1][1] == pytest.approx(1 / 61)
    assert len({chunk.id for chunk, _ in fused}) == 3


@pytest.mark.parametrize(
    "query",
    ['"build tools"', "run -debug", "foo OR bar", "exact_symbol", "how is it", "!!!"],
)
def test_pair_fallback_preserves_explicit_queries(query):
    assert _term_pair_query(query) == ""


def test_pair_fallback_normalizes_and_bounds_prose():
    assert _term_pair_query("Where is retry-budget enforced?") == (
        "retry budget OR budget enforced"
    )
    assert (
        len(_term_pair_query(" ".join(f"term{i}" for i in range(100))).split(" OR "))
        <= 15
    )


def test_rrf_handles_empty_rankings():
    assert reciprocal_rank_fusion([[], []]) == []


def test_equal_scores_use_source_location_before_random_database_id():
    a = SimpleNamespace(id=uuid.UUID(int=2), chunk_id="a.py:1-2")
    b = SimpleNamespace(id=uuid.UUID(int=1), chunk_id="b.py:1-2")
    hits = reciprocal_rank_fusion([[(b, 1)], [(a, 1)]])
    assert [chunk for chunk, _ in hits] == [a, b]


@pytest.mark.parametrize("rrf_k", [0, -1, True, 1.5])
def test_rrf_rejects_invalid_constant(rrf_k):
    with pytest.raises(ValueError, match="rrf_k"):
        reciprocal_rank_fusion([], rrf_k=rrf_k)


def test_hybrid_retrieval_validates_arguments_before_database_access():
    with pytest.raises(ValueError, match="candidate_k"):
        search_hybrid_code_chunks(None, "query", np.eye(1, 384)[0], candidate_k=0)
    with pytest.raises(ValueError, match="query"):
        search_hybrid_code_chunks(None, "  ", np.eye(1, 384)[0])
