"""Prepare one bounded public repository snapshot before any storage transaction."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from backend.ingestion.code_chunker import create_code_chunks
from backend.ingestion.code_parser import parse_python_files
from backend.ingestion.embedder import CodeEmbedder
from backend.ingestion.hosted_archive import (
    MAX_CHUNK_BYTES,
    MAX_CHUNKS,
    MAX_CODE_UNITS,
    HostedArchiveError,
    HostedSnapshot,
    fetch_hosted_snapshot,
)
from backend.ingestion.markdown_chunker import (
    create_readme_chunks,
    read_root_readme,
    readme_ingestion_enabled,
)


@dataclass(frozen=True)
class PreparedHostedIndex:
    repository_url: str
    commit_sha: str
    chunks: list[dict]
    embeddings: np.ndarray


def prepare_hosted_index(
    repository_url: str,
    *,
    embedder: CodeEmbedder,
    fetcher: Callable[[str, Path], HostedSnapshot] = fetch_hosted_snapshot,
) -> PreparedHostedIndex:
    include_readme = readme_ingestion_enabled()
    with TemporaryDirectory() as temporary:
        snapshot = fetcher(repository_url, Path(temporary) / "snapshot")
        units = parse_python_files(str(snapshot.directory))
        readme = read_root_readme(str(snapshot.directory)) if include_readme else None
    if len(units) > MAX_CODE_UNITS:
        raise HostedArchiveError("Repository exceeds the code definition limit.")
    if not any(unit["type"] != "import" for unit in units):
        raise HostedArchiveError("No indexable Python definitions found.")
    tokenizer = embedder.model.tokenizer
    limit = embedder.max_sequence_length
    chunks = create_code_chunks(units, tokenizer=tokenizer, max_sequence_length=limit)
    if not chunks:
        raise HostedArchiveError("No searchable chunks produced.")
    if include_readme:
        chunks.extend(create_readme_chunks(readme, tokenizer, limit))
    if (
        len(chunks) > MAX_CHUNKS
        or sum(len(c["content"].encode("utf-8")) for c in chunks) > MAX_CHUNK_BYTES
    ):
        raise HostedArchiveError("Repository exceeds the searchable chunk limit.")
    embeddings = embedder.embed_documents(chunks, batch_size=4)
    return PreparedHostedIndex(
        snapshot.repository_url, snapshot.commit_sha, chunks, embeddings
    )
