from unittest.mock import Mock

import numpy as np
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from backend.ingestion import pipeline
from backend.ingestion.file_filter import MAX_FILE_SIZE

URL = "https://github.com/example/demo"


@pytest.fixture
def checkout(monkeypatch):
    def clone(url, *, directory):
        assert url in ("https://github.com/Example/Demo.git/", URL)
        destination = directory / "example_demo"
        (destination / "src").mkdir(parents=True)
        (destination / "src" / "app.py").write_text("def run(): return 42")
        (destination / ".venv").mkdir()
        (destination / ".venv" / "ignored.py").write_text("def ignored(): pass")
        (destination / "big.py").write_text("def big(): pass\n" + " " * MAX_FILE_SIZE)
        (destination / "notes.md").write_text("def example(): pass")
        return str(destination)

    mock = Mock(side_effect=clone)
    monkeypatch.setattr(pipeline, "clone_repository", mock)
    return mock


@pytest.fixture
def embedder():
    model = Mock(max_sequence_length=512)
    model.model.tokenizer.return_value = {"input_ids": [1, 2]}
    model.embed_documents.return_value = np.eye(1, 384)
    return model


def test_refresh_replaces_snapshot_and_rolls_back_failure(
    checkout, embedder, monkeypatch
):
    # Exercise real SQLAlchemy transaction boundaries without needing pgvector.
    factory = sessionmaker(create_engine("sqlite://"))
    with factory.begin() as session:
        session.execute(text("CREATE TABLE snapshot (version INTEGER)"))

    def store(session, url, name, chunks, embeddings):
        assert url == URL and name == "demo"
        assert chunks == embedder.embed_documents.call_args.args[0]
        assert embeddings is embedder.embed_documents.return_value
        assert [chunk["chunk_id"] for chunk in chunks] == ["src/app.py:1-1"]
        session.execute(text("DELETE FROM snapshot"))
        if checkout.call_count == 3:
            raise RuntimeError("write failed")
        session.execute(
            text("INSERT INTO snapshot VALUES (:version)"),
            {"version": checkout.call_count},
        )
        return Mock(id=123)

    monkeypatch.setattr(pipeline, "store_repository_chunks", store)
    for url in ("https://github.com/Example/Demo.git/", URL):
        result = pipeline.index_repository(url, factory, embedder=embedder)
        assert result == pipeline.IndexResult(123, URL, 1, 1)
        assert not checkout.call_args.kwargs["directory"].exists()

    with pytest.raises(RuntimeError, match="write failed"):
        pipeline.index_repository(URL, factory, embedder=embedder)
    with factory() as session:
        assert session.scalars(text("SELECT version FROM snapshot")).all() == [2]


def test_empty_snapshot_never_writes(checkout, embedder):
    checkout.side_effect = lambda url, *, directory: str(directory)
    factory = Mock()
    with pytest.raises(ValueError, match="No indexable"):
        pipeline.index_repository(URL, factory, embedder=embedder)
    embedder.embed_documents.assert_not_called()
    factory.begin.assert_not_called()


def test_embedding_failure_never_writes(checkout, embedder):
    embedder.embed_documents.side_effect = RuntimeError("model failed")
    factory = Mock()
    with pytest.raises(RuntimeError, match="model failed"):
        pipeline.index_repository(URL, factory, embedder=embedder)
    factory.begin.assert_not_called()


def test_invalid_url_never_clones(checkout):
    with pytest.raises(ValueError, match="Invalid GitHub"):
        pipeline.index_repository("https://example.com/repo", Mock())
    checkout.assert_not_called()


@pytest.mark.parametrize("enabled", [True, False])
def test_readme_ingestion_toggle(checkout, embedder, monkeypatch, enabled):
    monkeypatch.setenv("INDEX_README_ENABLED", "true" if enabled else "false")
    readme = Mock(return_value=("README.md", "# Project\nDescription."))
    monkeypatch.setattr(pipeline, "read_root_readme", readme)
    factory = sessionmaker(create_engine("sqlite://"))
    embedder.embed_documents.return_value = np.eye(2 if enabled else 1, 384)
    store = Mock(return_value=Mock(id=123))
    monkeypatch.setattr(pipeline, "store_repository_chunks", store)
    pipeline.index_repository(URL, factory, embedder=embedder)
    chunks = embedder.embed_documents.call_args.args[0]
    assert any(c["file_path"] == "src/app.py" for c in chunks)
    assert any(c["file_path"] == "README.md" for c in chunks) is enabled
    assert readme.call_count == int(enabled)


def test_invalid_readme_toggle_fails_before_clone(checkout, embedder, monkeypatch):
    monkeypatch.setenv("INDEX_README_ENABLED", "invalid")
    with pytest.raises(ValueError, match="INDEX_README_ENABLED"):
        pipeline.index_repository(URL, Mock(), embedder=embedder)
    checkout.assert_not_called()
