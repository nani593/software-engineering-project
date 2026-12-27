"""Index one Python repository snapshot for hybrid search."""

import argparse
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from sqlalchemy.orm import sessionmaker

from backend.ingestion.code_chunker import create_code_chunks
from backend.ingestion.code_parser import parse_python_files
from backend.ingestion.embedder import CodeEmbedder
from backend.ingestion.github_loader import clone_repository, normalize_repository_url
from backend.ingestion.markdown_chunker import (
    create_readme_chunks,
    read_root_readme,
    readme_ingestion_enabled,
)
from backend.storage.database import create_database_engine, create_session_factory
from backend.storage.repository import store_repository_chunks


@dataclass(frozen=True)
class IndexResult:
    repository_id: UUID
    repository_url: str
    files_indexed: int
    chunks_indexed: int


def index_repository(
    repository_url: str,
    session_factory: sessionmaker,
    *,
    embedder: CodeEmbedder | None = None,
) -> IndexResult:
    """Prepare a complete snapshot before opening the replacement transaction."""
    url = normalize_repository_url(repository_url)
    include_readme = readme_ingestion_enabled()
    with TemporaryDirectory() as directory:
        checkout = clone_repository(repository_url, directory=Path(directory))
        units = parse_python_files(checkout)
        readme = read_root_readme(checkout) if include_readme else None

    if not any(unit["type"] != "import" for unit in units):
        raise ValueError("No indexable Python definitions found.")

    if embedder is None:
        embedder = CodeEmbedder()
    chunks = create_code_chunks(
        units,
        tokenizer=embedder.model.tokenizer,
        max_sequence_length=embedder.max_sequence_length,
    )
    if not chunks:
        raise ValueError("No searchable chunks produced.")
    if include_readme:
        chunks.extend(
            create_readme_chunks(
                readme, embedder.model.tokenizer, embedder.max_sequence_length
            )
        )
    embeddings = embedder.embed_documents(chunks)

    # The context commits on success and rolls back even a partially flushed write.
    with session_factory.begin() as session:
        repository = store_repository_chunks(
            session, url, url.rsplit("/", 1)[-1], chunks, embeddings
        )
        repository_id = repository.id

    return IndexResult(
        repository_id, url, len({chunk["file_path"] for chunk in chunks}), len(chunks)
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository_url")
    args = parser.parse_args()
    engine = create_database_engine()
    try:
        result = index_repository(args.repository_url, create_session_factory(engine))
        print(
            f"Indexed {result.repository_url} ({result.repository_id}): "
            f"{result.files_indexed} files, {result.chunks_indexed} chunks"
        )
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
