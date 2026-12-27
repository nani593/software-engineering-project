"""Persist bounded hosted indexing jobs and atomically replace snapshots."""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from uuid import UUID, uuid4

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.pool import NullPool

from backend.ingestion.embedder import CodeEmbedder
from backend.ingestion.github_loader import normalize_repository_url
from backend.ingestion.hosted_archive import HostedArchiveError
from backend.ingestion.hosted_pipeline import PreparedHostedIndex, prepare_hosted_index
from backend.storage.database import create_session_factory
from backend.storage.models import Repository
from backend.storage.repository import store_repository_chunks

logger = logging.getLogger(__name__)
MAX_REPOSITORIES = 5
MAX_JOBS_PER_DAY = 3
JOB_STALE_MINUTES = 6
_LOCK = 818274451


class JobRejected(ValueError):
    pass


def indexing_enabled() -> bool:
    return os.getenv("ATLAS_HOSTED_INDEX_ENABLED", "").lower() == "true" and bool(
        os.getenv("ATLAS_INGEST_DATABASE_URL", "").strip()
    )


@lru_cache(maxsize=1)
def index_engine():
    dsn = os.environ.get("ATLAS_INGEST_DATABASE_URL", "").strip()
    if dsn.startswith("postgresql://"):
        dsn = dsn.replace("postgresql://", "postgresql+psycopg://", 1)
    if not dsn.startswith("postgresql+psycopg://"):
        raise RuntimeError("Indexing database not configured.")
    return create_engine(dsn, poolclass=NullPool, connect_args={"connect_timeout": 10})


def _sessions():
    return create_session_factory(index_engine())


_EXPIRE = """UPDATE atlas_hosted.index_jobs SET status='failed',
    error='Indexing job expired. You may retry.', updated_at=now()
    WHERE status IN ('queued','running')
    AND updated_at < now() - interval '6 minutes'"""


def enqueue_job(repository_url: str, mode: str) -> UUID:
    url = normalize_repository_url(repository_url)
    if mode not in {"add", "refresh"}:
        raise JobRejected("Unsupported indexing operation.")
    if len(url) > 500 or len(url.rsplit("/", 1)[1]) > 255:
        raise JobRejected("Repository name is too long.")
    job_id = uuid4()
    with _sessions().begin() as session:
        # Across function instances, serialize admission and quota checks.
        session.execute(text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": _LOCK})
        session.execute(text(_EXPIRE))
        active = session.scalar(
            text(
                "SELECT count(*) FROM atlas_hosted.index_jobs "
                "WHERE status IN ('queued','running')"
            )
        )
        if active:
            raise JobRejected("Another repository indexing job is running.")
        daily = session.scalar(
            text(
                "SELECT count(*) FROM atlas_hosted.index_jobs "
                "WHERE created_at >= date_trunc('day', "
                "timezone('UTC',now())) AT TIME ZONE 'UTC'"
            )
        )
        if daily >= MAX_JOBS_PER_DAY:
            raise JobRejected("Daily indexing quota reached (3 jobs per UTC day).")
        existing = session.scalar(select(Repository.id).where(Repository.url == url))
        if mode == "add" and existing is not None:
            raise JobRejected("Repository already indexed. Use refresh.")
        if mode == "refresh" and existing is None:
            raise JobRejected("Repository not found. Add it first.")
        if (
            existing is None
            and session.scalar(select(func.count(Repository.id))) >= MAX_REPOSITORIES
        ):
            raise JobRejected("Hosted repository limit reached (5 repositories).")
        session.execute(
            text(
                "INSERT INTO "
                "atlas_hosted.index_jobs(id,repository_url,mode,status) "
                "VALUES (:id,:url,:mode,'queued')"
            ),
            {"id": job_id, "url": url, "mode": mode},
        )
    return job_id


def get_job(job_id: UUID) -> dict | None:
    with _sessions()() as session:
        row = (
            session.execute(
                text(
                    "SELECT id, repository_url, mode, status, "
                    "updated_at, repository_id, commit_sha, "
                    "files_indexed, chunks_indexed, error, "
                    "(updated_at < now() - interval '6 minutes') "
                    "AS expired FROM atlas_hosted.index_jobs WHERE "
                    "id=:id"
                ),
                {"id": job_id},
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        result = dict(row)
    expired = result.pop("expired")
    if expired and result["status"] in {"queued", "running"}:
        result["status"] = "failed"
        result["error"] = "Indexing job expired. You may retry."
    return result


def fail_queued_job(job_id: UUID) -> None:
    with _sessions().begin() as session:
        session.execute(
            text(
                "UPDATE atlas_hosted.index_jobs SET "
                "status='failed',error='Queue unavailable. Retry "
                "later.',updated_at=now() WHERE id=:id AND "
                "status='queued'"
            ),
            {"id": job_id},
        )


def claim_job(job_id: UUID, token: UUID) -> dict | None:
    with _sessions().begin() as session:
        row = (
            session.execute(
                text(
                    "UPDATE atlas_hosted.index_jobs SET "
                    "status='running',run_token=:token,updated_at=now() "
                    "WHERE id=:id AND status='queued' AND "
                    "updated_at >= now() - interval '6 minutes' "
                    "RETURNING repository_url,mode"
                ),
                {"token": token, "id": job_id},
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row is not None else None


def fail_running_job(job_id: UUID, token: UUID, message: str):
    with _sessions().begin() as session:
        session.execute(
            text(
                "UPDATE atlas_hosted.index_jobs SET "
                "status='failed',error=:error,updated_at=now() "
                "WHERE id=:id AND status='running' AND "
                "run_token=:token"
            ),
            dict(id=job_id, token=token, error=message[:240]),
        )


def finish_job(job_id: UUID, token: UUID, prepared: PreparedHostedIndex) -> bool:
    # Job state and the replacement snapshot commit in one transaction. A stale
    # worker cannot overwrite a newer snapshot even if it finishes very late.
    with _sessions().begin() as session:
        session.execute(text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": _LOCK})
        row = (
            session.execute(
                text(
                    "SELECT mode,repository_url FROM "
                    "atlas_hosted.index_jobs WHERE id=:id AND "
                    "status='running' AND run_token=:token AND "
                    "updated_at >= now() - interval '6 minutes' "
                    "FOR UPDATE"
                ),
                {"id": job_id, "token": token},
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return False
        if prepared.repository_url != row["repository_url"]:
            raise JobRejected("Repository identity changed during indexing.")
        existing = session.scalar(
            select(Repository.id).where(Repository.url == prepared.repository_url)
        )
        if (row["mode"] == "add" and existing is not None) or (
            row["mode"] == "refresh" and existing is None
        ):
            raise JobRejected("Repository changed while the job was running.")
        if (
            existing is None
            and session.scalar(select(func.count(Repository.id))) >= MAX_REPOSITORIES
        ):
            raise JobRejected("Hosted repository limit reached.")
        repo = store_repository_chunks(
            session,
            prepared.repository_url,
            prepared.repository_url.rsplit("/", 1)[1],
            prepared.chunks,
            prepared.embeddings,
            commit_sha=prepared.commit_sha,
        )
        session.execute(
            text(
                "UPDATE atlas_hosted.index_jobs SET "
                "status='succeeded', repository_id=:repo_id, commit_sha=:sha, "
                "files_indexed=:files, chunks_indexed=:chunks, updated_at=now() "
                "WHERE id=:id AND run_token=:token"
            ),
            dict(
                repo_id=repo.id,
                sha=prepared.commit_sha,
                files=len({c["file_path"] for c in prepared.chunks}),
                chunks=len(prepared.chunks),
                id=job_id,
                token=token,
            ),
        )
        return True


def process_job(job_id: UUID, *, embedder_factory=CodeEmbedder) -> None:
    token = uuid4()
    claimed = claim_job(job_id, token)
    if claimed is None:
        return  # idempotent redelivery or already terminal
    try:
        prepared = prepare_hosted_index(
            claimed["repository_url"], embedder=embedder_factory()
        )
        finish_job(job_id, token, prepared)
    except (HostedArchiveError, JobRejected) as exc:
        fail_running_job(job_id, token, str(exc))
    except Exception as exc:
        logger.error("Indexing job %s failed (%s)", job_id, type(exc).__name__)
        fail_running_job(
            job_id, token, "Indexing failed. Existing repository snapshot was retained."
        )
