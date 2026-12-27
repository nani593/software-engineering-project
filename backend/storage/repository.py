"""Persistence operations for a repository's complete indexed snapshot."""

import re
from collections.abc import Sequence

import numpy as np
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from backend.storage.models import EMBEDDING_DIMENSION, CodeChunk, Repository


def _validated_embeddings(embeddings: Sequence[Sequence[float]]) -> np.ndarray:
    vectors = np.asarray(embeddings, dtype=np.float32)
    if vectors.size == 0:
        return np.empty((0, EMBEDDING_DIMENSION), dtype=np.float32)
    if vectors.ndim != 2 or vectors.shape[1] != EMBEDDING_DIMENSION:
        raise ValueError(
            f"Expected embeddings with shape (n, {EMBEDDING_DIMENSION}); "
            f"received {vectors.shape}."
        )
    if not np.isfinite(vectors).all():
        raise ValueError("Embeddings must contain only finite values.")
    if not np.allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-4):
        raise ValueError("Embeddings must be L2-normalized.")
    return vectors


def store_repository_chunks(
    session: Session,
    repository_url: str,
    repository_name: str,
    chunks: list[dict],
    embeddings: Sequence[Sequence[float]],
    *,
    commit_sha: str | None = None,
) -> Repository:
    """Atomically replace the indexed chunks for one repository.

    The caller controls commit/rollback using the supplied SQLAlchemy session.
    """
    if not repository_url.strip() or not repository_name.strip():
        raise ValueError("Repository URL and name must not be empty.")
    if commit_sha is not None and not re.fullmatch(r"[a-f0-9]{40}", commit_sha):
        raise ValueError("Invalid snapshot commit SHA.")
    if len(chunks) != len(embeddings):
        raise ValueError("The number of chunks must match the number of embeddings.")

    vectors = _validated_embeddings(embeddings)
    required = ("chunk_id", "file_path", "type", "start_line", "end_line", "content")
    prepared = []
    for index, chunk in enumerate(chunks):
        missing = [field for field in required if field not in chunk]
        if missing:
            raise ValueError(
                f"Chunk {index} is missing required fields: {', '.join(missing)}"
            )
        if not chunk["content"].strip() or not chunk["file_path"].strip():
            raise ValueError(f"Chunk {index} has empty source content or file path.")
        if chunk["start_line"] < 1 or chunk["end_line"] < chunk["start_line"]:
            raise ValueError(f"Chunk {index} has invalid source line bounds.")
        prepared.append(
            {
                "chunk_id": str(chunk["chunk_id"]),
                "file_path": str(chunk["file_path"]),
                "name": chunk.get("name"),
                "chunk_type": str(chunk["type"]),
                "parent_name": chunk.get("parent_name"),
                "start_line": int(chunk["start_line"]),
                "end_line": int(chunk["end_line"]),
                "content": str(chunk["content"]),
                "embedding": vectors[index].tolist(),
            }
        )

    repository = session.scalar(
        select(Repository).where(Repository.url == repository_url).with_for_update()
    )
    if repository is None:
        repository = Repository(
            name=repository_name, url=repository_url, commit_sha=commit_sha
        )
        session.add(repository)
        session.flush()
    else:
        repository.name = repository_name
        repository.commit_sha = commit_sha
        session.execute(
            delete(CodeChunk).where(CodeChunk.repository_id == repository.id)
        )

    session.add_all(
        [CodeChunk(repository_id=repository.id, **record) for record in prepared]
    )
    session.flush()
    return repository
