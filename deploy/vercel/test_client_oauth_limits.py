"""Real disposable PostgreSQL tests for owner-run client admission."""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from sqlalchemy.engine import make_url

from deploy.vercel.setup_client_oauth_limits import apply


@pytest.fixture
def quota_db():
    owner_dsn = os.getenv("ATLAS_TEST_OWNER_URL")
    scoped_dsn = os.getenv("ATLAS_TEST_AUTH_DATABASE_URL")
    if not owner_dsn or not scoped_dsn:
        pytest.skip("Requires disposable PostgreSQL CI fixture.")
    owner, scoped = make_url(owner_dsn), make_url(scoped_dsn)
    if (
        owner.host not in {"localhost", "127.0.0.1"}
        or scoped.host != owner.host
        or scoped.port != owner.port
        or owner.database != "atlas_index_test"
        or scoped.database != owner.database
        or owner.username != "postgres"
        or scoped.username != "atlas_auth"
    ):
        pytest.fail("Refusing to use a non-disposable database.")
    owner_dsn = owner_dsn.replace("postgresql+psycopg://", "postgresql://", 1)
    scoped_dsn = scoped_dsn.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(owner_dsn) as conn:
        legacy_before = conn.execute(
            "SELECT * FROM atlas_auth_data.login_quota"
        ).fetchone()
        apply(conn)
        apply(conn)
        assert (
            conn.execute("SELECT * FROM atlas_auth_data.login_quota").fetchone()
            == legacy_before
        )
        conn.execute("DELETE FROM atlas_auth_data.oauth_admission_clients")
        conn.execute(
            "UPDATE atlas_auth_data.oauth_admission_global "
            "SET hour_count=0, minute_count=0"
        )
    # Fixed-window tests need to stay within a minute even on a busy runner.
    # Wait only when the real UTC clock is close to the next boundary.
    seconds = time.time() % 60
    if seconds > 55:
        time.sleep(61 - seconds)
    yield owner_dsn, scoped_dsn
    with psycopg.connect(owner_dsn) as conn:
        conn.execute("DELETE FROM atlas_auth_data.oauth_admission_clients")
        conn.execute(
            "UPDATE atlas_auth_data.oauth_admission_global "
            "SET hour_count=0, minute_count=0"
        )


def reserve(conn, key, purpose="signin"):
    return conn.execute(
        "SELECT atlas_auth_data.reserve_client_oauth(%s,%s)", (purpose, key)
    ).fetchone()[0]


def test_per_client_denial_does_not_exhaust_others(quota_db):
    owner, scoped = quota_db
    with psycopg.connect(scoped) as conn:
        assert [reserve(conn, b"a" * 32) for _ in range(5)] == [True] * 5
        assert reserve(conn, b"a" * 32) is False
        assert reserve(conn, b"b" * 32) is True
        assert reserve(conn, b"a" * 32, "access_request") is True
    with psycopg.connect(owner) as conn:
        assert conn.execute(
            "SELECT hour_count FROM atlas_auth_data.oauth_admission_global "
            "WHERE purpose='signin'"
        ).fetchone() == (6,)


def test_global_cap_and_scoped_grants(quota_db):
    owner, scoped = quota_db
    with psycopg.connect(owner) as conn:
        conn.execute(
            "UPDATE atlas_auth_data.oauth_admission_global "
            "SET hour_bucket=date_trunc('hour',timezone('UTC',clock_timestamp())), "
            "minute_bucket=date_trunc('minute',timezone('UTC',clock_timestamp())), "
            "hour_count=239, minute_count=0 WHERE purpose='signin'"
        )
    with psycopg.connect(scoped) as conn:
        assert reserve(conn, b"a" * 32) is True
        assert reserve(conn, b"b" * 32) is False
        assert reserve(conn, b"b" * 32, "access_request") is True
    with (
        psycopg.connect(scoped) as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute("SELECT * FROM atlas_auth_data.oauth_admission_clients")


def test_concurrent_same_client_is_bounded(quota_db):
    _, scoped = quota_db

    def attempt(_):
        with psycopg.connect(scoped) as conn:
            return reserve(conn, b"c" * 32)

    # atlas_auth intentionally has CONNECTION LIMIT 5. Keep parallel admission
    # below that ceiling so we test the quota, not connection rejection.
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(attempt, range(12)))
    # Each transaction is serialized on the purpose singleton.
    assert sum(results) == 5


def test_hour_rollover_releases_client_and_cleans_old_rows(quota_db):
    owner, scoped = quota_db
    with psycopg.connect(owner) as conn:
        conn.execute(
            "INSERT INTO atlas_auth_data.oauth_admission_clients "
            "VALUES ('signin', %s, TIMESTAMP '1970-01-01', "
            "TIMESTAMP '1970-01-01', 20, 5)",
            (b"a" * 32,),
        )
        conn.execute(
            "INSERT INTO atlas_auth_data.oauth_admission_clients "
            "VALUES ('signin', %s, TIMESTAMP '1970-01-01', "
            "TIMESTAMP '1970-01-01', 20, 5)",
            (b"z" * 32,),
        )
    with psycopg.connect(scoped) as conn:
        assert reserve(conn, b"a" * 32) is True
    with psycopg.connect(owner) as conn:
        assert conn.execute(
            "SELECT count(*) FROM atlas_auth_data.oauth_admission_clients "
            "WHERE purpose='signin'"
        ).fetchone() == (1,)


def test_owner_client_admission_additive_upgrade():
    if os.getenv("ATLAS_TEST_CLIENT_LIMITS_UPGRADE") != "true":
        pytest.skip("Run once against the disposable pre-client-limit schema.")
    owner_dsn = os.getenv("ATLAS_TEST_OWNER_URL", "")
    owner = make_url(owner_dsn)
    if (
        owner.host not in {"localhost", "127.0.0.1"}
        or owner.database != "atlas_index_test"
        or owner.username != "postgres"
    ):
        pytest.fail("Refusing to use a non-disposable database.")

    class RollbackMigration(Exception):
        pass

    owner_dsn = owner_dsn.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(owner_dsn) as conn:

        def absent():
            return conn.execute(
                "SELECT to_regclass('atlas_auth_data.oauth_admission_clients') IS NULL"
            ).fetchone() == (True,)

        assert absent()
        before = conn.execute("SELECT * FROM atlas_auth_data.login_quota").fetchone()
        session_count = conn.execute(
            "SELECT count(*) FROM atlas_auth_data.sessions"
        ).fetchone()
        with pytest.raises(RollbackMigration):
            with conn.transaction():
                apply(conn)
                assert not absent()
                raise RollbackMigration
        assert absent()
        apply(conn)
        apply(conn)
        assert not absent()
        assert (
            conn.execute("SELECT * FROM atlas_auth_data.login_quota").fetchone()
            == before
        )
        assert (
            conn.execute("SELECT count(*) FROM atlas_auth_data.sessions").fetchone()
            == session_count
        )
