import numpy as np
import pytest

from backend.storage.repository import _validated_embeddings
from backend.storage.retrieval import search_code_chunks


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
