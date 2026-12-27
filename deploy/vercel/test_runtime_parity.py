"""Hosted runtime parity tests. Never point these at an external database."""

import os
import subprocess
import sys
import time
import tomllib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path

import numpy as np
import psycopg
import pytest
from packaging.requirements import Requirement
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from backend.ingestion.embedder import CodeEmbedder
from backend.storage.repository import store_repository_chunks
from deploy.vercel import hosted_ask
from deploy.vercel.download_model import ASSETS, hash_file
from deploy.vercel.setup_auth import apply as apply_auth

URL = "https://github.com/example/ci-runtime-smoke"
SHA = "c" * 40


def _test_url(variable: str, expected_role: str) -> str:
    url = os.getenv(variable)
    if not url:
        pytest.skip(f"{variable} is not set; isolated hosted database required")
    parsed = make_url(url)
    assert parsed.host in {"localhost", "127.0.0.1"}
    assert parsed.database == "atlas_index_test"
    assert parsed.username == expected_role
    return url


@pytest.fixture
def owner_engine() -> Iterator[Engine]:
    engine = create_engine(
        _test_url("ATLAS_TEST_OWNER_URL", "postgres"), poolclass=NullPool
    )
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def preview_engine() -> Iterator[Engine]:
    engine = create_engine(
        _test_url("ATLAS_TEST_PREVIEW_URL", "atlas_preview"), poolclass=NullPool
    )
    try:
        yield engine
    finally:
        engine.dispose()


def test_least_privilege_grants(owner_engine, preview_engine):
    # Effective privileges also check grants inherited via PUBLIC or membership.
    with owner_engine.connect() as conn:
        for table in ("repositories", "code_chunks"):
            assert conn.scalar(
                text("SELECT has_table_privilege('atlas_preview', :table, 'SELECT')"),
                {"table": table},
            )
            for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                assert not conn.scalar(
                    text("SELECT has_table_privilege('atlas_preview', :table, :priv)"),
                    {"table": table, "priv": privilege},
                )
        for table in ("atlas_hosted.ask_quota", "atlas_hosted.index_jobs"):
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                assert not conn.scalar(
                    text("SELECT has_table_privilege('atlas_preview', :table, :priv)"),
                    {"table": table, "priv": privilege},
                )
        assert not conn.scalar(
            text("SELECT has_table_privilege('atlas_indexer','repositories','DELETE')")
        )
        assert not conn.scalar(
            text(
                "SELECT has_table_privilege('atlas_indexer',"
                "'atlas_hosted.ask_quota','UPDATE')"
            )
        )
        assert conn.scalar(
            text(
                "SELECT has_function_privilege("
                "'atlas_preview','atlas_hosted.reserve_ask()','EXECUTE')"
            )
        )
        assert not conn.scalar(
            text(
                "SELECT has_function_privilege("
                "'atlas_indexer','atlas_hosted.reserve_ask()','EXECUTE')"
            )
        )
        for table in ("atlas_auth_data.oauth_states", "atlas_auth_data.sessions"):
            for role in ("atlas_preview", "atlas_indexer"):
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    assert not conn.scalar(
                        text("SELECT has_table_privilege(:role, :table, :priv)"),
                        {"role": role, "table": table, "priv": privilege},
                    )
        for table in (
            "public.repositories",
            "public.code_chunks",
            "atlas_hosted.ask_quota",
            "atlas_hosted.index_jobs",
            "atlas_hosted.search_quota_global",
            "atlas_hosted.search_quota_principal",
        ):
            assert not conn.scalar(
                text("SELECT has_table_privilege('atlas_auth', :table, 'SELECT')"),
                {"table": table},
            )

    # Check actual PostgreSQL errors, not just the ACL metadata.
    for forbidden in (
        "SELECT * FROM atlas_hosted.ask_quota",
        "UPDATE public.repositories SET name = name WHERE false",
        "DELETE FROM public.code_chunks WHERE false",
    ):
        with pytest.raises(DBAPIError) as exc:
            with preview_engine.begin() as conn:
                conn.execute(text(forbidden))
        assert exc.value.orig.sqlstate == "42501"


def _avoid_minute_boundary(engine: Engine) -> None:
    with engine.connect() as conn:
        seconds = float(
            conn.scalar(text("SELECT extract(second FROM clock_timestamp())"))
        )
    # Stop a legitimate clock rollover from making minute assertions flaky.
    if seconds >= 54:
        time.sleep(61 - seconds)


def _reserve_many(count: int) -> list[bool]:
    with ThreadPoolExecutor(max_workers=6) as pool:
        return list(pool.map(lambda _: hosted_ask.reserve_ask(), range(count)))


def test_real_ask_quota_concurrency_and_utc_reset(owner_engine, monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL", _test_url("ATLAS_TEST_PREVIEW_URL", "atlas_preview")
    )
    hosted_ask.quota_engine.cache_clear()
    try:
        _avoid_minute_boundary(owner_engine)
        with owner_engine.begin() as conn:
            # A previous day at both caps must roll over to zero automatically.
            conn.execute(
                text(
                    "UPDATE atlas_hosted.ask_quota SET "
                    "day_bucket = timezone('UTC', clock_timestamp())::date - 1, "
                    "minute_bucket = date_trunc('minute', "
                    "timezone('UTC', clock_timestamp())) - interval '1 day', "
                    "day_count = 20, minute_count = 2"
                )
            )
        assert sum(_reserve_many(8)) == 2
        with owner_engine.connect() as conn:
            assert conn.execute(
                text("SELECT day_count,minute_count FROM atlas_hosted.ask_quota")
            ).one() == (2, 2)

        # A fresh minute with one daily slot remaining permits precisely one
        # reservation even when many serverless callers race.
        _avoid_minute_boundary(owner_engine)
        with owner_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE atlas_hosted.ask_quota SET "
                    "day_bucket = timezone('UTC', clock_timestamp())::date, "
                    "minute_bucket = date_trunc('minute', "
                    "timezone('UTC', clock_timestamp())) - interval '1 minute', "
                    "day_count = 19, minute_count = 2"
                )
            )
        assert sum(_reserve_many(8)) == 1
        assert hosted_ask.reserve_ask() is False
        with owner_engine.connect() as conn:
            assert conn.execute(
                text("SELECT day_count,minute_count FROM atlas_hosted.ask_quota")
            ).one() == (20, 1)
    finally:
        hosted_ask.quota_engine().dispose()
        hosted_ask.quota_engine.cache_clear()


@pytest.fixture
def stage() -> Path:
    path = os.getenv("ATLAS_TEST_STAGE_DIR")
    if not path:
        pytest.skip("ATLAS_TEST_STAGE_DIR is not set")
    stage = Path(path).resolve()
    assert stage.is_dir()
    return stage


def test_stage_dependency_and_model_integrity(stage):
    requirements = [
        line
        for line in (stage / "requirements.txt")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    with (stage / "pyproject.toml").open("rb") as f:
        project = tomllib.load(f)
    assert project["project"]["dependencies"] == requirements
    assert project["tool"]["vercel"]["subscribers"] == [{"entrypoint": "hosted_worker"}]
    for asset, expected_hash in ASSETS.items():
        assert hash_file(stage / "model" / Path(asset).name) == expected_hash
    forbidden = {".git", ".venv", "secrets"}
    for path in stage.rglob("*"):
        for part in path.relative_to(stage).parts:
            assert part not in forbidden and not part.startswith(".env")
            assert not part.startswith("test_")
    if os.getenv("ATLAS_TEST_EXACT_HOSTED") == "true":
        for specifier in requirements:
            req = Requirement(specifier)
            assert version(req.name) in req.specifier
        for local_only in ("torch", "sentence_transformers", "langfuse"):
            assert find_spec(local_only) is None


def _seed_staged_repository(stage, monkeypatch):
    indexer = _test_url("ATLAS_TEST_INDEXER_URL", "atlas_indexer")
    monkeypatch.setenv("ATLAS_ONNX_MODEL_DIR", str(stage / "model"))
    chunk = {
        "chunk_id": "source.py:1-2",
        "file_path": "source.py",
        "name": "atlas_ci_add_one",
        "type": "function",
        "parent_name": None,
        "start_line": 1,
        "end_line": 2,
        "content": "def atlas_ci_add_one(x):\n    return x + 1",
    }
    embedder = CodeEmbedder()
    embeddings = embedder.embed_documents([chunk])
    assert embeddings.shape == (1, 384)
    assert np.allclose(np.linalg.norm(embeddings, axis=1), 1.0, atol=1e-4)
    engine = create_engine(indexer, poolclass=NullPool)
    try:
        with Session(engine, expire_on_commit=False) as session, session.begin():
            repository = store_repository_chunks(
                session, URL, "ci-runtime-smoke", [chunk], embeddings, commit_sha=SHA
            )
            repo_id = str(repository.id)
    finally:
        engine.dispose()
    return repo_id


def _staged_env(stage):
    preview = _test_url("ATLAS_TEST_PREVIEW_URL", "atlas_preview")
    # Exercise the deployed entrypoint (top-level app.py), not the source tree's
    # package import. No local PyTorch fallback or real provider API call.
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("GROQ_API_KEY", None)
    env.update(
        {
            "DATABASE_URL": preview,
            "ATLAS_ONNX_MODEL_DIR": str(stage / "model"),
            "ATLAS_AUTH_MODE": "basic",
            "ATLAS_PREVIEW_PASSWORD": "ci-smoke-only",
            "ATLAS_HOSTED_ASK_ENABLED": "false",
            "ATLAS_HOSTED_INDEX_ENABLED": "false",
            "LANGFUSE_TRACING_ENABLED": "false",
            "PYTHONNOUSERSITE": "1",
        }
    )
    return env


def test_staged_app_real_onnx_read_only_search(stage, monkeypatch):
    repo_id = _seed_staged_repository(stage, monkeypatch)
    env = _staged_env(stage)
    smoke = """
import sys
from app import app
from fastapi.testclient import TestClient

repo_id = sys.argv[1]
with TestClient(app) as client:
    auth = ("atlas", "ci-smoke-only")
    assert client.get("/health").status_code == 401
    assert client.get("/health", auth=auth).json() == {"status": "ok"}
    response = client.post(
        f"/repositories/{repo_id}/search",
        auth=auth,
        headers={"Origin": "https://code-atlas-sage.vercel.app"},
        json={"query": "atlas_ci_add_one", "top_k": 1},
    )
    assert response.status_code == 200, response.text
    hits = response.json()
    assert len(hits) == 1 and hits[0]["name"] == "atlas_ci_add_one"
    assert hits[0]["source_url"] == (
        f"https://github.com/example/ci-runtime-smoke/blob/{sys.argv[2]}"
        "/source.py#L1-L2"
    )
"""
    subprocess.run(
        [sys.executable, "-c", smoke, repo_id, SHA],
        cwd=stage,
        env=env,
        timeout=90,
        check=True,
    )


def test_staged_github_session_viewer_search_quota_and_logout(
    stage, monkeypatch, owner_engine
):
    """Cross the real session/authorization/quota/storage boundaries offline."""
    repo_id = _seed_staged_repository(stage, monkeypatch)
    env = _staged_env(stage)
    env.update(
        {
            "ATLAS_AUTH_MODE": "github",
            "ATLAS_AUTH_SESSION_EPOCH": "0123456789abcdef0123456789abcdef",
            "ATLAS_AUTH_DATABASE_URL": _test_url(
                "ATLAS_TEST_AUTH_DATABASE_URL", "atlas_auth"
            ),
            "ATLAS_GITHUB_CLIENT_ID": "ci-client-fixture",
            "ATLAS_GITHUB_CLIENT_SECRET": "ci-secret-fixture",
            "ATLAS_GITHUB_CALLBACK_URL": "https://atlas.example.test/auth/callback",
            "ATLAS_GITHUB_ADMIN_IDS": "13579",
            "ATLAS_GITHUB_VIEWER_IDS": "24680",
            "ATLAS_HOSTED_ASK_ENABLED": "true",
            "GROQ_API_KEY": "ci-groq-fixture",
            "ATLAS_HOSTED_INDEX_ENABLED": "true",
            "ATLAS_INGEST_DATABASE_URL": _test_url(
                "ATLAS_TEST_INDEXER_URL", "atlas_indexer"
            ),
        }
    )

    def reset_quota():
        # owner_engine already requires the dedicated loopback atlas_index_test DB.
        with owner_engine.begin() as conn:
            conn.execute(text("DELETE FROM atlas_hosted.search_quota_principal"))
            conn.execute(
                text(
                    "UPDATE atlas_hosted.search_quota_global SET "
                    "day_bucket = timezone('UTC', clock_timestamp())::date, "
                    "minute_bucket = date_trunc('minute', "
                    "timezone('UTC', clock_timestamp())), "
                    "day_count = 0, minute_count = 0 WHERE singleton"
                )
            )

    smoke = """
import sys
from unittest.mock import patch
import app as hosted
import hosted_ask
import hosted_auth
import hosted_session_store as sessions
from fastapi.testclient import TestClient

origin = "https://atlas.example.test"
repo_path = f"/repositories/{sys.argv[1]}"
origin_header = {"Origin": origin}
payload = {
    "query": "atlas_ci_add_one",
    "top_k": 1,
    "user_id": "77e6bd39-9d47-4edc-a0f7-813ca86b001b",
    "session_id": "a5f1fa40-39ab-4d2a-b698-2a6876a42f8b",
}
# The identity is a test fixture from the allowlist; the opaque session is real.
# No GitHub code exchange, Groq request or Vercel Queue provider call is permitted.
token = sessions.create_session(24680)
try:
    with (
        patch.object(hosted_auth, "exchange_verified_code") as exchange,
        patch.object(hosted_ask, "ChatGroq") as groq,
        patch.object(hosted, "enqueue_job") as enqueue,
        patch.object(hosted, "publish_job") as publish,
        TestClient(hosted.app, base_url=origin, follow_redirects=False) as client,
    ):
        for external in (exchange, groq, enqueue, publish):
            external.side_effect = AssertionError("Unexpected hosted provider call")
        assert client.get("/health", auth=("atlas", "ci-smoke-only")).status_code == 401
        assert client.get("/health").status_code == 401
        client.cookies.set(hosted_auth.SESSION_COOKIE, token)
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/auth/me").json() == {"role": "viewer", "session": True}
        assert client.get("/capabilities").json() == {
            "ask_enabled": False, "indexing_enabled": False
        }
        search = repo_path + "/search"
        assert client.post(search, json=payload).status_code == 403
        assert client.post(
            search, json=payload, headers={"Origin": "https://other.example.test"}
        ).status_code == 403
        assert client.post(
            search, content="not-json", headers=origin_header
        ).status_code == 415
        assert client.post(
            repo_path + "/ask", json={"question": "atlas_ci_add_one"},
            headers=origin_header,
        ).status_code == 403
        assert client.post(
            "/hosted-index/jobs", json={
                "repository_url": "https://github.com/example/ci-runtime-smoke",
                "mode": "refresh",
            }, headers=origin_header,
        ).status_code == 403
        response = client.post(search, json=payload, headers=origin_header)
        assert response.status_code == 200, response.text
        hits = response.json()
        assert len(hits) == 1 and hits[0]["name"] == "atlas_ci_add_one"
        assert hits[0]["source_url"] == (
            f"https://github.com/example/ci-runtime-smoke/blob/{sys.argv[2]}"
            "/source.py#L1-L2"
        )
        assert client.post("/auth/logout", json={}).status_code == 403
        assert sessions.get_session_account(token) == 24680
        logout = client.post("/auth/logout", json={}, headers=origin_header)
        assert logout.status_code == 204
        assert "__Host-atlas_session=" in logout.headers["set-cookie"]
        assert sessions.get_session_account(token) is None
        # Replay the old cookie even if a client ignored the deletion header.
        client.cookies.set(hosted_auth.SESSION_COOKIE, token)
        assert client.get("/health").status_code == 401
        replay = client.post(search, json=payload, headers=origin_header)
        assert replay.status_code == 401
        for external in (exchange, groq, enqueue, publish):
            external.assert_not_called()
finally:
    sessions.revoke_session(token)
"""
    reset_quota()
    try:
        subprocess.run(
            [sys.executable, "-c", smoke, repo_id, SHA],
            cwd=stage,
            env=env,
            timeout=90,
            check=True,
        )
        with owner_engine.connect() as conn:
            assert conn.execute(
                text(
                    "SELECT principal_id,day_count,minute_count "
                    "FROM atlas_hosted.search_quota_principal"
                )
            ).all() == [(24680, 1, 1)]
            assert conn.execute(
                text(
                    "SELECT day_count,minute_count "
                    "FROM atlas_hosted.search_quota_global WHERE singleton"
                )
            ).one() == (1, 1)
    finally:
        reset_quota()


def test_owner_auth_upgrade_preserves_phase2_data_and_is_idempotent():
    """Test the real owner-run helper on the disposable Phase 2 fixture first.

    This test intentionally leaves the newly created test-only auth role and
    schema for the subsequent hosted CI suite. No real Neon CLI is involved.
    """
    if os.getenv("ATLAS_TEST_PHASE2_UPGRADE") != "true":
        pytest.skip("Run once before auth provisioning in a disposable hosted DB")

    # Never call the owner helper elsewhere, even if another owner DSN is set.
    dsn = (
        make_url(_test_url("ATLAS_TEST_OWNER_URL", "postgres"))
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )
    repo_id = "b2ed941e-bc2e-4159-8432-463bceb392f5"
    chunk_id = "e55bab22-be9a-4be9-960b-914a82aa637c"
    job_id = "b52f7780-5bb6-4ae8-a319-51852c13f987"
    repo_url = "https://github.com/example/phase2-upgrade-fixture"
    token_hash = b"x" * 32
    state_hash = b"s" * 32
    browser_hash = b"b" * 32

    def phase2_snapshot(conn):
        return (
            conn.execute(
                "SELECT * FROM public.repositories WHERE id=%s", (repo_id,)
            ).fetchone(),
            conn.execute(
                "SELECT * FROM public.code_chunks WHERE id=%s", (chunk_id,)
            ).fetchone(),
            conn.execute(
                "SELECT * FROM atlas_hosted.index_jobs WHERE id=%s", (job_id,)
            ).fetchone(),
            conn.execute(
                "SELECT * FROM atlas_hosted.ask_quota WHERE singleton"
            ).fetchone(),
        )

    def phase3_snapshot(conn):
        return (
            conn.execute(
                "SELECT * FROM atlas_hosted.search_quota_global WHERE singleton"
            ).fetchone(),
            conn.execute(
                "SELECT * FROM atlas_hosted.search_quota_principal"
                " WHERE principal_id=97531"
            ).fetchone(),
            conn.execute(
                "SELECT * FROM atlas_auth_data.login_quota WHERE singleton"
            ).fetchone(),
            conn.execute(
                "SELECT * FROM atlas_auth_data.sessions WHERE token_hash=%s",
                (token_hash,),
            ).fetchone(),
            conn.execute(
                "SELECT * FROM atlas_auth_data.oauth_states WHERE state_hash=%s",
                (state_hash,),
            ).fetchone(),
        )

    def role_metadata(conn):
        # Compare a digest of the temporary PostgreSQL password verifier, never
        # print the password or its verifier itself.
        return conn.execute(
            "SELECT oid, rolcanlogin, rolinherit, rolcreatedb, rolcreaterole, "
            "rolsuper, rolreplication, rolbypassrls, rolconnlimit, "
            "md5(rolpassword) FROM pg_catalog.pg_authid WHERE rolname='atlas_auth'"
        ).fetchone()

    class RollbackInvalidFixture(Exception):
        pass

    with psycopg.connect(dsn) as conn:
        assert role_metadata(conn) is None, "A fresh Phase 2 fixture is required"
        assert conn.execute(
            "SELECT to_regclass('atlas_hosted.search_quota_global'), "
            "to_regnamespace('atlas_auth_data')"
        ).fetchone() == (None, None)
        original_ask = conn.execute(
            "SELECT day_bucket,minute_bucket,day_count,minute_count "
            "FROM atlas_hosted.ask_quota WHERE singleton"
        ).fetchone()
        conn.execute(
            "INSERT INTO public.repositories(id,name,url,commit_sha) VALUES "
            "(%s,'phase2-upgrade-fixture',%s,%s)",
            (repo_id, repo_url, SHA),
        )
        conn.execute(
            "INSERT INTO public.code_chunks("
            "id,repository_id,chunk_id,file_path,name,chunk_type,start_line,end_line,"
            "content,embedding) VALUES (%s,%s,'source.py:1-2','source.py','add_one',"
            "'function',1,2,'def add_one(x): return x+1',%s::vector)",
            (chunk_id, repo_id, "[" + ",".join(["1"] + ["0"] * 383) + "]"),
        )
        conn.execute(
            "INSERT INTO atlas_hosted.index_jobs("
            "id,repository_url,mode,status,created_at,updated_at,repository_id,"
            "commit_sha,files_indexed,chunks_indexed) VALUES "
            "(%s,%s,'add','succeeded',TIMESTAMPTZ '1970-01-01 00:00:00+00',"
            "TIMESTAMPTZ '1970-01-01 00:00:00+00',%s,%s,1,1)",
            (job_id, repo_url, repo_id, SHA),
        )
        conn.execute(
            "UPDATE atlas_hosted.ask_quota SET day_bucket=DATE '1970-01-02', "
            "minute_bucket=TIMESTAMP '1970-01-02 00:00:00', day_count=12, "
            "minute_count=1 WHERE singleton"
        )
        before = phase2_snapshot(conn)
    try:
        # Create an intentionally invalid role only inside the outer transaction.
        # The helper's failed nested transaction must roll back its new objects,
        # and must neither alter nor replace the invalid existing role.
        with psycopg.connect(dsn, autocommit=True) as conn:
            with pytest.raises(RollbackInvalidFixture):
                with conn.transaction():
                    conn.execute("CREATE ROLE atlas_auth LOGIN CREATEDB")
                    invalid_role = role_metadata(conn)
                    with pytest.raises(
                        psycopg.Error, match="dedicated, unprivileged login"
                    ):
                        with conn.transaction():
                            apply_auth(conn)
                    assert role_metadata(conn) == invalid_role
                    assert conn.execute(
                        "SELECT to_regclass('atlas_hosted.search_quota_global'), "
                        "to_regprocedure('atlas_hosted.reserve_search(bigint)'), "
                        "to_regnamespace('atlas_auth_data')"
                    ).fetchone() == (None, None, None)
                    assert phase2_snapshot(conn) == before
                    raise RollbackInvalidFixture
            assert role_metadata(conn) is None

        # The normal owner workflow creates its narrow role and all new tables.
        with psycopg.connect(dsn) as conn:
            apply_auth(conn)
        with psycopg.connect(dsn) as conn:
            assert phase2_snapshot(conn) == before
            first_role = role_metadata(conn)
            assert first_role is not None and first_role[-1]
            assert first_role[1:-1] == (
                True,
                False,
                False,
                False,
                False,
                False,
                False,
                5,
            )
            assert conn.execute(
                "SELECT data_type,is_nullable FROM information_schema.columns "
                "WHERE table_schema='atlas_auth_data' AND table_name='sessions' "
                "AND column_name='epoch_hash'"
            ).fetchone() == ("bytea", "YES")
            assert conn.execute(
                "SELECT has_table_privilege('atlas_auth', "
                "'atlas_auth_data.sessions', 'SELECT'), "
                "has_table_privilege('atlas_auth', "
                "'atlas_auth_data.sessions', 'INSERT'), "
                "has_table_privilege('atlas_auth', "
                "'atlas_auth_data.sessions', 'DELETE'), "
                "has_table_privilege('atlas_auth', "
                "'atlas_auth_data.sessions', 'UPDATE')"
            ).fetchone() == (True, True, True, False)
            # Populate the new Phase 3 counters/rows as well, to prove a second
            # apply preserves existing state instead of resetting its quotas.
            conn.execute(
                "UPDATE atlas_hosted.search_quota_global SET "
                "day_bucket=DATE '1970-01-02', "
                "minute_bucket=TIMESTAMP '1970-01-02 00:00:00', "
                "day_count=3, minute_count=1 WHERE singleton"
            )
            conn.execute(
                "INSERT INTO atlas_hosted.search_quota_principal VALUES "
                "(97531,DATE '1970-01-02',TIMESTAMP '1970-01-02 00:00:00',3,1)"
            )
            conn.execute(
                "UPDATE atlas_auth_data.login_quota SET "
                "hour_bucket=TIMESTAMP '1970-01-02 00:00:00', "
                "minute_bucket=TIMESTAMP '1970-01-02 00:00:00', "
                "hour_count=4, minute_count=1 WHERE singleton"
            )
            conn.execute(
                "INSERT INTO atlas_auth_data.sessions "
                "(token_hash,account_id,expires_at) VALUES "
                "(%s,97531,TIMESTAMPTZ '1970-01-02 00:00:00+00')",
                (token_hash,),
            )
            conn.execute(
                "INSERT INTO atlas_auth_data.oauth_states VALUES "
                "(%s,%s,%s,TIMESTAMPTZ '1970-01-02 00:00:00+00')",
                (state_hash, browser_hash, "z" * 43),
            )
            assert conn.execute(
                "SELECT epoch_hash FROM atlas_auth_data.sessions WHERE token_hash=%s",
                (token_hash,),
            ).fetchone() == (None,)
            phase3_before = phase3_snapshot(conn)
        with psycopg.connect(dsn) as conn:
            apply_auth(conn)
        with psycopg.connect(dsn) as conn:
            assert role_metadata(conn) == first_role
            assert phase2_snapshot(conn) == before
            assert phase3_snapshot(conn) == phase3_before
    finally:
        # Remove only the synthetic rows created above. Keep the helper's
        # generated role intact for the CI password fixture and following tests.
        with psycopg.connect(dsn) as conn:
            conn.execute("DELETE FROM atlas_hosted.index_jobs WHERE id=%s", (job_id,))
            conn.execute("DELETE FROM public.repositories WHERE id=%s", (repo_id,))
            conn.execute(
                "UPDATE atlas_hosted.ask_quota SET day_bucket=%s,minute_bucket=%s,"
                "day_count=%s,minute_count=%s WHERE singleton",
                original_ask,
            )
            if conn.execute(
                "SELECT to_regclass('atlas_hosted.search_quota_global')"
            ).fetchone()[0]:
                conn.execute(
                    "DELETE FROM atlas_hosted.search_quota_principal "
                    "WHERE principal_id=97531"
                )
                conn.execute(
                    "UPDATE atlas_hosted.search_quota_global SET "
                    "day_count=0,minute_count=0 WHERE singleton"
                )
            if conn.execute("SELECT to_regnamespace('atlas_auth_data')").fetchone()[0]:
                conn.execute(
                    "DELETE FROM atlas_auth_data.sessions WHERE token_hash=%s",
                    (token_hash,),
                )
                conn.execute(
                    "DELETE FROM atlas_auth_data.oauth_states WHERE state_hash=%s",
                    (state_hash,),
                )
                conn.execute(
                    "UPDATE atlas_auth_data.login_quota SET "
                    "hour_count=0,minute_count=0 WHERE singleton"
                )
