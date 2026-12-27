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
MAX_SESSIONS = 128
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
    """Durable admission denied by the global login budget."""


class SessionStoreCapacity(RuntimeError):
    """Bounded login/session storage is temporarily full."""


def _is_token(value: object) -> bool:
    return isinstance(value, str) and _URL_TOKEN.fullmatch(value) is not None


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("ascii")).digest()


def session_epoch() -> str:
    """Require a canonical operator-rotated, never-reused session epoch."""
    epoch = os.getenv("ATLAS_AUTH_SESSION_EPOCH", "")
    if _SESSION_EPOCH.fullmatch(epoch) is None:
        raise SessionStoreUnavailable("Authentication configuration unavailable.")
    return epoch


def _session_hashes(token: str) -> tuple[bytes, bytes]:
    # Capture the epoch once, and keep token and epoch hashes domain-separated.
    # Epoch changes revoke earlier sessions regardless of allowlist changes.
    epoch = bytes.fromhex(session_epoch())
    token_hash = hashlib.sha256(
        b"code-atlas/session/v1\0" + epoch + b"\0" + token.encode("ascii")
    ).digest()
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


def store_oauth_state(state: str, browser_binding: str, code_verifier: str) -> None:
    """Persist a bounded, short-lived state bound to this browser."""
    if (
        not _is_token(state)
        or not _is_token(browser_binding)
        or not isinstance(code_verifier, str)
        or _PKCE_VERIFIER.fullmatch(code_verifier) is None
    ):
        raise ValueError("Invalid OAuth state material.")
    with _transaction() as connection:
        admitted = connection.execute(
            text("SELECT atlas_auth_data.reserve_login()")
        ).scalar_one()
        if admitted is not True:
            raise SessionStoreRateLimited(
                "Login attempt limit reached. Try again later."
            )
        connection.execute(
            text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": _STATE_LOCK}
        )
        connection.execute(text(_CLEAN_STATES), {"limit": _CLEANUP_LIMIT})
        count = connection.execute(
            text("SELECT count(*) FROM atlas_auth_data.oauth_states")
        ).scalar_one()
        if count >= MAX_PENDING_STATES:
            raise SessionStoreCapacity("Authentication temporarily busy.")
        connection.execute(
            text(
                "INSERT INTO atlas_auth_data.oauth_states "
                "(state_hash, browser_hash, code_verifier, expires_at) "
                "VALUES (:state, :browser, :verifier, clock_timestamp() + "
                "(:ttl * interval '1 second'))"
            ),
            {
                "state": _digest(state),
                "browser": _digest(browser_binding),
                "verifier": code_verifier,
                "ttl": OAUTH_STATE_TTL_SECONDS,
            },
        )


def consume_oauth_state(state: str | None, browser_binding: str | None) -> str | None:
    """Atomically consume a matched, unexpired state; replay returns nothing."""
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


def create_session(account_id: int) -> str:
    """Create an opaque session only for an already verified, allowed identity."""
    if type(account_id) is not int or not 0 < account_id <= 2**63 - 1:
        raise ValueError("Invalid account ID.")
    token = _new_token()
    token_hash, epoch_hash = _session_hashes(token)
    with _transaction() as connection:
        connection.execute(
            text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": _SESSION_LOCK}
        )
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
        # Old epochs do not consume active allowances; a separate physical
        # storage ceiling bounds repeated operator rotations within one TTL.
        if (
            counts[0] >= MAX_SESSIONS
            or counts[1] >= MAX_SESSIONS_PER_ACCOUNT
            or counts[2] >= MAX_TOTAL_SESSION_ROWS
        ):
            raise SessionStoreCapacity("Authentication temporarily busy.")
        connection.execute(
            text(
                "INSERT INTO atlas_auth_data.sessions "
                "(token_hash, account_id, expires_at, epoch_hash) "
                "VALUES (:token, :account_id, clock_timestamp() + "
                "(:ttl * interval '1 second'), :epoch)"
            ),
            {
                "token": token_hash,
                "epoch": epoch_hash,
                "account_id": account_id,
                "ttl": SESSION_TTL_SECONDS,
            },
        )
    return token


def get_session_account(token: str | None) -> int | None:
    """Validate absolute expiry on every request; no refresh or sliding TTL."""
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


def revoke_session(token: str | None) -> None:
    """Invalidate the server-side session at logout (idempotent)."""
    if not _is_token(token):
        return
    token_hash, epoch_hash = _session_hashes(token)
    with _transaction() as connection:
        connection.execute(
            text(
                "DELETE FROM atlas_auth_data.sessions "
                "WHERE token_hash = :token AND epoch_hash = :epoch"
            ),
            {"token": token_hash, "epoch": epoch_hash},
        )


def cleanup_expired(limit: int = _CLEANUP_LIMIT) -> tuple[int, int]:
    """Bounded, concurrent-safe maintenance; active tokens are untouched."""
    if type(limit) is not int or not 1 <= limit <= _CLEANUP_LIMIT:
        raise ValueError("Invalid authentication cleanup limit.")
    with _transaction() as connection:
        states = connection.execute(text(_CLEAN_STATES), {"limit": limit}).rowcount
        sessions = connection.execute(text(_CLEAN_SESSIONS), {"limit": limit}).rowcount
    return states, sessions
