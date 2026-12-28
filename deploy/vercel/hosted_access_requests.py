"""Bounded GitHub-verified viewer requests and owner decisions.

Only the authenticated application may use these entry points. Request
identity and actor ID originate from verified GitHub server-side identity.
Static administrator/viewer allowlists are checked by the HTTP adapter.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import text

if __package__:
    from . import hosted_session_store as sessions
else:
    import hosted_session_store as sessions

MAX_PENDING_REQUESTS = 25
MAX_APPROVED_VIEWERS = 25
MAX_REQUEST_RECORDS = 128
PENDING_TTL_SECONDS = 30 * 86400
COOLDOWN_SECONDS = 7 * 86400
SUBMISSIONS_PER_DAY = 20
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", re.ASCII)
_FIELDS = """
account_id, github_login, status, revision, requested_at, updated_at,
expires_at, decided_by
"""
_ACTIVE = "(expires_at IS NULL OR expires_at > statement_timestamp())"


class AccessRequestsDisabled(RuntimeError):
    """Viewer access requests are not enabled."""


class AccessRequestConflict(RuntimeError):
    """The requested decision is stale or incompatible with current status."""


class AccessRequestCapacity(RuntimeError):
    """Bounded access request capacity is temporarily full."""


class AccessRequestRateLimited(AccessRequestCapacity):
    """The durable daily new-request quota is exhausted."""


def enabled() -> bool:
    return sessions.access_requests_enabled()


def _require_enabled() -> None:
    if not enabled():
        raise AccessRequestsDisabled("Viewer access requests are disabled.")


def _valid_id(value: int) -> bool:
    return type(value) is int and 0 < value <= 2**63 - 1


def _serialize(row) -> dict:
    data = dict(row)
    # Decimal strings are lossless in JavaScript, even for bigint revisions.
    data["revision"] = str(data["revision"])
    data["account_id"] = str(data["account_id"])
    if data["decided_by"] is not None:
        data["decided_by"] = str(data["decided_by"])
    for key in ("requested_at", "updated_at", "expires_at"):
        value = data.get(key)
        if isinstance(value, datetime):
            data[key] = value.astimezone(timezone.utc).isoformat()
    return data


def _lock(connection) -> None:
    # Same lock as dynamic session creation; revoke, request and reapproval
    # cannot race with creation for an outdated generation.
    connection.execute(
        text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": sessions._SESSION_LOCK}
    )


def _prune(connection) -> None:
    # Approvals never expire. Expired non-approved rows cannot be authorized.
    # The application never creates more than MAX_REQUEST_RECORDS rows.
    connection.execute(
        text(
            "WITH expired AS (SELECT account_id "
            "FROM atlas_auth_data.viewer_access_requests "
            "WHERE status <> 'approved' AND expires_at <= statement_timestamp() "
            "ORDER BY expires_at LIMIT :limit) "
            "DELETE FROM atlas_auth_data.viewer_access_requests r USING expired "
            "WHERE r.account_id = expired.account_id"
        ),
        {"limit": MAX_REQUEST_RECORDS},
    )


def _find(connection, account_id: int):
    return (
        connection.execute(
            text(
                f"SELECT {_FIELDS} FROM atlas_auth_data.viewer_access_requests "
                f"WHERE account_id = :id AND {_ACTIVE}"
            ),
            {"id": account_id},
        )
        .mappings()
        .one_or_none()
    )


def request_access(account_id: int, github_login: str) -> dict:
    """Deduplicate a verified account; only new records consume daily quota."""
    _require_enabled()
    if (
        not _valid_id(account_id)
        or not isinstance(github_login, str)
        or _LOGIN.fullmatch(github_login) is None
    ):
        raise ValueError("Invalid verified GitHub identity.")
    with sessions._transaction() as connection:
        _lock(connection)
        _prune(connection)
        existing = _find(connection, account_id)
        if existing is not None:
            return _serialize(existing)
        counts = connection.execute(
            text(
                "SELECT count(*) FILTER (WHERE status = 'pending'), count(*) "
                "FROM atlas_auth_data.viewer_access_requests"
            )
        ).one()
        if counts[0] >= MAX_PENDING_REQUESTS or counts[1] >= MAX_REQUEST_RECORDS:
            raise AccessRequestCapacity("Viewer access request capacity reached.")
        admitted = connection.execute(
            text("SELECT atlas_auth_data.reserve_access_quota('submission')")
        ).scalar_one()
        if admitted is not True:
            raise AccessRequestRateLimited("Daily access request limit reached.")
        row = (
            connection.execute(
                text(
                    "INSERT INTO atlas_auth_data.viewer_access_requests "
                    "(account_id, github_login, status, "
                    "requested_at, updated_at, expires_at) "
                    "VALUES (:id, :login, 'pending', statement_timestamp(), "
                    "statement_timestamp(), statement_timestamp() + "
                    "(:ttl * interval '1 second')) "
                    f"RETURNING {_FIELDS}"
                ),
                {
                    "id": account_id,
                    "login": github_login,
                    "ttl": PENDING_TTL_SECONDS,
                },
            )
            .mappings()
            .one()
        )
        return _serialize(row)


def get_access_status(account_id: int) -> str | None:
    """Status for a freshly verified OAuth callback; not session authorization."""
    _require_enabled()
    if not _valid_id(account_id):
        raise ValueError("Invalid verified GitHub account ID.")
    with sessions._transaction() as connection:
        row = _find(connection, account_id)
        return None if row is None else row["status"]


def list_access_requests() -> list[dict]:
    """Bounded admin display; no token, generation, email, or provider data."""
    _require_enabled()
    with sessions._transaction() as connection:
        rows = (
            connection.execute(
                text(
                    f"SELECT {_FIELDS} FROM atlas_auth_data.viewer_access_requests "
                    f"WHERE {_ACTIVE} ORDER BY (status = 'pending') DESC, "
                    "updated_at DESC, account_id LIMIT :limit"
                ),
                {"limit": MAX_REQUEST_RECORDS},
            )
            .mappings()
            .all()
        )
        return [_serialize(row) for row in rows]


def decide_access_request(
    account_id: int, action: str, *, expected_revision: int, admin_id: int
) -> dict:
    """Apply only a current owner decision; revocation invalidates old sessions."""
    _require_enabled()
    if (
        not _valid_id(account_id)
        or not _valid_id(admin_id)
        or not _valid_id(expected_revision)
        or action not in {"approve", "reject", "revoke"}
    ):
        raise ValueError("Invalid viewer access decision.")
    with sessions._transaction() as connection:
        _lock(connection)
        _prune(connection)
        existing = _find(connection, account_id)
        if existing is None or existing["revision"] != expected_revision:
            raise AccessRequestConflict(
                "Viewer access request changed; refresh and retry."
            )
        state = existing["status"]
        target = {"approve": "approved", "reject": "rejected", "revoke": "revoked"}[
            action
        ]
        if state == target:
            return _serialize(existing)
        if (action == "reject" and state != "pending") or (
            action == "revoke" and state != "approved"
        ):
            raise AccessRequestConflict("Invalid viewer access status transition.")
        if action == "approve":
            approved_count = connection.execute(
                text(
                    "SELECT count(*) FROM atlas_auth_data.viewer_access_requests "
                    "WHERE status = 'approved'"
                )
            ).scalar_one()
            if approved_count >= MAX_APPROVED_VIEWERS:
                raise AccessRequestCapacity("Approved viewer capacity reached.")
        # Every actual decision changes revision and generation. A stale
        # dashboard cannot accidentally approve a newer request from the same
        # numeric account after the original expired and was resubmitted.
        row = (
            connection.execute(
                text(
                    "UPDATE atlas_auth_data.viewer_access_requests "
                    "SET status = :target, generation = :generation, "
                    "decided_by = :actor, "
                    "revision = nextval('atlas_auth_data.viewer_access_revision_seq'), "
                    "updated_at = statement_timestamp(), "
                    "expires_at = CASE WHEN :target = 'approved' THEN NULL "
                    "ELSE statement_timestamp() + (:ttl * interval '1 second') END "
                    "WHERE account_id = :id AND revision = :revision "
                    f"RETURNING {_FIELDS}"
                ),
                {
                    "id": account_id,
                    "target": target,
                    "generation": uuid4() if action == "approve" else None,
                    "actor": admin_id,
                    "revision": expected_revision,
                    "ttl": COOLDOWN_SECONDS,
                },
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise AccessRequestConflict(
                "Viewer access request changed; refresh and retry."
            )
        connection.execute(
            text(
                "DELETE FROM atlas_auth_data.sessions "
                "WHERE account_id = :id AND viewer_generation IS NOT NULL"
            ),
            {"id": account_id},
        )
        return _serialize(row)
