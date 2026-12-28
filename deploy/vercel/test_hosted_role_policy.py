"""Role policy regression tests; no OAuth credentials or cloud service needed."""

import pytest

from deploy.vercel.hosted_role_policy import (
    GitHubRolePolicy,
    Role,
    capabilities_for,
    is_authorized,
    parse_account_ids,
)

RID = "8c01cdaf-2bed-4529-af80-02625fb19f0b"
JOB = "b0f2f75d-8bb8-40f4-a4a9-5b434d7c7529"


def test_roles_are_based_on_verified_immutable_ids():
    policy = GitHubRolePolicy.from_config("42, 43", "99")
    assert policy.role_for(42) is Role.ADMIN
    assert policy.role_for(99) is Role.VIEWER
    assert policy.role_for(100) is None
    for untrusted in (True, False, "42", 42.0, -1, 0, None):
        assert policy.role_for(untrusted) is None


@pytest.mark.parametrize(
    "value", ["1,1", "1,", ",1", "01", "+1", "-1", "0", "1.0", "abc", "１", str(2**63)]
)
def test_invalid_config_is_rejected(value):
    with pytest.raises(ValueError):
        parse_account_ids(value)


def test_requires_nonoverlapping_admin_allowlist():
    assert parse_account_ids("") == frozenset()
    with pytest.raises(ValueError):
        GitHubRolePolicy.from_config("", "42")
    with pytest.raises(ValueError):
        GitHubRolePolicy.from_config("42", "42")
    with pytest.raises(ValueError):
        GitHubRolePolicy.from_config(",".join(str(n) for n in range(1, 102)))


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/"),
        ("GET", "/health"),
        ("GET", "/capabilities"),
        ("GET", "/auth/me"),
        ("GET", "/repositories"),
        ("GET", f"/repositories/{RID}"),
        ("HEAD", "/ui/style.css"),
        ("POST", f"/repositories/{RID}/search"),
        ("POST", "/auth/logout"),
    ],
)
def test_shared_routes_require_authentication(method, path):
    assert is_authorized(Role.ADMIN, method, path)
    assert is_authorized(Role.VIEWER, method, path)
    assert not is_authorized(None, method, path)
    assert not is_authorized("admin", method, path)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", f"/repositories/{RID}/ask"),
        ("POST", "/hosted-index/jobs"),
        ("GET", f"/hosted-index/jobs/{JOB}"),
        ("GET", "/docs"),
        ("GET", "/openapi.json"),
    ],
)
def test_viewers_cannot_spend_llm_or_indexing_quota(method, path):
    assert is_authorized(Role.ADMIN, method, path)
    assert not is_authorized(Role.VIEWER, method, path)
    assert not is_authorized(None, method, path)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", f"/repositories/{RID}"),
        ("POST", "/repositories"),
        ("POST", f"/repositories/{RID}/refresh"),
        ("GET", "/ui/../.env"),
        ("POST", f"/repositories/{RID}/search/"),
        ("GET", "/hosted-index/jobs/not-a-uuid"),
        ("GET", "/hosted-index/jobs"),
        ("POST", "/admin/grant-role"),
        ("PUT", f"/repositories/{RID}"),
        ("GET", "/auth/callback"),
    ],
)
def test_unknown_and_legacy_mutations_are_denied(method, path):
    for role in (None, Role.ADMIN, Role.VIEWER):
        assert not is_authorized(role, method, path)


def test_per_role_capabilities_never_override_feature_flags():
    assert capabilities_for(Role.ADMIN, ask_enabled=True, indexing_enabled=False) == {
        "ask_enabled": True,
        "indexing_enabled": False,
    }
    for role in (None, Role.VIEWER):
        assert capabilities_for(role, ask_enabled=True, indexing_enabled=True) == {
            "ask_enabled": False,
            "indexing_enabled": False,
        }


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/auth/access-requests"),
        ("POST", "/auth/access-requests/decision"),
    ],
)
def test_access_administration_is_exact_and_admin_only(method, path):
    assert is_authorized(Role.ADMIN, method, path)
    assert not is_authorized(Role.VIEWER, method, path)
    assert not is_authorized(None, method, path)
    assert not is_authorized(Role.ADMIN, method, path + "/extra")
