"""End-to-end hosted auth route tests using an isolated mocked identity provider."""

import base64
import hashlib
import importlib
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

ORIGIN = "https://atlas.example"
RID = "00000000-0000-0000-0000-000000000000"
STATE = "s" * 43
BINDING = "b" * 43
VERIFIER = "v" * 86
TOKEN = "t" * 43


@pytest.fixture
def hosted(monkeypatch):
    values = {
        "ATLAS_AUTH_MODE": "github",
        "ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED": "false",
        "ATLAS_AUTH_SESSION_EPOCH": "0123456789abcdef0123456789abcdef",
        "ATLAS_GITHUB_CLIENT_ID": "fixture-client",
        "ATLAS_GITHUB_CLIENT_SECRET": "fixture-secret",
        "ATLAS_GITHUB_CALLBACK_URL": ORIGIN + "/auth/callback",
        "ATLAS_GITHUB_ADMIN_IDS": "42",
        "ATLAS_GITHUB_VIEWER_IDS": "99",
        "ATLAS_AUTH_DATABASE_URL": "postgresql://atlas_auth:fixture@localhost/test",
        "ATLAS_PREVIEW_PASSWORD": "test-only",
        "ATLAS_ONNX_MODEL_DIR": "unused",
        "DATABASE_URL": "postgresql+psycopg://unused",
        "LANGFUSE_TRACING_ENABLED": "false",
        "ATLAS_HOSTED_ASK_ENABLED": "true",
        "GROQ_API_KEY": "fixture",
        "ATLAS_HOSTED_INDEX_ENABLED": "true",
        "ATLAS_INGEST_DATABASE_URL": "postgresql://unused",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    mod = importlib.import_module("deploy.vercel.app")
    session = mod.auth.sessions
    monkeypatch.setattr(session, "get_session_account", lambda token: None)
    with TestClient(mod.app, base_url=ORIGIN, follow_redirects=False) as client:
        yield mod, client


def test_github_only_does_not_accept_old_shared_password(hosted):
    _, client = hosted
    assert client.get("/").status_code == 303
    assert client.get("/auth/sign-in").status_code == 200
    assert client.get("/repositories", auth=("atlas", "test-only")).status_code == 401
    assert client.get("/capabilities").status_code == 401


def test_invalid_config_fails_closed(hosted, monkeypatch):
    _, client = hosted
    monkeypatch.delenv("ATLAS_GITHUB_CLIENT_SECRET")
    assert client.get("/auth/sign-in").status_code == 503
    assert client.get("/health", auth=("atlas", "test-only")).status_code == 503
    monkeypatch.setenv("ATLAS_AUTH_MODE", "invalid")
    assert client.get("/health").status_code == 503


def test_login_callback_session_and_logout(hosted, monkeypatch):
    mod, client = hosted
    session = mod.auth.sessions
    store = Mock()
    consume = Mock(side_effect=[VERIFIER, None])
    revoke = Mock()
    exchange = Mock(return_value=SimpleNamespace(account_id=42))
    monkeypatch.setattr(
        mod.auth,
        "create_authorization_attempt",
        lambda config: SimpleNamespace(
            authorization_url="https://github.com/login/oauth/authorize",
            state=STATE,
            code_verifier=VERIFIER,
        ),
    )
    monkeypatch.setattr(session, "new_browser_binding", lambda: BINDING)
    monkeypatch.setattr(session, "store_oauth_state", store)
    monkeypatch.setattr(session, "consume_oauth_state", consume)
    monkeypatch.setattr(session, "create_session", lambda account_id: TOKEN)
    monkeypatch.setattr(session, "get_session_account", lambda token: 42)
    monkeypatch.setattr(session, "revoke_session", revoke)
    monkeypatch.setattr(mod.auth, "exchange_verified_code", exchange)
    start = client.get("/auth/login")
    assert start.status_code == 303
    assert start.headers["location"].startswith("https://github.com/")
    cookie = start.headers["set-cookie"]
    assert all(value in cookie for value in ("Secure", "HttpOnly", "SameSite=lax"))
    store.assert_called_once_with(STATE, BINDING, VERIFIER)
    callback = client.get("/auth/callback", params={"state": STATE, "code": "code"})
    assert callback.status_code == 303 and callback.headers["location"] == "/"
    consume.assert_called_once_with(STATE, BINDING)
    exchange.assert_called_once()
    assert "__Host-atlas_session" in callback.headers["set-cookie"]
    assert client.get("/auth/me").json() == {"role": "admin", "session": True}
    # Browser-bound replay cannot exchange a code again.
    client.cookies.set(mod.auth.BINDING_COOKIE, BINDING)
    assert (
        client.get(
            "/auth/callback", params={"state": STATE, "code": "code"}
        ).status_code
        == 403
    )
    assert exchange.call_count == 1
    assert client.post("/auth/logout", json={}).status_code == 403
    logout = client.post("/auth/logout", json={}, headers={"Origin": ORIGIN})
    assert logout.status_code == 204
    revoke.assert_any_call(TOKEN)


def test_unknown_identity_cannot_create_session(hosted, monkeypatch):
    mod, client = hosted
    create = Mock()
    monkeypatch.setattr(
        mod.auth.sessions, "consume_oauth_state", lambda *args: VERIFIER
    )
    monkeypatch.setattr(mod.auth.sessions, "create_session", create)
    monkeypatch.setattr(
        mod.auth,
        "exchange_verified_code",
        lambda *args, **kwargs: SimpleNamespace(account_id=1234),
    )
    client.cookies.set(mod.auth.BINDING_COOKIE, BINDING)
    result = client.get("/auth/callback", params={"state": STATE, "code": "code"})
    assert result.status_code == 403
    create.assert_not_called()


def test_callback_rejects_duplicate_state_before_provider(hosted, monkeypatch):
    mod, client = hosted
    consume = Mock()
    monkeypatch.setattr(mod.auth.sessions, "consume_oauth_state", consume)
    client.cookies.set(mod.auth.BINDING_COOKIE, BINDING)
    assert client.get("/auth/callback?state=a&state=b&code=x").status_code == 403
    consume.assert_not_called()


@pytest.mark.parametrize("account_id", [42, 99])
def test_role_budget_csrf_and_spoofed_identity(hosted, monkeypatch, account_id):
    mod, client = hosted
    client.cookies.set(mod.auth.SESSION_COOKIE, TOKEN)
    monkeypatch.setattr(
        mod.auth.sessions, "get_session_account", lambda token: account_id
    )
    policy = Mock(side_effect=mod.HTTPException(429, "quota"))
    monkeypatch.setattr(mod, "hosted_search_policy", policy)
    headers = {"Origin": ORIGIN}
    body = {"query": "alpha", "user_id": "77e6bd39-9d47-4edc-a0f7-813ca86b001b"}
    base = f"/repositories/{RID}"
    assert client.post(base + "/search", json=body).status_code == 403
    assert (
        client.post(
            base + "/search", json=body, headers={"Origin": "https://evil.example"}
        ).status_code
        == 403
    )
    assert (
        client.post(base + "/search", content="a", headers=headers).status_code == 415
    )
    policy.assert_not_called()
    assert client.post(base + "/search", json=body, headers=headers).status_code == 429
    assert policy.call_args.kwargs["principal_id"] == account_id
    if account_id == 99:
        assert client.get("/capabilities").json() == {
            "ask_enabled": False,
            "indexing_enabled": False,
        }
        assert (
            client.post(
                base + "/ask", json={"question": "x"}, headers=headers
            ).status_code
            == 403
        )
        assert (
            client.post("/hosted-index/jobs", json={}, headers=headers).status_code
            == 403
        )
        assert client.get("/docs").status_code == 403
    else:
        assert client.get("/capabilities").json() == {
            "ask_enabled": True,
            "indexing_enabled": True,
        }
    assert client.delete(base).status_code == 403


def test_mode_and_session_epoch_must_be_explicit(hosted, monkeypatch):
    _, client = hosted
    monkeypatch.delenv("ATLAS_AUTH_MODE")
    assert client.get("/health", auth=("atlas", "test-only")).status_code == 503
    monkeypatch.setenv("ATLAS_AUTH_MODE", "transition")
    assert client.get("/health", auth=("atlas", "test-only")).status_code == 503
    monkeypatch.setenv("ATLAS_AUTH_MODE", "github")
    monkeypatch.delenv("ATLAS_AUTH_SESSION_EPOCH")
    assert client.get("/auth/sign-in").status_code == 503


def test_login_requires_canonical_host_before_state_creation(hosted, monkeypatch):
    mod, client = hosted
    store = Mock()
    monkeypatch.setattr(mod.auth.sessions, "store_oauth_state", store)
    response = client.get("/auth/login", headers={"Host": "preview.example"})
    assert response.status_code == 403
    assert "set-cookie" not in response.headers
    assert "location" not in response.headers
    store.assert_not_called()


def test_removed_account_revoked_and_logout_still_clears_cookie(hosted, monkeypatch):
    mod, client = hosted
    client.cookies.set(mod.auth.SESSION_COOKIE, TOKEN)
    monkeypatch.setattr(mod.auth.sessions, "get_session_account", lambda token: 99)
    revoke = Mock()
    monkeypatch.setattr(mod.auth.sessions, "revoke_session", revoke)
    monkeypatch.setenv("ATLAS_GITHUB_VIEWER_IDS", "")
    response = client.get("/repositories")
    assert response.status_code == 401
    assert "Max-Age=0" in response.headers["set-cookie"]
    revoke.assert_called_once_with(TOKEN)
    client.cookies.set(mod.auth.SESSION_COOKIE, TOKEN)
    assert (
        client.post(
            "/auth/logout", json={}, headers={"Origin": "https://other.example"}
        ).status_code
        == 403
    )
    response = client.post("/auth/logout", json={}, headers={"Origin": ORIGIN})
    assert response.status_code == 204
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert revoke.call_count == 2


def test_static_asset_mount_has_explicit_classification(hosted, monkeypatch):
    mod, client = hosted
    client.cookies.set(mod.auth.SESSION_COOKIE, TOKEN)
    monkeypatch.setattr(mod.auth.sessions, "get_session_account", lambda token: 99)
    for asset in ("app.js", "client.js", "style.css", "atlas.svg"):
        assert client.get(f"/ui/{asset}").status_code == 200
    assert client.get("/ui/unknown.js").status_code == 403


def test_login_rate_limit_blocks_redirect_without_inaccurate_retry(hosted, monkeypatch):
    mod, client = hosted
    limited = Mock(side_effect=mod.auth.sessions.SessionStoreRateLimited("limited"))
    monkeypatch.setattr(mod.auth.sessions, "store_oauth_state", limited)
    result = client.get("/auth/login")
    assert result.status_code == 429
    assert "retry-after" not in result.headers
    assert "location" not in result.headers
    assert "set-cookie" not in result.headers
    limited.assert_called_once()


def test_actual_route_inventory_is_explicitly_classified(hosted):
    mod, _ = hosted
    routes = set()
    for route in [*mod.app.routes, *mod.auth.ROUTER.routes]:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if path and methods:
            routes.update((method, path) for method in methods)
    shared = {
        ("GET", "/"),
        ("GET", "/health"),
        ("GET", "/repositories"),
        ("GET", "/repositories/{repository_id}"),
        ("POST", "/repositories/{repository_id}/search"),
        ("GET", "/capabilities"),
        ("GET", "/auth/me"),
        ("POST", "/auth/logout"),
    }
    admin = {
        ("GET", "/docs"),
        ("HEAD", "/docs"),
        ("GET", "/openapi.json"),
        ("HEAD", "/openapi.json"),
        ("POST", "/repositories/{repository_id}/ask"),
        ("POST", "/hosted-index/jobs"),
        ("GET", "/hosted-index/jobs/{job_id}"),
        ("GET", "/auth/access-requests"),
        ("POST", "/auth/access-requests/decision"),
    }
    public_paths = {
        "/auth/sign-in",
        "/auth/login",
        "/auth/request-access",
        "/auth/callback",
    }
    assert mod.auth.PUBLIC_AUTH_PATHS == public_paths
    public = {("GET", path) for path in public_paths}
    blocked = {
        ("GET", "/docs/oauth2-redirect"),
        ("HEAD", "/docs/oauth2-redirect"),
        ("GET", "/redoc"),
        ("HEAD", "/redoc"),
        ("POST", "/repositories"),
        ("POST", "/repositories/{repository_id}/refresh"),
        ("DELETE", "/repositories/{repository_id}"),
    }
    assert routes == shared | admin | public | blocked
    for method, template in routes:
        path = template.replace("{repository_id}", RID).replace("{job_id}", RID)
        assert mod.is_authorized(mod.Role.VIEWER, method, path) == (
            (method, template) in shared
        )
        assert mod.is_authorized(mod.Role.ADMIN, method, path) == (
            (method, template) in shared | admin
        )
        assert not mod.is_authorized(None, method, path)


def test_sign_in_styles_and_script_are_hash_restricted(hosted):
    _, client = hosted
    page = client.get("/auth/sign-in")
    failed = client.get("/auth/callback")
    assert page.status_code == 200 and failed.status_code == 403
    for response in (page, failed):
        csp = response.headers["content-security-policy"]
        assert "default-src 'none'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "'unsafe-inline'" not in csp
        for tag, directive in (("style", "style-src"), ("script", "script-src")):
            content = re.search(
                rf"<{tag}>(.*?)</{tag}>", response.text, re.DOTALL
            ).group(1)
            encoded = base64.b64encode(
                hashlib.sha256(content.encode("utf-8")).digest()
            ).decode("ascii")
            assert f"{directive} 'sha256-{encoded}'" in csp
        assert 'href="/auth/login"' in response.text
        assert 'aria-label="Dark mode"' in response.text
        assert "Welcome to Code Atlas" in response.text
        assert "/ui/" not in response.text  # No public workspace assets required.
    assert 'role="alert"' not in page.text
    assert 'role="alert"' in failed.text


def test_sign_in_redirects_only_valid_invited_session(hosted, monkeypatch):
    mod, client = hosted
    account = Mock(return_value=42)
    revoke = Mock()
    monkeypatch.setattr(mod.auth.sessions, "get_session_account", account)
    monkeypatch.setattr(mod.auth.sessions, "revoke_session", revoke)

    assert client.get("/auth/sign-in").status_code == 200
    account.assert_not_called()
    client.cookies.set(mod.auth.SESSION_COOKIE, TOKEN)
    result = client.get("/auth/sign-in")
    assert result.status_code == 303 and result.headers["location"] == "/"
    account.assert_called_once_with(TOKEN)
    revoke.assert_not_called()

    account.return_value = None
    result = client.get("/auth/sign-in")
    assert result.status_code == 200
    assert "location" not in result.headers
    assert "Max-Age=0" in result.headers["set-cookie"]

    client.cookies.set(mod.auth.SESSION_COOKIE, TOKEN)
    account.return_value = 1234
    result = client.get("/auth/sign-in")
    assert result.status_code == 200
    assert "Max-Age=0" in result.headers["set-cookie"]
    revoke.assert_called_once_with(TOKEN)


def test_sign_in_with_session_store_unavailable_fails_closed(hosted, monkeypatch):
    mod, client = hosted
    client.cookies.set(mod.auth.SESSION_COOKIE, TOKEN)
    lookup = Mock(side_effect=mod.auth.sessions.SessionStoreUnavailable("fixture"))
    monkeypatch.setattr(mod.auth.sessions, "get_session_account", lookup)
    result = client.get("/auth/sign-in")
    assert result.status_code == 503
    assert "location" not in result.headers
    assert result.json() == {"detail": "Authentication service unavailable."}


def test_access_requests_disabled_preserves_legacy_auth(hosted, monkeypatch):
    mod, client = hosted
    initiation = Mock()
    monkeypatch.setattr(mod.auth.sessions, "store_oauth_state", initiation)
    assert "Request access with GitHub" not in client.get("/auth/sign-in").text
    assert client.get("/auth/request-access").status_code == 404
    initiation.assert_not_called()
    client.cookies.set(mod.auth.SESSION_COOKIE, TOKEN)
    monkeypatch.setattr(mod.auth.sessions, "get_session_account", lambda token: 42)
    assert client.get("/auth/me").json() == {"role": "admin", "session": True}
    records = Mock()
    monkeypatch.setattr(mod.auth.access, "list_access_requests", records)
    assert client.get("/auth/access-requests").status_code == 404
    records.assert_not_called()


@pytest.fixture
def access_hosted(hosted, monkeypatch):
    mod, client = hosted
    monkeypatch.setenv("ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED", "true")
    monkeypatch.setattr(mod.auth.sessions, "get_session_identity", lambda token: None)
    return mod, client


def test_request_intent_is_bound_to_one_use_state_and_never_creates_session(
    access_hosted, monkeypatch
):
    mod, client = access_hosted
    sessions = mod.auth.sessions
    store = Mock()
    consume = Mock(side_effect=[(VERIFIER, "access_request"), None])
    submit = Mock()
    exchange = Mock(return_value=SimpleNamespace(account_id=1234, login="requester"))
    create = Mock()
    monkeypatch.setattr(
        mod.auth,
        "create_authorization_attempt",
        lambda config: SimpleNamespace(
            authorization_url="https://github.com/login/oauth/authorize",
            state=STATE,
            code_verifier=VERIFIER,
        ),
    )
    monkeypatch.setattr(sessions, "new_browser_binding", lambda: BINDING)
    monkeypatch.setattr(sessions, "store_oauth_state", store)
    monkeypatch.setattr(sessions, "consume_oauth_attempt", consume)
    monkeypatch.setattr(sessions, "create_session", create)
    monkeypatch.setattr(sessions, "revoke_session", Mock())
    monkeypatch.setattr(mod.auth, "exchange_verified_code", exchange)
    monkeypatch.setattr(mod.auth.access, "request_access", submit)
    assert "Request access with GitHub" in client.get("/auth/sign-in").text
    started = client.get("/auth/request-access?purpose=signin")
    assert started.status_code == 303
    store.assert_called_once_with(STATE, BINDING, VERIFIER, purpose="access_request")
    result = client.get(
        "/auth/callback", params={"state": STATE, "code": "code", "purpose": "signin"}
    )
    assert result.status_code == 200
    assert "Request received. If eligible" in result.text
    assert "Request access with GitHub" not in result.text
    assert "Max-Age=0" in result.headers["set-cookie"]
    submit.assert_called_once_with(1234, "requester")
    create.assert_not_called()
    assert client.get("/").status_code == 303
    assert client.get("/auth/me").status_code == 401
    client.cookies.set(mod.auth.BINDING_COOKIE, BINDING)
    replay = client.get("/auth/callback", params={"state": STATE, "code": "code"})
    assert replay.status_code == 403
    assert exchange.call_count == 1


def test_ordinary_signin_cannot_create_pending_request_via_callback_query(
    access_hosted, monkeypatch
):
    mod, client = access_hosted
    sessions = mod.auth.sessions
    submit = Mock()
    create = Mock(side_effect=sessions.DynamicViewerDenied("not approved"))
    monkeypatch.setattr(
        sessions, "consume_oauth_attempt", lambda *args: (VERIFIER, "signin")
    )
    monkeypatch.setattr(
        mod.auth,
        "exchange_verified_code",
        lambda *args, **kwargs: SimpleNamespace(account_id=1234, login="requester"),
    )
    monkeypatch.setattr(sessions, "revoke_session", Mock())
    monkeypatch.setattr(sessions, "create_session", create)
    monkeypatch.setattr(mod.auth.access, "request_access", submit)
    client.cookies.set(mod.auth.BINDING_COOKIE, BINDING)
    result = client.get(
        "/auth/callback",
        params={"state": STATE, "code": "code", "purpose": "access_request"},
    )
    assert result.status_code == 403
    create.assert_called_once_with(1234, dynamic_viewer=True)
    submit.assert_not_called()
    assert client.get("/auth/me").status_code == 401


def test_request_flow_for_static_account_has_no_record_or_session(
    access_hosted, monkeypatch
):
    mod, client = access_hosted
    submit = Mock()
    create = Mock()
    monkeypatch.setattr(
        mod.auth.sessions,
        "consume_oauth_attempt",
        lambda *args: (VERIFIER, "access_request"),
    )
    monkeypatch.setattr(
        mod.auth,
        "exchange_verified_code",
        lambda *args, **kwargs: SimpleNamespace(account_id=42, login="owner"),
    )
    monkeypatch.setattr(mod.auth.sessions, "revoke_session", Mock())
    monkeypatch.setattr(mod.auth.sessions, "create_session", create)
    monkeypatch.setattr(mod.auth.access, "request_access", submit)
    client.cookies.set(mod.auth.BINDING_COOKIE, BINDING)
    result = client.get("/auth/callback", params={"state": STATE, "code": "code"})
    assert result.status_code == 200
    submit.assert_not_called()
    create.assert_not_called()


def test_dynamic_viewer_login_and_no_admin_elevation(access_hosted, monkeypatch):
    mod, client = access_hosted
    sessions = mod.auth.sessions
    create = Mock(return_value=TOKEN)
    monkeypatch.setattr(
        sessions, "consume_oauth_attempt", lambda *args: (VERIFIER, "signin")
    )
    monkeypatch.setattr(
        mod.auth,
        "exchange_verified_code",
        lambda *args, **kwargs: SimpleNamespace(account_id=1234, login="approved"),
    )
    monkeypatch.setattr(sessions, "revoke_session", Mock())
    monkeypatch.setattr(sessions, "create_session", create)
    client.cookies.set(mod.auth.BINDING_COOKIE, BINDING)
    result = client.get("/auth/callback", params={"state": STATE, "code": "code"})
    assert result.status_code == 303
    create.assert_called_once_with(1234, dynamic_viewer=True)
    monkeypatch.setattr(sessions, "get_session_identity", lambda token: (1234, True))
    assert client.get("/auth/me").json() == {"role": "viewer", "session": True}
    assert client.get("/capabilities").json() == {
        "ask_enabled": False,
        "indexing_enabled": False,
    }
    assert client.get("/auth/access-requests").status_code == 403
    assert (
        client.post(
            "/auth/access-requests/decision", json={}, headers={"Origin": ORIGIN}
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/repositories/{RID}/ask",
            json={"question": "x"},
            headers={"Origin": ORIGIN},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/hosted-index/jobs", json={}, headers={"Origin": ORIGIN}
        ).status_code
        == 403
    )
    # A later administrator allowlist entry must never elevate a dynamic token.
    monkeypatch.setenv("ATLAS_GITHUB_ADMIN_IDS", "42,1234")
    assert client.get("/auth/me").status_code == 401
    sessions.revoke_session.assert_any_call(TOKEN)


def _request_record(account_id=1234, revision="9223372036854775806", status="pending"):
    return {
        "account_id": account_id,
        "github_login": "requester",
        "revision": revision,
        "status": status,
        "requested_at": "2026-12-27T00:00:00+00:00",
        "updated_at": "2026-12-27T00:00:00+00:00",
        "expires_at": None,
        "decided_by": 42,
        "private_fixture": "not exposed",
    }


def test_admin_access_decisions_require_actor_origin_revision_and_exact_id(
    access_hosted, monkeypatch
):
    mod, client = access_hosted
    sessions = mod.auth.sessions
    client.cookies.set(mod.auth.SESSION_COOKIE, TOKEN)
    monkeypatch.setattr(sessions, "get_session_identity", lambda token: (42, False))
    large_id = "9223372036854775807"
    records = Mock(return_value=[_request_record(int(large_id)), _request_record(99)])
    decide = Mock(
        return_value=_request_record(int(large_id), "9223372036854775807", "approved")
    )
    monkeypatch.setattr(mod.auth.access, "list_access_requests", records)
    monkeypatch.setattr(mod.auth.access, "decide_access_request", decide)
    assert client.get("/auth/me").json() == {
        "role": "admin",
        "session": True,
        "access_requests_enabled": True,
    }
    rows = client.get("/auth/access-requests").json()["requests"]
    assert rows[0]["account_id"] == large_id
    assert rows[0]["revision"] == "9223372036854775806"
    assert rows[0]["managed_by_config"] is False
    assert rows[1]["managed_by_config"] is True
    assert "private_fixture" not in rows[0] and "decided_by" not in rows[0]
    body = {
        "account_id": large_id,
        "decision": "approve",
        "expected_revision": "9223372036854775806",
    }
    path = "/auth/access-requests/decision"
    assert client.post(path, json=body).status_code == 403
    assert (
        client.post(
            path, json=body, headers={"Origin": "https://evil.example"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            path, json={**body, "admin_id": "42"}, headers={"Origin": ORIGIN}
        ).status_code
        == 422
    )
    for invalid in ("42", "99"):
        assert (
            client.post(
                path, json={**body, "account_id": invalid}, headers={"Origin": ORIGIN}
            ).status_code
            == 403
        )
    assert (
        client.post(
            path, json={**body, "account_id": 1234}, headers={"Origin": ORIGIN}
        ).status_code
        == 422
    )
    decide.assert_not_called()
    result = client.post(path, json=body, headers={"Origin": ORIGIN})
    assert result.status_code == 200
    assert result.json()["status"] == "approved"
    decide.assert_called_once_with(
        int(large_id), "approve", expected_revision=9223372036854775806, admin_id=42
    )
    decide.side_effect = mod.auth.access.AccessRequestConflict("stale")
    assert client.post(path, json=body, headers={"Origin": ORIGIN}).status_code == 409


@pytest.mark.parametrize("site", ["cross-site", "same-site", "invalid"])
def test_cross_site_access_request_does_not_start_oauth(
    site, access_hosted, monkeypatch
):
    mod, client = access_hosted
    initiation = Mock()
    monkeypatch.setattr(mod.auth.sessions, "store_oauth_state", initiation)
    result = client.get("/auth/request-access", headers={"Sec-Fetch-Site": site})
    assert result.status_code == 403
    assert "location" not in result.headers
    initiation.assert_not_called()


def test_access_request_quota_returns_429_without_session(access_hosted, monkeypatch):
    mod, client = access_hosted
    create = Mock()
    monkeypatch.setattr(
        mod.auth.sessions,
        "consume_oauth_attempt",
        lambda *args: (VERIFIER, "access_request"),
    )
    monkeypatch.setattr(
        mod.auth,
        "exchange_verified_code",
        lambda *args, **kwargs: SimpleNamespace(account_id=1234, login="requester"),
    )
    monkeypatch.setattr(
        mod.auth.access,
        "request_access",
        Mock(side_effect=mod.auth.access.AccessRequestRateLimited("fixture")),
    )
    monkeypatch.setattr(mod.auth.sessions, "create_session", create)
    client.cookies.set(mod.auth.BINDING_COOKIE, BINDING)
    result = client.get("/auth/callback", params={"state": STATE, "code": "code"})
    assert result.status_code == 429
    assert "Max-Age=0" in result.headers["set-cookie"]
    create.assert_not_called()

@pytest.mark.parametrize("route,purpose", [
    ("/auth/login", "signin"),
    ("/auth/request-access", "access_request"),
])
def test_client_quota_uses_verified_edge_source(
    access_hosted, monkeypatch, route, purpose
):
    mod, client = access_hosted
    monkeypatch.setenv("ATLAS_HOSTED_CLIENT_LIMITS_ENABLED", "true")
    monkeypatch.setenv("VERCEL", "1")
    store = Mock()
    monkeypatch.setattr(mod.auth.sessions, "store_oauth_state", store)
    for ip in ("192.0.2.1", "::ffff:192.0.2.1", "192.0.2.2"):
        assert client.get(route, headers={
            "x-forwarded-for": ip, "sec-fetch-site": "same-origin",
            "x-real-ip": "198.51.100.99",
        }).status_code == 303
    keys = [c.kwargs["client_key"] for c in store.call_args_list]
    assert keys[0] == keys[1] != keys[2]
    assert all(isinstance(k, bytes) and len(k) == 32 for k in keys)
    assert all(c.kwargs["purpose"] == purpose for c in store.call_args_list)


def test_ipv6_prefix_and_untrusted_headers(access_hosted, monkeypatch):
    mod, client = access_hosted
    monkeypatch.setenv("ATLAS_HOSTED_CLIENT_LIMITS_ENABLED", "true")
    monkeypatch.setenv("VERCEL", "1")
    store = Mock()
    monkeypatch.setattr(mod.auth.sessions, "store_oauth_state", store)
    for headers in [
        {"x-forwarded-for": "2001:db8:abcd:1::1"},
        {"x-forwarded-for": "2001:db8:abcd:1::2"},
        {"x-forwarded-for": "2001:db8:abcd:2::1"},
        {},
        {"x-forwarded-for": "192.0.2.1, 192.0.2.2"},
        {"x-real-ip": "192.0.2.3"},
        {"x-forwarded-for": "fe80::1%scope"},
    ]:
        assert client.get("/auth/login", headers=headers).status_code == 303
    keys = [c.kwargs["client_key"] for c in store.call_args_list]
    assert keys[0] == keys[1] != keys[2]
    assert keys[3] == keys[4] == keys[5] == keys[6]
    monkeypatch.delenv("VERCEL")
    assert client.get("/auth/login", headers={
        "x-forwarded-for": "192.0.2.1",
    }).status_code == 303
    assert store.call_args.kwargs["client_key"] == keys[3]


def test_cross_site_login_does_not_consume_quota(hosted, monkeypatch):
    mod, client = hosted
    store = Mock()
    monkeypatch.setattr(mod.auth.sessions, "store_oauth_state", store)
    result = client.get("/auth/login", headers={"sec-fetch-site": "cross-site"})
    assert result.status_code == 303
    assert result.headers["location"] == "/auth/sign-in"
    assert "set-cookie" not in result.headers
    store.assert_not_called()


@pytest.mark.parametrize("route,message", [
    ("/auth/login", "Too many sign-in attempts"),
    ("/auth/request-access", "Too many access request attempts"),
])
def test_oauth_limit_shows_branded_retry_page(
    access_hosted, monkeypatch, route, message
):
    mod, client = access_hosted
    monkeypatch.setattr(
        mod.auth.sessions, "store_oauth_state",
        Mock(side_effect=mod.auth.sessions.SessionStoreRateLimited("limited")),
    )
    result = client.get(route)
    assert result.status_code == 429
    assert result.headers["content-type"].startswith("text/html")
    assert message in result.text
    assert "Request access with GitHub" in result.text
    assert "role=\"alert\"" in result.text
    assert "unsafe-inline" not in result.headers["content-security-policy"]
    assert "retry-after" not in result.headers
    assert "location" not in result.headers
    assert "set-cookie" not in result.headers


def test_api_docs_link_hidden_until_role_resolved():
    from pathlib import Path

    markup = Path(__file__).with_name("index.html").read_text(encoding="utf-8")
    assert 'id="apiDocs" hidden href="/docs"' in markup


def test_client_source_diagnostics_are_bounded_and_redacted(
    access_hosted, monkeypatch, caplog
):
    mod, client = access_hosted
    monkeypatch.setenv("ATLAS_HOSTED_CLIENT_LIMITS_ENABLED", "true")
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setattr(mod.auth.sessions, "store_oauth_state", Mock())
    mod.auth._report_client_source.cache_clear()
    try:
        with caplog.at_level("INFO", logger=mod.auth.__name__):
            for headers in (
                {"x-forwarded-for": "192.0.2.1"},
                {"x-forwarded-for": "192.0.2.2"},
                {"x-forwarded-for": "2001:db8::1"},
                {},
                {},
            ):
                assert client.get("/auth/login", headers=headers).status_code == 303
        messages = [
            r.message for r in caplog.records
            if r.message.startswith("oauth_client_admission_source=")
        ]
        assert sorted(messages) == [
            "oauth_client_admission_source=fallback",
            "oauth_client_admission_source=ipv4",
            "oauth_client_admission_source=ipv6",
        ]
    finally:
        mod.auth._report_client_source.cache_clear()
