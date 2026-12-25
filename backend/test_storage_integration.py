"""PostgreSQL + pgvector integration tests.

These tests require TEST_DATABASE_URL to point to a dedicated database whose
name contains "test". Run them only with --run-integration.
"""

import os
import uuid
from unittest.mock import Mock

import numpy as np
import pytest
from dotenv import load_dotenv
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from backend.answer import answer_repository
from backend.api import create_app
from backend.evaluation import evaluate_repository
from backend.ingestion import pipeline
from backend.search import search_repository
from backend.storage import retrieval
from backend.storage.models import CodeChunk, Repository
from backend.storage.repository import store_repository_chunks
from backend.storage.retrieval import (
    search_code_chunks,
    search_code_chunks_by_keyword,
    search_hybrid_code_chunks,
)

pytestmark = pytest.mark.integration

load_dotenv()

TEST_REPOSITORY_PREFIX = "postgresql-test://integration/"


def _test_database_url() -> str:
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.fail(
            "TEST_DATABASE_URL is required; configure a dedicated PostgreSQL "
            "test database before running integration tests."
        )

    parsed = make_url(url)
    database_name = (parsed.database or "").lower()
    development_url = os.getenv("DATABASE_URL")
    if "test" not in database_name:
        pytest.fail(
            "TEST_DATABASE_URL must target a database whose name contains 'test'."
        )
    if development_url and url == development_url:
        pytest.fail("TEST_DATABASE_URL must differ from DATABASE_URL.")
    return url


@pytest.fixture(scope="session")
def test_engine():
    url = _test_database_url()
    engine = create_engine(url, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        yield engine
    except Exception as exc:
        pytest.fail(
            f"PostgreSQL test database is unavailable: {exc}",
            pytrace=False,
        )
    finally:
        engine.dispose()


@pytest.fixture
def test_session(test_engine):
    with Session(test_engine) as session:
        yield session


@pytest.fixture(autouse=True)
def clean_test_repositories(test_engine):
    with Session(test_engine) as session:
        session.query(Repository).filter(
            Repository.url.startswith(TEST_REPOSITORY_PREFIX)
        ).delete(synchronize_session=False)
        session.commit()

    yield

    with Session(test_engine) as session:
        session.query(Repository).filter(
            Repository.url.startswith(TEST_REPOSITORY_PREFIX)
        ).delete(synchronize_session=False)
        session.commit()


def _unique_url(label: str) -> str:
    return f"{TEST_REPOSITORY_PREFIX}{label}-{uuid.uuid4()}"


def _embedding(first_axis: float = 1.0, second_axis: float = 0.0) -> np.ndarray:
    vector = np.zeros(384, dtype=np.float32)
    vector[0] = first_axis
    vector[1] = second_axis
    norm = float(np.linalg.norm(vector))
    return vector / norm


def _chunk(
    chunk_id: str,
    content: str,
    *,
    file_path: str = "src/example.py",
    name: str | None = "example",
    chunk_type: str = "function",
    parent_name: str | None = None,
    start_line: int = 1,
    end_line: int = 3,
) -> dict:
    return {
        "chunk_id": chunk_id,
        "file_path": file_path,
        "name": name,
        "type": chunk_type,
        "parent_name": parent_name,
        "start_line": start_line,
        "end_line": end_line,
        "content": content,
    }


def test_index_refresh_and_search(test_engine, monkeypatch, tmp_path):
    # Bind every session to one outer transaction so even committed test URLs
    # disappear when the connection closes.
    url = f"https://github.com/example/{uuid.uuid4().hex}"
    source = tmp_path / "api.py"
    monkeypatch.setattr(pipeline, "clone_repository", Mock(return_value=str(tmp_path)))
    embedder = Mock(max_sequence_length=512)
    embedder.model.tokenizer.return_value = {"input_ids": [1, 2]}
    embedder.embed_documents.return_value = [_embedding()]
    embedder.embed_query.return_value = _embedding()
    with test_engine.connect() as connection:
        connection.begin()
        factory = sessionmaker(connection, join_transaction_mode="create_savepoint")
        source.write_text("def old_name(): return 1")
        first = pipeline.index_repository(url, factory, embedder=embedder)
        pipeline.index_repository(url + "-other", factory, embedder=embedder)
        source.write_text("def redirect_target():\n    return 42")
        refreshed = pipeline.index_repository(url + ".git", factory, embedder=embedder)
        assert first.repository_id == refreshed.repository_id
        hits = search_repository(
            url.replace("example", "Example") + ".git/",
            "redirect_target", factory, embedder=embedder,
        )
        assert len(hits) == 1
        hit = hits[0]
        assert hit.repository_id == first.repository_id
        assert hit.name == "redirect_target"
        assert hit.file_path == "api.py"
        assert hit.source_url == f"{url}/blob/HEAD/api.py#L1-L2"
        assert (hit.start_line, hit.end_line) == (1, 2)
        assert hit.score == pytest.approx(2 / 61)
        assert "return 42" in hit.content

        report = evaluate_repository(
            url,
            [{"query": "redirect_target", "expected_files": ["api.py", "absent.py"]}],
            factory,
            embedder=embedder,
        )
        assert report["results"][0]["retrieved_files"] == ["api.py"]
        assert report["mean_reciprocal_rank"] == 1
        assert report["mean_recall"] == 0.5

        model = Mock()
        model.invoke.return_value.content = (
            '{"claims":[{"text":"It returns 42.","sources":[1]}]}'
        )
        answer = answer_repository(
            url, "redirect_target", factory, embedder=embedder, llm=model
        )
        assert answer.text == "It returns 42. [1]"
        assert answer.sources == (hit,)


def test_api_repository_lifecycle(test_engine, monkeypatch, tmp_path):
    url = f"https://github.com/example/{uuid.uuid4().hex}"
    source = tmp_path / "demo.py"
    source.write_text("def before(): return 17")
    monkeypatch.setattr(pipeline, "clone_repository", Mock(return_value=str(tmp_path)))
    embedder = Mock(max_sequence_length=512)
    embedder.model.tokenizer.return_value = {"input_ids": [1, 2]}
    embedder.embed_documents.return_value = [_embedding()]
    embedder.embed_query.return_value = _embedding()
    chat = Mock()
    chat.invoke.return_value.content = '{"claims":[{"text":"43","sources":[1]}]}'
    monkeypatch.setattr("backend.answer.get_llm", lambda: chat)
    with test_engine.connect() as connection:
        connection.begin()
        factory = sessionmaker(connection, join_transaction_mode="create_savepoint")
        with TestClient(create_app(factory, embedder=embedder)) as client:
            assert client.get("/health").status_code == 200
            data = {"repository_url": url + ".GIT/"}
            response = client.post("/repositories", json=data)
            assert response.status_code == 201
            result = response.json()
            assert result["repository_url"] == url
            assert result["chunks_indexed"] == 1
            repo_id = result["repository_id"]
            base = f"/repositories/{repo_id}"
            duplicate = client.post("/repositories", json={"repository_url": url})
            assert duplicate.status_code == 409
            assert client.get(base).json()["url"] == url
            assert client.get("/repositories").status_code == 200
            source.write_text("def after(): return 43")
            assert client.post(base + "/refresh").json()["repository_id"] == repo_id
            source.write_text("import sys")
            assert client.post(base + "/refresh").status_code == 422
            hits = client.post(base + "/search", json={"query": "after"}).json()
            assert [hit["name"] for hit in hits] == ["after"]
            assert "embedding" not in hits[0]
            answer = client.post(base + "/ask", json={"question": "after"}).json()
            assert answer == {"text": "43 [1]", "sources": hits}
            assert client.delete(base).status_code == 204
            assert client.get(base).status_code == 404
            assert client.delete(base).status_code == 404
            assert client.post(base + "/ask", json={"question": "x"}).status_code == 404
            chat.invoke.assert_called_once()
        assert connection.scalar(
            select(CodeChunk.id).where(CodeChunk.repository_id == uuid.UUID(repo_id))
        ) is None


def test_database_connectivity(test_engine):
    inspector = inspect(test_engine)
    with test_engine.connect() as connection:
        assert connection.execute(text("SELECT 1")).scalar_one() == 1
        extension_exists = connection.execute(
            text("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')")
        ).scalar_one()
        migration = connection.execute(
            text(
                "SELECT version_num FROM alembic_version "
                "WHERE version_num = '0002_hybrid_search'"
            )
        ).scalar_one_or_none()

    assert extension_exists is True
    assert migration == "0002_hybrid_search"
    assert inspector.has_table("repositories")
    assert inspector.has_table("code_chunks")
    columns = {column["name"] for column in inspector.get_columns("code_chunks")}
    assert "search_vector" in columns
    indexes = inspector.get_indexes("code_chunks")
    assert any(index["name"] == "ix_code_chunks_search_vector" for index in indexes)


def test_store_repository_and_code_chunks(test_session):
    url = _unique_url("stored")
    chunks = [
        _chunk("A1", "def alpha():\n    return 1", file_path="src/a.py"),
        _chunk(
            "A2",
            "class Alpha:\n    enabled = True",
            file_path="src/a.py",
            name="Alpha",
            chunk_type="class",
            parent_name=None,
            start_line=5,
            end_line=6,
        ),
    ]
    embeddings = [_embedding(), _embedding(0.0, 1.0)]

    repository = store_repository_chunks(
        test_session, url, "Stored Repository", chunks, embeddings
    )
    test_session.commit()
    test_session.expire_all()

    stored_repository = test_session.scalar(
        select(Repository).where(Repository.url == url)
    )
    assert stored_repository is not None
    assert stored_repository.id == repository.id
    assert stored_repository.name == "Stored Repository"

    stored_chunks = test_session.scalars(
        select(CodeChunk)
        .where(CodeChunk.repository_id == repository.id)
        .order_by(CodeChunk.chunk_id)
    ).all()
    assert [chunk.chunk_id for chunk in stored_chunks] == ["A1", "A2"]

    by_id = {chunk.chunk_id: chunk for chunk in stored_chunks}
    assert by_id["A1"].file_path == "src/a.py"
    assert by_id["A1"].name == "example"
    assert by_id["A1"].chunk_type == "function"
    assert by_id["A1"].start_line == 1
    assert by_id["A1"].end_line == 3
    assert by_id["A1"].content == "def alpha():\n    return 1"
    assert by_id["A2"].parent_name is None
    assert np.asarray(by_id["A1"].embedding, dtype=np.float32).shape == (384,)


def test_cosine_similarity_ranking(test_session):
    url = _unique_url("similarity")
    vector_a = _embedding()
    vector_b = _embedding(0.8, 0.6)
    vector_c = _embedding(0.0, 1.0)
    chunks = [
        _chunk("identical", "identical"),
        _chunk("similar", "similar"),
        _chunk("orthogonal", "orthogonal"),
    ]

    store_repository_chunks(
        test_session,
        url,
        "Similarity Repository",
        chunks,
        [vector_a, vector_b, vector_c],
    )
    test_session.commit()

    results = search_code_chunks(test_session, vector_a, top_k=3, repository_url=url)
    assert [chunk.chunk_id for chunk, _ in results] == [
        "identical",
        "similar",
        "orthogonal",
    ]
    scores = [score for _, score in results]
    assert scores[0] == pytest.approx(1.0, abs=1e-6)
    assert scores[1] == pytest.approx(0.8, abs=1e-6)
    assert scores[2] == pytest.approx(0.0, abs=1e-6)
    assert all(np.isfinite(score) for score in scores)
    assert scores == sorted(scores, reverse=True)

    limited = search_code_chunks(test_session, vector_a, top_k=1, repository_url=url)
    assert len(limited) == 1


def test_repository_filtering(test_session):
    url_a = _unique_url("filter-a")
    url_b = _unique_url("filter-b")
    vector = _embedding()

    store_repository_chunks(
        test_session,
        url_a,
        "Repository A",
        [_chunk("A-only", "repository a")],
        [vector],
    )
    store_repository_chunks(
        test_session,
        url_b,
        "Repository B",
        [_chunk("B-only", "repository b")],
        [vector],
    )
    test_session.commit()

    unfiltered = search_code_chunks(test_session, vector, top_k=10)
    assert {chunk.chunk_id for chunk, _ in unfiltered} >= {"A-only", "B-only"}

    filtered_a = search_code_chunks(
        test_session, vector, top_k=10, repository_url=url_a
    )
    assert [chunk.chunk_id for chunk, _ in filtered_a] == ["A-only"]

    filtered_b = search_code_chunks(
        test_session, vector, top_k=10, repository_url=url_b
    )
    assert [chunk.chunk_id for chunk, _ in filtered_b] == ["B-only"]


def test_empty_repository(test_session):
    url = _unique_url("empty")
    store_repository_chunks(test_session, url, "Empty Repository", [], [])
    test_session.commit()

    repository = test_session.scalar(select(Repository).where(Repository.url == url))
    assert repository is not None
    assert (
        test_session.scalars(
            select(CodeChunk).where(CodeChunk.repository_id == repository.id)
        ).all()
        == []
    )
    assert (
        search_code_chunks(test_session, _embedding(), top_k=5, repository_url=url)
        == []
    )


def test_duplicate_chunk_protection(test_engine, test_session):
    url_a = _unique_url("duplicates-a")
    url_b = _unique_url("duplicates-b")
    vector = _embedding()
    chunk = _chunk("shared-id", "first")

    store_repository_chunks(test_session, url_a, "Repository A", [chunk], [vector])
    test_session.commit()
    repository_a = test_session.scalar(
        select(Repository).where(Repository.url == url_a)
    )

    with Session(test_engine) as duplicate_session:
        duplicate_session.add(
            CodeChunk(
                repository_id=repository_a.id,
                chunk_id="shared-id",
                file_path="src/duplicate.py",
                name="duplicate",
                chunk_type="function",
                parent_name=None,
                start_line=1,
                end_line=1,
                content="duplicate",
                embedding=vector.tolist(),
            )
        )
        with pytest.raises(IntegrityError):
            duplicate_session.flush()
        duplicate_session.rollback()

    store_repository_chunks(
        test_session,
        url_b,
        "Repository B",
        [_chunk("shared-id", "same id in another repository")],
        [vector],
    )
    test_session.commit()
    assert (
        test_session.scalar(select(Repository).where(Repository.url == url_b))
        is not None
    )


def test_repository_snapshot_replacement(test_session):
    url = _unique_url("replacement")
    vector = _embedding()
    initial = [
        _chunk("A1", "first"),
        _chunk("A2", "second"),
        _chunk("A3", "third"),
    ]
    store_repository_chunks(
        test_session,
        url,
        "Replacement Repository",
        initial,
        [vector, vector, vector],
    )
    test_session.commit()

    replacement = [
        _chunk("A1", "replacement first"),
        _chunk("A4", "fourth"),
    ]
    repository = store_repository_chunks(
        test_session,
        url,
        "Replacement Repository Updated",
        replacement,
        [vector, vector],
    )
    test_session.commit()

    repository_records = test_session.scalars(
        select(Repository).where(Repository.url == url)
    ).all()
    assert len(repository_records) == 1
    assert repository_records[0].name == "Replacement Repository Updated"

    chunks = test_session.scalars(
        select(CodeChunk)
        .where(CodeChunk.repository_id == repository.id)
        .order_by(CodeChunk.chunk_id)
    ).all()
    assert {chunk.chunk_id for chunk in chunks} == {"A1", "A4"}
    by_id = {chunk.chunk_id: chunk for chunk in chunks}
    assert by_id["A1"].content == "replacement first"


def test_transaction_rollback(test_engine, test_session):
    url = _unique_url("rollback")
    vector = _embedding()

    store_repository_chunks(
        test_session,
        url,
        "Rolled Back Repository",
        [_chunk("rollback-1", "must not persist")],
        [vector],
    )
    test_session.flush()
    test_session.rollback()

    with Session(test_engine) as fresh_session:
        repository = fresh_session.scalar(
            select(Repository).where(Repository.url == url)
        )
        assert repository is None
        assert (
            fresh_session.scalar(
                select(CodeChunk).where(CodeChunk.content == "must not persist")
            )
            is None
        )


def test_foreign_key_cascade(test_session):
    url = _unique_url("cascade")
    repository = store_repository_chunks(
        test_session,
        url,
        "Cascade Repository",
        [_chunk("cascade-1", "cascade content")],
        [_embedding()],
    )
    test_session.commit()
    repository_id = repository.id

    test_session.execute(delete(Repository).where(Repository.id == repository_id))
    test_session.commit()

    assert test_session.get(Repository, repository_id) is None
    assert (
        test_session.scalar(
            select(CodeChunk).where(CodeChunk.repository_id == repository_id)
        )
        is None
    )


def test_retrieval_edge_cases(test_session):
    vector = _embedding()
    missing_url = _unique_url("missing")

    assert search_code_chunks(test_session, vector, top_k=5) == []
    assert (
        search_code_chunks(test_session, vector, top_k=5, repository_url=missing_url)
        == []
    )

    url = _unique_url("edge")
    store_repository_chunks(
        test_session,
        url,
        "Edge Repository",
        [
            _chunk("edge-1", "edge one"),
            _chunk("edge-2", "edge two"),
        ],
        [_embedding(), _embedding(0.8, 0.6)],
    )
    test_session.commit()

    assert len(search_code_chunks(test_session, vector, top_k=1)) <= 1
    assert len(search_code_chunks(test_session, vector, top_k=20)) == 2
    assert (
        search_code_chunks(test_session, vector, top_k=5, repository_url=missing_url)
        == []
    )


def test_keyword_retrieval_matches_identifiers_and_file_metadata(test_session):
    url = _unique_url("keyword")
    chunks = [
        _chunk(
            "keyword-target",
            "def store_repository_chunks(session):\n    return persist_snapshot()",
            file_path="backend/storage/repository.py",
            name="store_repository_chunks",
        ),
        _chunk(
            "unrelated",
            "def calculate_total(items):\n    return sum(items)",
            file_path="backend/utils/math_helpers.py",
            name="calculate_total",
        ),
        _chunk(
            "filename-match",
            "def load_config():\n    return {}",
            file_path="backend/storage/config_loader.py",
            name="load_config",
        ),
    ]
    store_repository_chunks(
        test_session,
        url,
        "Keyword Repository",
        chunks,
        [_embedding(), _embedding(0.0, 1.0), _embedding(0.8, 0.6)],
    )
    test_session.commit()

    exact_identifier = search_code_chunks_by_keyword(
        test_session, "store_repository_chunks", repository_url=url
    )
    assert exact_identifier
    assert exact_identifier[0][0].chunk_id == "keyword-target"

    constituent_terms = search_code_chunks_by_keyword(
        test_session, "store repository chunks", repository_url=url
    )
    assert constituent_terms
    assert constituent_terms[0][0].chunk_id == "keyword-target"

    file_match = search_code_chunks_by_keyword(
        test_session, "config_loader.py", repository_url=url
    )
    assert file_match
    assert file_match[0][0].chunk_id == "filename-match"


def test_keyword_retrieval_repository_filter_and_top_k(test_session):
    url_a = _unique_url("keyword-filter-a")
    url_b = _unique_url("keyword-filter-b")
    vector = _embedding()
    for url, chunk_id in ((url_a, "alpha"), (url_b, "beta")):
        store_repository_chunks(
            test_session,
            url,
            f"Keyword {chunk_id}",
            [
                _chunk(
                    chunk_id,
                    "def shared_search_term(): pass",
                    name="shared_search_term",
                )
            ],
            [vector],
        )
    test_session.commit()

    all_results = search_code_chunks_by_keyword(
        test_session, "shared_search_term", top_k=10
    )
    assert {chunk.chunk_id for chunk, _ in all_results} >= {"alpha", "beta"}
    filtered = search_code_chunks_by_keyword(
        test_session, "shared_search_term", top_k=1, repository_url=url_a
    )
    assert [chunk.chunk_id for chunk, _ in filtered] == ["alpha"]


def test_keyword_retrieval_no_match_and_punctuation_only(test_session):
    url = _unique_url("keyword-empty")
    store_repository_chunks(
        test_session,
        url,
        "Keyword Empty",
        [_chunk("one", "def existing_function(): pass")],
        [_embedding()],
    )
    test_session.commit()

    assert search_code_chunks_by_keyword(
        test_session, "nonexistent_identifier", repository_url=url
    ) == []
    assert search_code_chunks_by_keyword(
        test_session, "!!! ???", repository_url=url
    ) == []


def test_hybrid_retrieval_fuses_keyword_and_vector_results(test_session):
    url = _unique_url("hybrid")
    chunks = [
        _chunk(
            "keyword-hit",
            "def exact_lookup_target():\n    return 'keyword match'",
            name="exact_lookup_target",
        ),
        _chunk("vector-hit", "unrelated source code", name="unrelated"),
        _chunk("neither", "another unrelated implementation", name="other"),
    ]
    store_repository_chunks(
        test_session,
        url,
        "Hybrid Repository",
        chunks,
        [_embedding(0.8, 0.6), _embedding(), _embedding(0.0, 1.0)],
    )
    test_session.commit()

    keyword = search_code_chunks_by_keyword(
        test_session, "exact_lookup_target", repository_url=url, top_k=3
    )
    vector = search_code_chunks(
        test_session, _embedding(), repository_url=url, top_k=3
    )
    hybrid = search_hybrid_code_chunks(
        test_session,
        "exact_lookup_target",
        _embedding(),
        repository_url=url,
        top_k=3,
        candidate_k=3,
    )

    assert keyword[0][0].chunk_id == "keyword-hit"
    assert vector[0][0].chunk_id == "vector-hit"
    assert hybrid[0][0].chunk_id in {"keyword-hit", "vector-hit"}
    assert len({chunk.id for chunk, _ in hybrid}) == len(hybrid)
    assert len(hybrid) == 3


def test_refresh_cannot_change_snapshot_between_rankings(
    test_engine, test_session, monkeypatch
):
    url = _unique_url("concurrent")

    def store(session, name):
        store_repository_chunks(
            session, url, "demo", [_chunk(name, f"def {name}(): pass")], [_embedding()]
        )

    store(test_session, "before")
    test_session.commit()
    vector_search = retrieval.search_code_chunks

    def attempt_refresh(*args, **kwargs):
        with Session(test_engine) as writer:
            writer.execute(text("SET LOCAL lock_timeout = '200ms'"))
            with pytest.raises(OperationalError) as error:
                store(writer, "after")
            assert error.value.orig.sqlstate == "55P03"
        return vector_search(*args, **kwargs)

    monkeypatch.setattr(retrieval, "search_code_chunks", attempt_refresh)
    hits = search_hybrid_code_chunks(
        test_session, "before", _embedding(), repository_url=url
    )
    assert [chunk.chunk_id for chunk, _ in hits] == ["before"]
    test_session.rollback()
    with Session(test_engine) as writer:
        writer.execute(text("SET LOCAL lock_timeout = '1s'"))
        store(writer, "after")
        writer.commit()


def test_hybrid_retrieval_respects_repository_filter(test_session):
    url_a = _unique_url("hybrid-filter-a")
    url_b = _unique_url("hybrid-filter-b")
    vector = _embedding()
    for url, chunk_id in ((url_a, "in-a"), (url_b, "in-b")):
        store_repository_chunks(
            test_session,
            url,
            f"Hybrid {chunk_id}",
            [_chunk(chunk_id, "def filtered_hybrid_lookup(): pass")],
            [vector],
        )
    test_session.commit()

    results = search_hybrid_code_chunks(
        test_session,
        "filtered_hybrid_lookup",
        vector,
        repository_url=url_a,
        top_k=5,
    )
    assert [chunk.chunk_id for chunk, _ in results] == ["in-a"]
