"""Deny-by-default access rules for the future hosted GitHub sign-in.

This policy accepts verified GitHub account IDs only. It is independent of
OAuth/session transport and is not wired into the current preview middleware.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum


class Role(StrEnum):
    ADMIN = "admin"
    VIEWER = "viewer"


_MAX_ID = 2**63 - 1
_ID = re.compile(r"[1-9][0-9]{0,18}", re.ASCII)
_UUID = (
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_REPO = re.compile(rf"/repositories/{_UUID}")
_SEARCH = re.compile(rf"/repositories/{_UUID}/search")
_ASK = re.compile(rf"/repositories/{_UUID}/ask")
_JOB = re.compile(rf"/hosted-index/jobs/{_UUID}")
_SHARED_READ = frozenset(
    {
        "/",
        "/health",
        "/repositories",
        "/capabilities",
        "/auth/me",
        "/ui/app.js",
        "/ui/client.js",
        "/ui/style.css",
        "/ui/atlas.svg",
    }
)
_ADMIN_READ = frozenset({"/docs", "/openapi.json", "/auth/access-requests"})


def _valid_account_id(value: object) -> bool:
    return type(value) is int and 0 < value <= _MAX_ID


def parse_account_ids(raw: str) -> frozenset[int]:
    """Parse explicit positive numeric IDs; reject ambiguous configuration."""
    if not isinstance(raw, str):
        raise ValueError("GitHub account allowlist must be a string.")
    if not raw.strip():
        return frozenset()
    ids: set[int] = set()
    for part in raw.split(","):
        value = part.strip()
        if not _ID.fullmatch(value):
            raise ValueError("Use comma-separated positive numeric GitHub IDs.")
        account_id = int(value)
        if not _valid_account_id(account_id) or account_id in ids:
            raise ValueError("Invalid or duplicate GitHub account ID.")
        ids.add(account_id)
    if len(ids) > 100:
        raise ValueError("Hosted invite allowlist is limited to 100 accounts.")
    return frozenset(ids)


@dataclass(frozen=True, slots=True)
class GitHubRolePolicy:
    admin_ids: frozenset[int]
    viewer_ids: frozenset[int]

    def __post_init__(self) -> None:
        if not isinstance(self.admin_ids, frozenset) or not isinstance(
            self.viewer_ids, frozenset
        ):
            raise ValueError("Role allowlists must be immutable.")
        if not self.admin_ids:
            raise ValueError("At least one admin must be configured.")
        all_ids = self.admin_ids | self.viewer_ids
        if any(not _valid_account_id(value) for value in all_ids) or len(all_ids) > 100:
            raise ValueError("Invalid GitHub account allowlists.")
        if self.admin_ids & self.viewer_ids:
            raise ValueError("An account cannot have both roles.")

    @classmethod
    def from_config(cls, admins: str, viewers: str = "") -> GitHubRolePolicy:
        return cls(parse_account_ids(admins), parse_account_ids(viewers))

    def role_for(self, verified_account_id: int) -> Role | None:
        if not _valid_account_id(verified_account_id):
            return None
        if verified_account_id in self.admin_ids:
            return Role.ADMIN
        if verified_account_id in self.viewer_ids:
            return Role.VIEWER
        return None


def is_authorized(role: Role | None, method: str, path: str) -> bool:
    """Authorize only exact known routes; feature/CSRF/quota guards are separate."""
    if not isinstance(role, Role):
        return False
    if method in {"GET", "HEAD"}:
        if path in _SHARED_READ or _REPO.fullmatch(path):
            return True
        return role is Role.ADMIN and (
            path in _ADMIN_READ or _JOB.fullmatch(path) is not None
        )
    if method == "POST":
        if path == "/auth/logout" or _SEARCH.fullmatch(path):
            return True
        return role is Role.ADMIN and (
            path in {"/hosted-index/jobs", "/auth/access-requests/decision"}
            or _ASK.fullmatch(path) is not None
        )
    return False


def capabilities_for(
    role: Role | None, *, ask_enabled: bool, indexing_enabled: bool
) -> dict[str, bool]:
    """UI hints only; the request policy independently enforces permissions."""
    return {
        "ask_enabled": role is Role.ADMIN and ask_enabled,
        "indexing_enabled": role is Role.ADMIN and indexing_enabled,
    }
