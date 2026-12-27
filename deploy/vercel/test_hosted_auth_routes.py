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
    }
    public_paths = {"/auth/sign-in", "/auth/login", "/auth/callback"}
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
