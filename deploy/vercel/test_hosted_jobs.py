"""Hosted indexing lifecycle; integration test requires isolated loopback Postgres."""

import importlib
import os
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from backend.ingestion.hosted_pipeline import PreparedHostedIndex
from backend.search import search_repository
from backend.storage.models import CodeChunk, Repository
from deploy.vercel import hosted_jobs

URL = "https://github.com/example/test-repo"
SHA = "a" * 40


def prepared(url=URL, sha=SHA, duplicate=False):
    chunk = {
        "chunk_id": "source.py:1-2",
        "file_path": "source.py",
        "name": "add_one",
        "type": "function",
        "parent_name": None,
        "start_line": 1,
        "end_line": 2,
        "content": "def add_one(x): return x+1",
    }
    vector = np.zeros(384, dtype=np.float32)
    vector[0] = 1
    chunks = [chunk, chunk] if duplicate else [chunk]
    return PreparedHostedIndex(url, sha, chunks, np.array([vector] * len(chunks)))


def test_hosted_job_api_authentication_and_queue_handoff(monkeypatch):
    monkeypatch.setenv("ATLAS_HOSTED_INDEX_ENABLED", "true")
    monkeypatch.setenv("ATLAS_INGEST_DATABASE_URL", "postgresql://unused")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://unused")
    monkeypatch.setenv("ATLAS_AUTH_MODE", "basic")
    monkeypatch.setenv("ATLAS_PREVIEW_PASSWORD", "test-only")
    monkeypatch.setenv("ATLAS_ONNX_MODEL_DIR", "unused")
    mod = importlib.import_module("deploy.vercel.app")
    job_id = uuid4()
    create = Mock(return_value=job_id)
    publish = AsyncMock()
    result = {"id": job_id, "status": "queued", "repository_url": URL, "mode": "add"}
    monkeypatch.setattr(mod, "enqueue_job", create)
    monkeypatch.setattr(mod, "publish_job", publish)
    monkeypatch.setattr(mod, "get_job", lambda _: result)
    with TestClient(mod.app) as client:
        body = {"repository_url": URL, "mode": "add"}
        auth = ("atlas", "test-only")
        assert client.post("/hosted-index/jobs", json=body).status_code == 401
        assert (
            client.post(
                "/hosted-index/jobs",
                json=body,
                auth=auth,
                headers={"Origin": "https://other.example"},
            ).status_code
            == 403
        )
        create.assert_not_called()
        response = client.post("/hosted-index/jobs", json=body, auth=auth)
        assert response.status_code == 202 and response.json()["status"] == "queued"
        publish.assert_awaited_once_with(job_id)
        assert client.get(f"/hosted-index/jobs/{job_id}", auth=auth).status_code == 200
        assert client.delete(f"/repositories/{job_id}", auth=auth).status_code == 403


def test_worker_duplicate_message_no_double_processing(monkeypatch):
    claim = Mock(return_value=None)
    prepare = Mock()
    monkeypatch.setattr(hosted_jobs, "claim_job", claim)
    monkeypatch.setattr(hosted_jobs, "prepare_hosted_index", prepare)
    hosted_jobs.process_job(uuid4())
    prepare.assert_not_called()


def test_real_loopback_job_and_snapshot_atomicity(monkeypatch):
    dsn = os.getenv("ATLAS_TEST_INDEXER_URL")
    if not dsn:
        pytest.skip("Isolated local PostgreSQL indexing test not configured.")
    url = make_url(dsn)
    assert url.host in {"127.0.0.1", "localhost"} and url.database == "atlas_index_test"
    monkeypatch.setenv("ATLAS_INGEST_DATABASE_URL", dsn)
    hosted_jobs.index_engine.cache_clear()
    factory = hosted_jobs._sessions()
    try:
        first = hosted_jobs.enqueue_job(URL, "add")
        with pytest.raises(hosted_jobs.JobRejected, match="running"):
            hosted_jobs.enqueue_job("https://github.com/example/another", "add")
        token = uuid4()
        assert hosted_jobs.claim_job(first, token)
        assert hosted_jobs.claim_job(first, uuid4()) is None
        assert hosted_jobs.finish_job(first, token, prepared())
        done = hosted_jobs.get_job(first)
        assert done["status"] == "succeeded" and done["commit_sha"] == SHA
        assert not hosted_jobs.finish_job(first, token, prepared())
        with factory() as session:
            assert session.scalar(select(func.count(CodeChunk.id))) == 1
            assert session.scalar(select(Repository.commit_sha)) == SHA
        embedder = Mock()
        embedder.embed_query.return_value = prepared().embeddings[0]
        hits = search_repository(URL, "add_one", factory, embedder=embedder, top_k=1)
        assert hits[0].source_url == f"{URL}/blob/{SHA}/source.py#L1-L2"
        refresh = hosted_jobs.enqueue_job(URL, "refresh")
        token2 = uuid4()
        assert hosted_jobs.claim_job(refresh, token2)
        # Duplicate chunk ID forces rollback after old chunks are deleted.
        with pytest.raises(IntegrityError):
            hosted_jobs.finish_job(
                refresh, token2, prepared(sha="b" * 40, duplicate=True)
            )
        with factory() as session:
            assert session.scalar(select(func.count(CodeChunk.id))) == 1
            assert session.scalar(select(Repository.commit_sha)) == SHA
        hosted_jobs.fail_running_job(refresh, token2, "test rollback")
        assert hosted_jobs.get_job(refresh)["status"] == "failed"
        third = hosted_jobs.enqueue_job(URL, "refresh")
        hosted_jobs.fail_queued_job(third)
        with pytest.raises(hosted_jobs.JobRejected, match="quota"):
            hosted_jobs.enqueue_job(URL, "refresh")
    finally:
        hosted_jobs.index_engine().dispose()
        hosted_jobs.index_engine.cache_clear()


def test_real_embedded_queue_dispatch(monkeypatch):
    import asyncio

    from vercel.queue.embedded import embedded_queue_service

    from deploy.vercel import hosted_worker

    job_id = uuid4()
    processed = []
    monkeypatch.setattr(hosted_worker, "run_worker", processed.append)

    async def exercise():
        async with embedded_queue_service() as service:
            monkeypatch.setattr(
                hosted_worker,
                "QueueClient",
                lambda **kwargs: service.get_async_client(),
            )
            await hosted_worker.publish_job(job_id)
            async with asyncio.timeout(5):
                while not processed:
                    await asyncio.sleep(0.01)
        assert processed == [job_id]

    asyncio.run(exercise())
