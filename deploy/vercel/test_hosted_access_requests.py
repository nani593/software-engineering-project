"""Viewer access request quota, state intent, approval and revocation tests."""

from __future__ import annotations

import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import MagicMock
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from deploy.vercel import hosted_access_requests as access
from deploy.vercel import hosted_session_store as sessions
from deploy.vercel.setup_access_requests import apply as apply_access
from deploy.vercel.setup_auth import apply as apply_auth

TEST_EPOCH = "0123456789abcdef0123456789abcdef"
ADMIN_ID = 987654321


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED", "true")
    monkeypatch.setenv("ATLAS_AUTH_SESSION_EPOCH", TEST_EPOCH)


def test_disabled_is_safe_without_database(monkeypatch):
    monkeypatch.delenv("ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED", raising=False)
    auth_engine = MagicMock()
    monkeypatch.setattr(sessions, "auth_engine", auth_engine)
    assert not access.enabled()
    for operation in (
        lambda: access.request_access(42, "verified-user"),
        lambda: access.get_access_status(42),
        access.list_access_requests,
        lambda: access.decide_access_request(
            42, "approve", expected_revision=1, admin_id=ADMIN_ID
        ),
    ):
        with pytest.raises(access.AccessRequestsDisabled):
            operation()
    with pytest.raises(sessions.DynamicViewerDenied):
        sessions.create_session(42, dynamic_viewer=True)
    with pytest.raises(sessions.SessionStoreUnavailable):
        sessions.get_session_identity("x" * 43)
    with pytest.raises(ValueError):
        sessions.store_oauth_state(
            "x" * 43, "y" * 43, "z" * 43, purpose="access_request"
        )
    auth_engine.assert_not_called()


@pytest.mark.parametrize(
    "account,login",
    [
        (True, "valid"),
        (0, "valid"),
        (2**63, "valid"),
        (42, "<script>"),
        (42, "x" * 101),
        (42, "line\nbreak"),
    ],
)
def test_request_identity_validation(enabled, account, login):
    with pytest.raises(ValueError):
        access.request_access(account, login)


def test_invalid_revision_actor_or_action(enabled, monkeypatch):
    auth_engine = MagicMock()
    monkeypatch.setattr(sessions, "auth_engine", auth_engine)
    for account, action, revision, actor in (
        (42, "promote", 1, ADMIN_ID),
        (42, "approve", True, ADMIN_ID),
        (42, "approve", 0, ADMIN_ID),
        (42, "approve", 2**63, ADMIN_ID),
        (42, "approve", 1, True),
        (42, "approve", 1, 0),
    ):
        with pytest.raises(ValueError):
            access.decide_access_request(
                account, action, expected_revision=revision, admin_id=actor
            )
    auth_engine.assert_not_called()


def test_purpose_and_dynamic_hash_domains_differ(enabled):
    state = sessions.new_browser_binding()
    assert sessions._digest(state) != sessions._access_state_digest(state)
    static, epoch = sessions._session_hashes(state)
    dynamic, dynamic_epoch = sessions._session_hashes(state, dynamic_viewer=True)
    assert static != dynamic and epoch == dynamic_epoch


def _revision(row):
    return int(row["revision"])


def _decision(account, action, row):
    return access.decide_access_request(
        account, action, expected_revision=_revision(row), admin_id=ADMIN_ID
    )


def test_real_access_request_lifecycle(enabled, monkeypatch):
    dsn = os.getenv("ATLAS_TEST_AUTH_DATABASE_URL", "")
    if not dsn:
        pytest.skip("Set ATLAS_TEST_AUTH_DATABASE_URL for disposable DB integration")
    url = make_url(dsn)
    if (
        url.host not in {"localhost", "127.0.0.1"}
        or url.username != "atlas_auth"
        or url.database not in {"atlas_index_test", "atlas_auth_test"}
    ):
        pytest.fail("Authentication test requires scoped disposable loopback DB.")
    monkeypatch.setenv("ATLAS_AUTH_DATABASE_URL", dsn)
    sessions.auth_engine.cache_clear()
    engine = sessions.auth_engine()
    account, account2, account3 = 123456789, 123456790, 123456791
    request_states = []
    try:
        # Explicit purpose consumes its own quota and cannot become sign-in if
        # the feature is disabled or the callback reaches older deployment code.
        for _ in range(6):
            state, binding, verifier = (
                sessions.new_browser_binding(),
                sessions.new_browser_binding(),
                secrets.token_urlsafe(64),
            )
            request_states.append((state, binding))
            sessions.store_oauth_state(
                state, binding, verifier, purpose="access_request"
            )
        with pytest.raises(sessions.SessionStoreRateLimited):
            sessions.store_oauth_state(
                sessions.new_browser_binding(),
                sessions.new_browser_binding(),
                secrets.token_urlsafe(64),
                purpose="access_request",
            )
        state, binding = request_states[0]
        monkeypatch.setenv("ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED", "false")
        assert sessions.consume_oauth_state(state, binding) is None
        monkeypatch.setenv("ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED", "true")
        assert sessions.consume_oauth_attempt(state, binding)[1] == "access_request"
        assert sessions.consume_oauth_attempt(state, binding) is None

        static_token = sessions.create_session(account)
        pending = access.request_access(account, "verified-viewer")
        assert pending["status"] == "pending"
        assert pending["github_login"] == "verified-viewer"
        assert access.request_access(account, "same-number-new-login") == pending
        assert access.get_access_status(account) == "pending"
        assert any(
            row["revision"] == pending["revision"]
            for row in access.list_access_requests()
        )
        with pytest.raises(sessions.DynamicViewerDenied):
            sessions.create_session(account, dynamic_viewer=True)
        approved = _decision(account, "approve", pending)
        assert approved["status"] == "approved"
        assert approved["expires_at"] is None
        assert str(approved["decided_by"]) == str(ADMIN_ID)
        with pytest.raises(access.AccessRequestConflict):
            _decision(account, "reject", pending)

        token = sessions.create_session(account, dynamic_viewer=True)
        assert sessions.get_session_identity(token) == (account, True)
        assert sessions.get_session_account(token) is None
        assert sessions.get_session_identity(static_token) == (account, False)
        monkeypatch.setenv("ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED", "false")
        assert sessions.get_session_account(token) is None
        assert sessions.get_session_account(static_token) == account
        monkeypatch.setenv("ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED", "true")

        revoked = _decision(account, "revoke", approved)
        assert revoked["status"] == "revoked"
        assert access.request_access(account, "verified-viewer") == revoked
        assert sessions.get_session_identity(token) is None
        assert sessions.get_session_identity(static_token) == (account, False)
        with pytest.raises(sessions.DynamicViewerDenied):
            sessions.create_session(account, dynamic_viewer=True)
        reapproved = _decision(account, "approve", revoked)
        assert _revision(reapproved) > _revision(revoked)
        second_token = sessions.create_session(account, dynamic_viewer=True)
        assert sessions.get_session_identity(second_token) == (account, True)
        assert sessions.get_session_identity(token) is None
        with pytest.raises(access.AccessRequestConflict):
            _decision(account, "revoke", approved)

        # Race dynamic session creation with owner revocation: if creation wins
        # it is deleted by the decision. If revocation wins creation is denied.
        barrier = Barrier(2)

        def attempt_signin():
            barrier.wait(timeout=5)
            try:
                return sessions.create_session(account, dynamic_viewer=True)
            except sessions.DynamicViewerDenied:
                return None

        def attempt_revoke():
            barrier.wait(timeout=5)
            return _decision(account, "revoke", reapproved)

        with ThreadPoolExecutor(max_workers=2) as executor:
            signin = executor.submit(attempt_signin)
            decision = executor.submit(attempt_revoke)
            raced_token = signin.result(timeout=10)
            revoked_again = decision.result(timeout=10)
        _decision(account, "approve", revoked_again)
        assert sessions.get_session_identity(second_token) is None
        if raced_token:
            assert sessions.get_session_identity(raced_token) is None
        assert sessions.get_session_identity(static_token) == (account, False)

        rejected_pending = access.request_access(account2, "another-viewer")
        rejected = _decision(account2, "reject", rejected_pending)
        assert rejected["status"] == "rejected"
        assert access.request_access(account2, "another-viewer") == rejected

        # Expired records can be requested again, but the revised row must not
        # be acted on by an old dashboard revision.
        old_request = access.request_access(account3, "pending-viewer")
        with engine.begin() as db:
            db.execute(
                text(
                    "UPDATE atlas_auth_data.viewer_access_requests SET "
                    "requested_at=statement_timestamp()-interval '31 days', "
                    "updated_at=statement_timestamp()-interval '31 days', "
                    "expires_at=statement_timestamp()-interval '1 day' "
                    "WHERE account_id=:id"
                ),
                {"id": account3},
            )
        assert access.get_access_status(account3) is None
        fresh = access.request_access(account3, "pending-viewer")
        assert fresh["status"] == "pending" and _revision(fresh) > _revision(
            old_request
        )
        with pytest.raises(access.AccessRequestConflict):
            _decision(account3, "approve", old_request)

        # Four distinct submissions above (including the expired re-request).
        # Complete the day cap without consuming any ordinary login allowance.
        for extra in range(access.SUBMISSIONS_PER_DAY - 4):
            assert (
                access.request_access(300000 + extra, f"viewer-{extra}")["status"]
                == "pending"
            )
        with pytest.raises(access.AccessRequestRateLimited):
            access.request_access(99999999, "overflow-viewer")
        # Model 64 active dynamic sessions across 13 viewer identities. Static
        # admin login must still succeed even with the dynamic partition full.
        _, epoch_hash = sessions._session_hashes("x" * 43)
        with engine.begin() as db:
            db.execute(
                text(
                    "INSERT INTO atlas_auth_data.sessions "
                    "(token_hash, account_id, expires_at, "
                    "epoch_hash, viewer_generation) "
                    "VALUES (:token, :account, statement_timestamp() + "
                    "interval '1 hour', :epoch, :generation)"
                ),
                [
                    {
                        "token": secrets.token_bytes(32),
                        "account": 400000 + n // 5,
                        "epoch": epoch_hash,
                        "generation": uuid4(),
                    }
                    for n in range(sessions.MAX_DYNAMIC_VIEWER_SESSIONS)
                ],
            )
        with pytest.raises(sessions.SessionStoreCapacity, match="Dynamic viewer"):
            sessions.create_session(account, dynamic_viewer=True)
        owner_token = sessions.create_session(ADMIN_ID)
        assert sessions.get_session_identity(owner_token) == (ADMIN_ID, False)
        sessions.revoke_session(owner_token)
        with engine.begin() as db:
            assert db.execute(
                text(
                    "SELECT NOT has_table_privilege(current_user, "
                    "'atlas_auth_data.viewer_access_quota', "
                    "'SELECT,INSERT,UPDATE,DELETE') "
                    "AND NOT has_table_privilege('atlas_preview', "
                    "'atlas_auth_data.viewer_access_requests', "
                    "'SELECT,INSERT,UPDATE,DELETE') "
                    "AND NOT has_table_privilege('atlas_indexer', "
                    "'atlas_auth_data.viewer_access_requests', "
                    "'SELECT,INSERT,UPDATE,DELETE')"
                )
            ).scalar_one()
    finally:
        # This database is strictly guarded as dedicated disposable test data.
        with engine.begin() as db:
            db.execute(
                text(
                    "DELETE FROM atlas_auth_data.sessions WHERE account_id=:id "
                    "OR account_id BETWEEN 400000 AND 400025"
                ),
                {"id": account},
            )
            db.execute(
                text(
                    "DELETE FROM atlas_auth_data.viewer_access_requests "
                    "WHERE account_id IN (:a,:b,:c) "
                    "OR account_id BETWEEN 300000 AND 300025"
                ),
                {"a": account, "b": account2, "c": account3},
            )
        for state, binding in request_states:
            sessions.consume_oauth_attempt(state, binding)
        engine.dispose()
        sessions.auth_engine.cache_clear()


def test_owner_access_upgrade_preserves_static_session_and_grants(monkeypatch):
    """One-time disposable Phase 5-to-viewer-access deployment gate."""
    if os.getenv("ATLAS_TEST_ACCESS_UPGRADE") != "true":
        pytest.skip("Run once on a disposable pre-access authentication database")
    owner_dsn = os.getenv("ATLAS_TEST_OWNER_URL", "")
    auth_dsn = os.getenv("ATLAS_TEST_AUTH_DATABASE_URL", "")
    if not owner_dsn or not auth_dsn:
        pytest.fail("Disposable owner and scoped authentication fixtures required.")
    owner = make_url(owner_dsn)
    scoped = make_url(auth_dsn)
    if (
        owner.host not in {"localhost", "127.0.0.1"}
        or scoped.host != owner.host
        or scoped.port != owner.port
        or owner.database != "atlas_index_test"
        or scoped.database != owner.database
        or owner.username != "postgres"
        or scoped.username != "atlas_auth"
    ):
        pytest.fail("Access migration test requires dedicated loopback fixture.")
    owner_dsn = owner.set(drivername="postgresql").render_as_string(hide_password=False)
    monkeypatch.setenv("ATLAS_AUTH_DATABASE_URL", auth_dsn)
    monkeypatch.setenv("ATLAS_AUTH_SESSION_EPOCH", TEST_EPOCH)
    monkeypatch.setenv("ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED", "false")
    sessions.auth_engine.cache_clear()
    engine = sessions.auth_engine()

    def migration_absent(conn):
        assert conn.execute(
            "SELECT to_regclass('atlas_auth_data.viewer_access_requests'), "
            "to_regclass('atlas_auth_data.viewer_access_quota'), "
            "to_regprocedure('atlas_auth_data.reserve_access_quota(text)')"
        ).fetchone() == (None, None, None)
        assert conn.execute(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema='atlas_auth_data' AND "
            "((table_name='sessions' AND column_name='viewer_generation') OR "
            "(table_name='oauth_states' AND column_name='purpose'))"
        ).fetchone() == (0,)

    def role_metadata(conn):
        return conn.execute(
            "SELECT oid, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, "
            "rolreplication, rolbypassrls, rolconnlimit, md5(rolpassword) "
            "FROM pg_catalog.pg_authid WHERE rolname='atlas_auth'"
        ).fetchone()

    class RollbackFixture(Exception):
        pass

    token = None
    state = sessions.new_browser_binding()
    binding = sessions.new_browser_binding()
    verifier = secrets.token_urlsafe(64)
    try:
        with psycopg.connect(owner_dsn, autocommit=True) as conn:
            migration_absent(conn)
            role_before = role_metadata(conn)
            assert role_before is not None and role_before[-1] is not None
            # Seed authentic static data on the pre-access schema. State fixture
            # consumes no login quota, so later integration tests remain isolated.
            token = sessions.create_session(654321)
            token_hash, _ = sessions._session_hashes(token)
            conn.execute(
                "INSERT INTO atlas_auth_data.oauth_states "
                "(state_hash,browser_hash,code_verifier,expires_at) "
                "VALUES (%s,%s,%s,statement_timestamp()+interval '10 minutes')",
                (sessions._digest(state), sessions._digest(binding), verifier),
            )
            before = conn.execute(
                "SELECT * FROM atlas_auth_data.sessions WHERE token_hash=%s",
                (token_hash,),
            ).fetchone()
            assert before is not None and sessions.get_session_account(token) == 654321

            # Reject effective privilege drift and roll back every additive
            # object. The bad grant is also rolled back in this isolated fixture.
            with pytest.raises(RollbackFixture):
                with conn.transaction():
                    conn.execute("GRANT SELECT ON public.repositories TO atlas_auth")
                    with pytest.raises(
                        psycopg.Error, match="Unexpected access request grants"
                    ):
                        with conn.transaction():
                            apply_access(conn)
                    migration_absent(conn)
                    raise RollbackFixture
            migration_absent(conn)
            assert sessions.get_session_account(token) == 654321

            # Even a successful migration must be transactionally reversible.
            with pytest.raises(RollbackFixture):
                with conn.transaction():
                    apply_access(conn)
                    assert conn.execute(
                        "SELECT to_regclass('atlas_auth_data.viewer_access_requests') "
                        "IS NOT NULL"
                    ).fetchone() == (True,)
                    raise RollbackFixture
            migration_absent(conn)
            assert sessions.get_session_account(token) == 654321

            # The CI schema is installed here, exactly as the owner helper does.
            for _ in range(2):
                with conn.transaction():
                    apply_access(conn)
            assert role_metadata(conn) == role_before
            assert (
                conn.execute(
                    "SELECT token_hash,account_id,expires_at,epoch_hash "
                    "FROM atlas_auth_data.sessions WHERE token_hash=%s",
                    (token_hash,),
                ).fetchone()
                == before
            )
            assert conn.execute(
                "SELECT viewer_generation FROM atlas_auth_data.sessions "
                "WHERE token_hash=%s",
                (token_hash,),
            ).fetchone() == (None,)
            assert sessions.get_session_account(token) == 654321
            assert sessions.consume_oauth_state(state, binding) == verifier

            # Reapplying the original scoped auth schema must not wipe newer
            # viewer-access grants or change existing passwords.
            with conn.transaction():
                apply_auth(conn)
            assert role_metadata(conn) == role_before
            assert conn.execute(
                "SELECT has_table_privilege('atlas_auth', "
                "'atlas_auth_data.viewer_access_requests',"
                "'SELECT,INSERT,UPDATE,DELETE'), "
                "has_function_privilege('atlas_auth', "
                "'atlas_auth_data.reserve_access_quota(text)','EXECUTE'), "
                "has_table_privilege('atlas_auth','atlas_auth_data.viewer_access_quota',"
                "'SELECT,INSERT,UPDATE,DELETE'), "
                "has_table_privilege('atlas_preview','atlas_auth_data.viewer_access_requests',"
                "'SELECT,INSERT,UPDATE,DELETE'), "
                "has_table_privilege('atlas_indexer','atlas_auth_data.viewer_access_requests',"
                "'SELECT,INSERT,UPDATE,DELETE')"
            ).fetchone() == (True, True, False, False, False)
            assert conn.execute(
                "SELECT submission_count,hour_count,minute_count "
                "FROM atlas_auth_data.viewer_access_quota WHERE singleton"
            ).fetchone() == (0, 0, 0)
            monkeypatch.setenv("ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED", "true")
            assert sessions.get_session_identity(token) == (654321, False)
    finally:
        # Test-only data cleanup, leaving the owner-applied schema for the suite.
        monkeypatch.setenv("ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED", "false")
        if token is not None:
            sessions.revoke_session(token)
        sessions.consume_oauth_state(state, binding)
        engine.dispose()
        sessions.auth_engine.cache_clear()
