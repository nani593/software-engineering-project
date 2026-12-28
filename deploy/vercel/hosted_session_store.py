"""Server-side OAuth state and opaque sessions for hosted authentication.

The owner separately creates a narrowly scoped atlas_auth login and applies
auth_schema.sql. Never use the repository/owner DSN. No provider tokens are
persisted. The verified GitHub account ID is the only stored identity.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

logger = logging.getLogger(__name__)

OAUTH_STATE_TTL_SECONDS = 600
SESSION_TTL_SECONDS = 8 * 60 * 60
GLOBAL_LOGIN_MINUTE_LIMIT = 6
GLOBAL_LOGIN_HOUR_LIMIT = 30
MAX_PENDING_STATES = 128
MAX_PENDING_REQUEST_STATES = 32
MAX_SESSIONS = 128
MAX_DYNAMIC_VIEWER_SESSIONS = 64
MAX_TOTAL_SESSION_ROWS = 1024
MAX_SESSIONS_PER_ACCOUNT = 5
_CLEANUP_LIMIT = 128
_STATE_LOCK = 818274452
_SESSION_LOCK = 818274453
_URL_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}", re.ASCII)
_PKCE_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}", re.ASCII)
_SESSION_EPOCH = re.compile(r"[0-9a-f]{32}", re.ASCII)


class SessionStoreUnavailable(RuntimeError):
    """The authentication data store cannot serve a request safely."""


class SessionStoreRateLimited(RuntimeError):
    """Durable admission denied by a client or global login budget."""


class DynamicViewerDenied(RuntimeError):
    """The verified account is no longer an approved dynamic viewer."""


class SessionStoreCapacity(RuntimeError):
    """Bounded login/session storage is temporarily full."""


def _is_token(value: object) -> bool:
    return isinstance(value, str) and _URL_TOKEN.fullmatch(value) is not None


def access_requests_enabled() -> bool:
    return (
        os.getenv("ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED", "").strip().lower() == "true"
    )


def client_limits_enabled() -> bool:
    return (
        os.getenv("ATLAS_HOSTED_CLIENT_LIMITS_ENABLED", "").strip().lower() == "true"
    )


def _access_state_digest(state: str) -> bytes:
    # Legacy callbacks cannot reinterpret request intent as sign-in.
    return hashlib.sha256(
        b"code-atlas/access-state/v1\0" + state.encode("ascii")
    ).digest()


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("ascii")).digest()


def session_epoch() -> str:
    """Require a canonical operator-rotated, never-reused session epoch."""
    epoch = os.getenv("ATLAS_AUTH_SESSION_EPOCH", "")
    if _SESSION_EPOCH.fullmatch(epoch) is None:
        raise SessionStoreUnavailable("Authentication configuration unavailable.")
    return epoch


def _session_hashes(token: str, *, dynamic_viewer: bool = False) -> tuple[bytes, bytes]:
    epoch = bytes.fromhex(session_epoch())
    # Dynamic viewer tokens never work in an old/disabled static-only deployment.
    domain = (
        b"code-atlas/dynamic-viewer-session/v1\0"
        if dynamic_viewer
        else b"code-atlas/session/v1\0"
    )
    token_hash = hashlib.sha256(domain + epoch + b"\0" + token.encode("ascii")).digest()
    epoch_hash = hashlib.sha256(b"code-atlas/session-epoch/v1\0" + epoch).digest()
    return token_hash, epoch_hash


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def new_browser_binding() -> str:
    """A random browser cookie value, separate from OAuth state."""
    return _new_token()


@lru_cache(maxsize=1)
def auth_engine():
    dsn = os.getenv("ATLAS_AUTH_DATABASE_URL", "").strip()
    if dsn.startswith("postgresql://"):
        dsn = "postgresql+psycopg://" + dsn[len("postgresql://") :]
    try:
        url = make_url(dsn)
        if (
            url.drivername != "postgresql+psycopg"
            or url.username != "atlas_auth"
            or not url.database
        ):
            raise ValueError
        return create_engine(
            url,
            poolclass=NullPool,
            hide_parameters=True,
            connect_args={"connect_timeout": 5},
        )
    except (SQLAlchemyError, ValueError):
        logger.warning("auth_storage_unavailable stage=connection_config")
        raise SessionStoreUnavailable("Authentication storage unavailable.") from None


@contextmanager
def _transaction():
    try:
        with auth_engine().begin() as connection:
            connection.execute(text("SET LOCAL statement_timeout = '5s'"))
            connection.execute(text("SET LOCAL lock_timeout = '2s'"))
            yield connection
    except SQLAlchemyError as exc:
        # Only a bounded error class and SQLSTATE are safe for diagnostics.
        # The exception message can contain URLs or SQL parameters.
        state = getattr(getattr(exc, "orig", None), "sqlstate", None)
        safe_state = (
            state
            if isinstance(state, str) and re.fullmatch(r"[0-9A-Z]{5}", state, re.ASCII)
            else "unknown"
        )
        logger.warning(
            "auth_storage_unavailable stage=transaction type=%s sqlstate=%s",
            type(exc).__name__,
            safe_state,
        )
        raise SessionStoreUnavailable("Authentication storage unavailable.") from None


_CLEAN_STATES = """
WITH expired AS (
    SELECT state_hash FROM atlas_auth_data.oauth_states
    WHERE expires_at <= clock_timestamp()
    ORDER BY expires_at
    LIMIT :limit
)
DELETE FROM atlas_auth_data.oauth_states s USING expired
WHERE s.state_hash = expired.state_hash
"""
_CLEAN_SESSIONS = """
WITH expired AS (
    SELECT token_hash FROM atlas_auth_data.sessions
    WHERE expires_at <= clock_timestamp()
    ORDER BY expires_at
    LIMIT :limit
)
DELETE FROM atlas_auth_data.sessions s USING expired
WHERE s.token_hash = expired.token_hash
"""


def store_oauth_state(
    state: str,
    browser_binding: str,
    code_verifier: str,
    *,
    purpose: str | None = None,
    client_key: bytes | None = None,
) -> None:
    """Persist bounded browser-bound state and explicit opt-in OAuth intent."""
    if (
        not _is_token(state)
        or not _is_token(browser_binding)
        or not isinstance(code_verifier, str)
        or _PKCE_VERIFIER.fullmatch(code_verifier) is None
        or (
            purpose is not None
            and (
                not access_requests_enabled()
                or purpose not in {"signin", "access_request"}
            )
        )
    ):
        raise ValueError("Invalid OAuth state material.")
    request_flow = purpose == "access_request"
    use_client_limits = client_limits_enabled()
    if use_client_limits != (client_key is not None) or (
        client_key is not None
        and (not isinstance(client_key, bytes) or len(client_key) != 32)
    ):
        raise ValueError("Invalid OAuth admission configuration.")
    with _transaction() as connection:
        if use_client_limits:
            admitted = connection.execute(
                text("SELECT atlas_auth_data.reserve_client_oauth(:purpose, :client)"),
                {"purpose": "access_request" if request_flow else "signin",
                 "client": client_key},
            ).scalar_one()
        else:
            quota_sql = (
                "SELECT atlas_auth_data.reserve_access_quota('login')"
                if request_flow
                else "SELECT atlas_auth_data.reserve_login()"
            )
            admitted = connection.execute(text(quota_sql)).scalar_one()
        if admitted is not True:
            raise SessionStoreRateLimited(
                "Login attempt limit reached. Try again later."
            )
        connection.execute(
            text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": _STATE_LOCK}
        )
        connection.execute(text(_CLEAN_STATES), {"limit": _CLEANUP_LIMIT})
        # The new request flow cannot crowd out ordinary owner sign-in.
        count_sql = "SELECT count(*) FROM atlas_auth_data.oauth_states"
        limit = MAX_PENDING_STATES
        if request_flow:
            count_sql += " WHERE purpose = 'access_request'"
            limit = MAX_PENDING_REQUEST_STATES
        elif purpose is not None:
            count_sql += " WHERE purpose IS NULL OR purpose = 'signin'"
        count = connection.execute(text(count_sql)).scalar_one()
        if count >= limit:
            raise SessionStoreCapacity("Authentication temporarily busy.")
        params = {
            "state": _access_state_digest(state) if request_flow else _digest(state),
            "browser": _digest(browser_binding),
            "verifier": code_verifier,
            "ttl": OAUTH_STATE_TTL_SECONDS,
        }
        if purpose is None:
            statement = (
                "INSERT INTO atlas_auth_data.oauth_states "
                "(state_hash, browser_hash, code_verifier, expires_at) "
                "VALUES (:state, :browser, :verifier, clock_timestamp() + "
                "(:ttl * interval '1 second'))"
            )
        else:
            statement = (
                "INSERT INTO atlas_auth_data.oauth_states "
                "(state_hash, browser_hash, code_verifier, expires_at, purpose) "
                "VALUES (:state, :browser, :verifier, clock_timestamp() + "
                "(:ttl * interval '1 second'), :purpose)"
            )
            params["purpose"] = purpose
        connection.execute(text(statement), params)


def consume_oauth_state(state: str | None, browser_binding: str | None) -> str | None:
    """Legacy sign-in state only; request-purpose states use another digest."""
    if not _is_token(state) or not _is_token(browser_binding):
        return None
    with _transaction() as connection:
        return connection.execute(
            text(
                "DELETE FROM atlas_auth_data.oauth_states "
                "WHERE state_hash = :state AND browser_hash = :browser "
                "AND expires_at > clock_timestamp() RETURNING code_verifier"
            ),
            {"state": _digest(state), "browser": _digest(browser_binding)},
        ).scalar_one_or_none()


def consume_oauth_attempt(
    state: str | None, browser_binding: str | None
) -> tuple[str, str] | None:
    """Consume either explicitly stored purpose; legacy NULL means sign-in."""
    if not access_requests_enabled():
        raise SessionStoreUnavailable("Authentication configuration unavailable.")
    if not _is_token(state) or not _is_token(browser_binding):
        return None
    with _transaction() as connection:
        row = connection.execute(
            text(
                "DELETE FROM atlas_auth_data.oauth_states "
                "WHERE browser_hash = :browser AND expires_at > clock_timestamp() "
                "AND ((state_hash = :signin "
                "AND COALESCE(purpose, 'signin') = 'signin') "
                "OR (state_hash = :request AND purpose = 'access_request')) "
                "RETURNING code_verifier, COALESCE(purpose, 'signin')"
            ),
            {
                "signin": _digest(state),
                "request": _access_state_digest(state),
                "browser": _digest(browser_binding),
            },
        ).one_or_none()
        return None if row is None else (row[0], row[1])


def create_session(account_id: int, *, dynamic_viewer: bool = False) -> str:
    """Create a session for verified identity, rechecking dynamic viewer approval."""
    if type(account_id) is not int or not 0 < account_id <= 2**63 - 1:
        raise ValueError("Invalid account ID.")
    if type(dynamic_viewer) is not bool:
        raise ValueError("Invalid session type.")
    if dynamic_viewer and not access_requests_enabled():
        raise DynamicViewerDenied("Viewer approval unavailable.")
    token = _new_token()
    token_hash, epoch_hash = _session_hashes(token, dynamic_viewer=dynamic_viewer)
    with _transaction() as connection:
        connection.execute(
            text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": _SESSION_LOCK}
        )
        generation = None
        if dynamic_viewer:
            generation = connection.execute(
                text(
                    "SELECT generation FROM atlas_auth_data.viewer_access_requests "
                    "WHERE account_id = :id AND status = 'approved'"
                ),
                {"id": account_id},
            ).scalar_one_or_none()
            if generation is None:
                raise DynamicViewerDenied("Viewer approval unavailable.")
            dynamic_count = connection.execute(
                text(
                    "SELECT count(*) FROM atlas_auth_data.sessions "
                    "WHERE epoch_hash = :epoch AND viewer_generation IS NOT NULL "
                    "AND expires_at > statement_timestamp()"
                ),
                {"epoch": epoch_hash},
            ).scalar_one()
            if dynamic_count >= MAX_DYNAMIC_VIEWER_SESSIONS:
                raise SessionStoreCapacity("Dynamic viewer session capacity reached.")
        connection.execute(text(_CLEAN_SESSIONS), {"limit": _CLEANUP_LIMIT})
        counts = connection.execute(
            text(
                "SELECT count(*) FILTER (WHERE epoch_hash = :epoch "
                "AND expires_at > statement_timestamp()), "
                "count(*) FILTER (WHERE epoch_hash = :epoch "
                "AND account_id = :account_id AND expires_at > statement_timestamp()), "
                "count(*) FROM atlas_auth_data.sessions"
            ),
            {"account_id": account_id, "epoch": epoch_hash},
        ).one()
        if (
            counts[0] >= MAX_SESSIONS
            or counts[1] >= MAX_SESSIONS_PER_ACCOUNT
            or counts[2] >= MAX_TOTAL_SESSION_ROWS
        ):
            raise SessionStoreCapacity("Authentication temporarily busy.")
        params = {
            "token": token_hash,
            "epoch": epoch_hash,
            "account_id": account_id,
            "ttl": SESSION_TTL_SECONDS,
        }
        if dynamic_viewer:
            statement = (
                "INSERT INTO atlas_auth_data.sessions "
                "(token_hash, account_id, expires_at, epoch_hash, viewer_generation) "
                "VALUES (:token, :account_id, clock_timestamp() + "
                "(:ttl * interval '1 second'), :epoch, :generation)"
            )
            params["generation"] = generation
        else:
            statement = (
                "INSERT INTO atlas_auth_data.sessions "
                "(token_hash, account_id, expires_at, epoch_hash) "
                "VALUES (:token, :account_id, clock_timestamp() + "
                "(:ttl * interval '1 second'), :epoch)"
            )
        connection.execute(text(statement), params)
    return token


def get_session_account(token: str | None) -> int | None:
    """Legacy static namespace only; still works before viewer access migration."""
    if not _is_token(token):
        return None
    token_hash, epoch_hash = _session_hashes(token)
    with _transaction() as connection:
        return connection.execute(
            text(
                "SELECT account_id FROM atlas_auth_data.sessions "
                "WHERE token_hash = :token AND epoch_hash = :epoch "
                "AND expires_at > clock_timestamp()"
            ),
            {"token": token_hash, "epoch": epoch_hash},
        ).scalar_one_or_none()


def get_session_identity(token: str | None) -> tuple[int, bool] | None:
    """Read a session with its current generation in one database snapshot."""
    if not access_requests_enabled():
        raise SessionStoreUnavailable("Authentication configuration unavailable.")
    if not _is_token(token):
        return None
    static_hash, epoch_hash = _session_hashes(token)
    dynamic_hash, _ = _session_hashes(token, dynamic_viewer=True)
    with _transaction() as connection:
        row = connection.execute(
            text(
                "SELECT s.account_id, (s.viewer_generation IS NOT NULL) "
                "FROM atlas_auth_data.sessions s "
                "WHERE s.epoch_hash = :epoch AND s.expires_at > clock_timestamp() "
                "AND ((s.token_hash = :static AND s.viewer_generation IS NULL) "
                "OR (s.token_hash = :dynamic AND EXISTS ("
                "SELECT 1 FROM atlas_auth_data.viewer_access_requests r "
                "WHERE r.account_id = s.account_id AND r.status = 'approved' "
                "AND r.generation = s.viewer_generation)))"
            ),
            {"static": static_hash, "dynamic": dynamic_hash, "epoch": epoch_hash},
        ).one_or_none()
        return None if row is None else (row[0], row[1])


def revoke_session(token: str | None) -> None:
    """Invalidate the server-side session at logout (idempotent)."""
    if not _is_token(token):
        return
    token_hash, epoch_hash = _session_hashes(token)
    statement = (
        "DELETE FROM atlas_auth_data.sessions "
        "WHERE token_hash = :token AND epoch_hash = :epoch"
    )
    params = {"token": token_hash, "epoch": epoch_hash}
    if access_requests_enabled():
        dynamic_hash, _ = _session_hashes(token, dynamic_viewer=True)
        statement = (
            "DELETE FROM atlas_auth_data.sessions "
            "WHERE token_hash IN (:token, :dynamic) AND epoch_hash = :epoch"
        )
        params["dynamic"] = dynamic_hash
    with _transaction() as connection:
        connection.execute(text(statement), params)


def cleanup_expired(limit: int = _CLEANUP_LIMIT) -> tuple[int, int]:
    """Bounded, concurrent-safe maintenance; active tokens are untouched."""
    if type(limit) is not int or not 1 <= limit <= _CLEANUP_LIMIT:
        raise ValueError("Invalid authentication cleanup limit.")
    with _transaction() as connection:
        states = connection.execute(text(_CLEAN_STATES), {"limit": limit}).rowcount
        sessions = connection.execute(text(_CLEAN_SESSIONS), {"limit": limit}).rowcount
    return states, sessions
