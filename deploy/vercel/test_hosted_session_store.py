"""Session storage tests with mocks and an opt-in disposable PostgreSQL DB."""

from __future__ import annotations

import hashlib
import os
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from deploy.vercel import hosted_session_store as store


def digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("ascii")).digest()


@pytest.fixture
def db(monkeypatch):
    engine = MagicMock()
    connection = engine.begin.return_value.__enter__.return_value
    calls = []

    def execute(statement, params=None):
        sql = str(statement)
        calls.append((sql, params or {}))
        result = MagicMock()
        result.scalar_one.return_value = True if "reserve_login()" in sql else 0
        result.scalar_one_or_none.return_value = None
        result.one.return_value = (0, 0)
        result.rowcount = 0
        return result

    connection.execute.side_effect = execute
    monkeypatch.setattr(store, "auth_engine", lambda: engine)
    return connection, calls


def test_store_oauth_state_only_persists_hashes_and_verifier(db):
    _, calls = db
    state = secrets.token_urlsafe(32)
    binding = store.new_browser_binding()
    verifier = secrets.token_urlsafe(64)
    assert state != binding
    store.store_oauth_state(state, binding, verifier)
    sql, params = next((s, p) for s, p in calls if "INSERT INTO" in s)
    assert "atlas_auth_data.oauth_states" in sql
    assert params == {
        "state": digest(state),
        "browser": digest(binding),
        "verifier": verifier,
        "ttl": store.OAUTH_STATE_TTL_SECONDS,
    }
    assert state not in repr(calls)
    assert binding not in repr(calls)


def test_consume_is_single_conditional_delete(db):
    _, calls = db
    state, binding = store.new_browser_binding(), store.new_browser_binding()
    assert store.consume_oauth_state(state, binding) is None
    deletes = [(sql, p) for sql, p in calls if "DELETE FROM" in sql]
    assert len(deletes) == 1
    sql, params = deletes[0]
    assert "state_hash = :state AND browser_hash = :browser" in sql
    assert "expires_at > clock_timestamp() RETURNING code_verifier" in sql
    assert params == {"state": digest(state), "browser": digest(binding)}


def test_session_is_opaque_and_absolute(db):
    _, calls = db
    token = store.create_session(42)
    assert len(token) == 43
    insert, params = next((s, p) for s, p in calls if "INSERT INTO" in s)
    assert "atlas_auth_data.sessions" in insert
    assert params == {
        "token": digest(token),
        "account_id": 42,
        "ttl": store.SESSION_TTL_SECONDS,
    }
    assert token not in repr(calls)
    assert store.get_session_account(token) is None
    store.revoke_session(token)
    assert any(
        "expires_at > clock_timestamp()" in s and "SELECT account_id" in s
        for s, _ in calls
    )
    assert any(
        "DELETE FROM atlas_auth_data.sessions WHERE token_hash" in s for s, _ in calls
    )


@pytest.mark.parametrize("value", [None, "", "short", "!" * 43, 42, True])
def test_malformed_tokens_do_not_query_db(db, value):
    _, calls = db
    assert store.consume_oauth_state(value, None) is None
    assert store.get_session_account(value) is None
    store.revoke_session(value)
    with pytest.raises(ValueError):
        store.store_oauth_state(value, store.new_browser_binding(), "x" * 43)
    assert calls == []


@pytest.mark.parametrize("account", [True, False, 0, -1, 2**63, "42"])
def test_invalid_accounts_rejected_without_db(db, account):
    with pytest.raises(ValueError):
        store.create_session(account)
    assert db[1] == []


def test_capacity_and_storage_errors_fail_closed(db):
    connection, calls = db
    execute = connection.execute.side_effect

    def full_capacity(statement, params=None):
        result = execute(statement, params)
        if "count(*) FROM atlas_auth_data.oauth_states" in str(statement):
            result.scalar_one.return_value = store.MAX_PENDING_STATES
        result.one.return_value = (store.MAX_SESSIONS, 0)
        return result

    connection.execute.side_effect = full_capacity
    with pytest.raises(store.SessionStoreCapacity):
        store.store_oauth_state("x" * 43, "y" * 43, "z" * 43)
    with pytest.raises(store.SessionStoreCapacity):
        store.create_session(123)
    connection.execute.side_effect = SQLAlchemyError("sensitive details")
    with pytest.raises(store.SessionStoreUnavailable) as raised:
        store.get_session_account("v" * 43)
    assert "sensitive details" not in str(raised.value)
    assert not any("INSERT INTO" in sql for sql, _ in calls)


def test_login_rate_limit_precedes_state_cleanup_and_insert(db):
    connection, calls = db
    execute = connection.execute.side_effect

    def rate_limited(statement, params=None):
        result = execute(statement, params)
        if "reserve_login()" in str(statement):
            result.scalar_one.return_value = False
        return result

    connection.execute.side_effect = rate_limited
    with pytest.raises(store.SessionStoreRateLimited):
        store.store_oauth_state("x" * 43, "y" * 43, "z" * 43)
    assert any("reserve_login()" in sql for sql, _ in calls)
    assert not any("DELETE FROM" in sql or "INSERT INTO" in sql for sql, _ in calls)


def test_cleanup_is_bounded_and_rejects_invalid_limit(db):
    _, calls = db
    assert store.cleanup_expired(7) == (0, 0)
    deletes = [(sql, p) for sql, p in calls if "DELETE FROM" in sql]
    assert len(deletes) == 2
    assert all(
        "LIMIT :limit" in s
        and "expires_at <= clock_timestamp()" in s
        and p == {"limit": 7}
        for s, p in deletes
    )
    with pytest.raises(ValueError):
        store.cleanup_expired(129)


def test_engine_rejects_non_auth_credentials(monkeypatch):
    store.auth_engine.cache_clear()
    monkeypatch.setenv(
        "ATLAS_AUTH_DATABASE_URL", "postgresql://owner:fixture@localhost/auth_test"
    )
    with pytest.raises(store.SessionStoreUnavailable):
        store.auth_engine()
    store.auth_engine.cache_clear()


def test_real_postgres_sessions_and_one_use_state(monkeypatch):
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
    store.auth_engine.cache_clear()
    engine = store.auth_engine()
    token = None
    state = store.new_browser_binding()
    binding = store.new_browser_binding()
    verifier = secrets.token_urlsafe(64)
    expired_token = store.new_browser_binding()
    expired_state = store.new_browser_binding()
    extra_states = [
        store.new_browser_binding() for _ in range(store.GLOBAL_LOGIN_MINUTE_LIMIT)
    ]
    try:
        # The concurrent minute-budget test must not straddle a UTC boundary.
        with engine.begin() as connection:
            seconds = float(
                connection.execute(
                    text(
                        "SELECT date_part('second', timezone('UTC', clock_timestamp()))"
                    )
                ).scalar_one()
            )
            assert connection.execute(
                text(
                    "SELECT NOT has_table_privilege(current_user, "
                    "'atlas_auth_data.login_quota', 'SELECT, INSERT, UPDATE, DELETE')"
                )
            ).scalar_one()
        if seconds > 50:
            time.sleep(60 - seconds + 0.2)
        store.store_oauth_state(state, binding, verifier)

        def attempt(extra_state):
            try:
                store.store_oauth_state(extra_state, binding, verifier)
                return True
            except store.SessionStoreRateLimited:
                return False

        with ThreadPoolExecutor(max_workers=4) as executor:
            admissions = list(executor.map(attempt, extra_states))
        assert admissions.count(True) == store.GLOBAL_LOGIN_MINUTE_LIMIT - 1
        assert admissions.count(False) == 1

        assert store.consume_oauth_state(state, store.new_browser_binding()) is None
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(
                executor.map(
                    lambda _: store.consume_oauth_state(state, binding), range(2)
                )
            )
        assert results.count(verifier) == 1
        assert results.count(None) == 1
        assert store.consume_oauth_state(state, binding) is None

        token = store.create_session(123456789)
        assert store.get_session_account(token) == 123456789
        with engine.begin() as connection:
            stored = connection.execute(
                text(
                    "SELECT token_hash FROM atlas_auth_data.sessions "
                    "WHERE token_hash=:token"
                ),
                {"token": digest(token)},
            ).scalar_one()
            assert bytes(stored) == digest(token)
            connection.execute(
                text(
                    "INSERT INTO atlas_auth_data.sessions VALUES "
                    "(:token, 123456789, clock_timestamp() - interval '1 second')"
                ),
                {"token": digest(expired_token)},
            )
            connection.execute(
                text(
                    "INSERT INTO atlas_auth_data.oauth_states VALUES "
                    "(:state, :browser, :verifier, "
                    "clock_timestamp() - interval '1 second')"
                ),
                {
                    "state": digest(expired_state),
                    "browser": digest(binding),
                    "verifier": verifier,
                },
            )
            assert connection.execute(
                text(
                    "SELECT NOT has_table_privilege(current_user, "
                    "'atlas_auth_data.sessions', 'UPDATE')"
                )
            ).scalar_one()
        assert store.get_session_account(expired_token) is None
        assert store.consume_oauth_state(expired_state, binding) is None
        states, sessions = store.cleanup_expired()
        assert states >= 1 and sessions >= 1
        store.revoke_session(token)
        assert store.get_session_account(token) is None
        store.revoke_session(token)
    finally:
        if token:
            store.revoke_session(token)
        store.consume_oauth_state(state, binding)
        for extra_state in extra_states:
            store.consume_oauth_state(extra_state, binding)
        store.revoke_session(expired_token)
        store.cleanup_expired()
        engine.dispose()
        store.auth_engine.cache_clear()
