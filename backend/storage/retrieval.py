"""Cosine-similarity retrieval over stored code chunks."""
import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.storage.models import CodeChunk, EMBEDDING_DIMENSION, Repository


def search_code_chunks(
    session: Session,
    query_embedding,
    top_k: int = 5,
    repository_url: str | None = None,
) -> list[tuple[CodeChunk, float]]:
    """Return (chunk, cosine similarity) pairs ordered from most relevant."""
    if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k <= 0:
        raise ValueError("top_k must be a positive integer.")

    vector = np.asarray(query_embedding, dtype=np.float32)
    if vector.shape != (EMBEDDING_DIMENSION,):
        raise ValueError(
            f"Query embedding must have {EMBEDDING_DIMENSION} dimensions."
        )
    if not np.isfinite(vector).all():
        raise ValueError("Query embedding must contain only finite values.")
    norm = float(np.linalg.norm(vector))
    if not np.isclose(norm, 1.0, atol=1e-4):
        raise ValueError("Query embedding must be L2-normalized.")

    distance = CodeChunk.embedding.cosine_distance(vector.tolist())
    statement = select(CodeChunk, (1.0 - distance).label("similarity"))
    if repository_url is not None:
        statement = statement.join(Repository).where(Repository.url == repository_url)
    statement = statement.order_by(distance).limit(top_k)

    return [
        (chunk, float(similarity))
        for chunk, similarity in session.execute(statement).all()
    ]
