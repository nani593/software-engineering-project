"""GitHub-only authentication or explicitly selected legacy Basic preview."""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

if __package__:
    from . import hosted_session_store as sessions
    from .hosted_github_oauth import (
        GitHubOAuthConfig,
        GitHubOAuthError,
        create_authorization_attempt,
        exchange_verified_code,
    )
    from .hosted_role_policy import GitHubRolePolicy, Role
else:
    import hosted_session_store as sessions
    from hosted_github_oauth import (
        GitHubOAuthConfig,
        GitHubOAuthError,
        create_authorization_attempt,
        exchange_verified_code,
    )
    from hosted_role_policy import GitHubRolePolicy, Role


SESSION_COOKIE = "__Host-atlas_session"
BINDING_COOKIE = "__Host-atlas_oauth"
PUBLIC_AUTH_PATHS = frozenset({"/auth/sign-in", "/auth/login", "/auth/callback"})
ROUTER = APIRouter()
_SIGN_IN_HTML = """<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width">
<title>Code Atlas Sign In</title><body><main><h1>Code Atlas</h1>
<p>Sign in with your invited GitHub account.</p>
<a href="/auth/login">Continue with GitHub</a></main></body></html>
"""


@dataclass(frozen=True, slots=True)
class AuthSettings:
    oauth: GitHubOAuthConfig
    roles: GitHubRolePolicy
    origin: str


def auth_mode() -> str:
    mode = os.getenv("ATLAS_AUTH_MODE", "").strip()
    if mode not in {"basic", "github"}:
        raise ValueError("Invalid hosted authentication mode.")
    return mode


def auth_settings() -> AuthSettings:
    oauth = GitHubOAuthConfig(
        client_id=os.getenv("ATLAS_GITHUB_CLIENT_ID", ""),
        client_secret=os.getenv("ATLAS_GITHUB_CLIENT_SECRET", ""),
        callback_url=os.getenv("ATLAS_GITHUB_CALLBACK_URL", ""),
    )
    roles = GitHubRolePolicy.from_config(
        os.getenv("ATLAS_GITHUB_ADMIN_IDS", ""),
        os.getenv("ATLAS_GITHUB_VIEWER_IDS", ""),
    )
    if not os.getenv("ATLAS_AUTH_DATABASE_URL", "").strip():
        raise ValueError("Authentication database not configured.")
    try:
        sessions.session_epoch()
    except sessions.SessionStoreUnavailable as exc:
        raise ValueError("Authentication session epoch unavailable.") from exc
    parts = urlsplit(oauth.callback_url)
    return AuthSettings(oauth, roles, f"{parts.scheme}://{parts.netloc}")


def security_headers(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    return response


def unavailable() -> JSONResponse:
    return security_headers(
        JSONResponse({"detail": "Authentication service unavailable."}, status_code=503)
    )


def clear_session_cookie(response: Response) -> Response:
    response.delete_cookie(
        SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="lax"
    )
    return response


def _clear_binding(response: Response) -> None:
    response.delete_cookie(
        BINDING_COOKIE, path="/", secure=True, httponly=True, samesite="lax"
    )


def _sign_in_failed() -> Response:
    response = HTMLResponse(
        _SIGN_IN_HTML.replace(
            "<p>Sign in", "<p>Sign-in was unsuccessful. Please try again.</p><p>Sign in"
        ),
        status_code=403,
    )
    _clear_binding(response)
    return security_headers(response)


def _settings(request: Request) -> AuthSettings:
    return request.state.auth_settings


async def authenticated_identity(
    request: Request, settings: AuthSettings
) -> tuple[Role, int] | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    account_id = await run_in_threadpool(sessions.get_session_account, token)
    if account_id is None:
        return None
    role = settings.roles.role_for(account_id)
    if role is None:
        await run_in_threadpool(sessions.revoke_session, token)
        return None
    return role, account_id


@ROUTER.get("/auth/sign-in", include_in_schema=False)
def sign_in_page():
    return security_headers(HTMLResponse(_SIGN_IN_HTML))


@ROUTER.get("/auth/login", include_in_schema=False)
def start_login(request: Request):
    settings = _settings(request)
    try:
        attempt = create_authorization_attempt(settings.oauth)
        binding = sessions.new_browser_binding()
        sessions.store_oauth_state(attempt.state, binding, attempt.code_verifier)
    except sessions.SessionStoreRateLimited:
        return security_headers(
            JSONResponse(
                {"detail": "Login minute/hour limit reached. Try again later."},
                status_code=429,
            )
        )
    except (sessions.SessionStoreUnavailable, sessions.SessionStoreCapacity):
        return unavailable()
    response = RedirectResponse(attempt.authorization_url, status_code=303)
    response.set_cookie(
        BINDING_COOKIE,
        binding,
        max_age=sessions.OAUTH_STATE_TTL_SECONDS,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return security_headers(response)


@ROUTER.get("/auth/callback", include_in_schema=False)
def finish_login(request: Request):
    settings = _settings(request)
    state = request.query_params.getlist("state")
    code = request.query_params.getlist("code")
    binding = request.cookies.get(BINDING_COOKIE)
    if len(state) != 1 or not binding:
        return _sign_in_failed()
    try:
        verifier = sessions.consume_oauth_state(state[0], binding)
        if not verifier or len(code) != 1 or request.query_params.get("error"):
            return _sign_in_failed()
        identity = exchange_verified_code(
            settings.oauth, code=code[0], code_verifier=verifier
        )
        if settings.roles.role_for(identity.account_id) is None:
            return _sign_in_failed()
        # A new login must not preserve a prior session token.
        sessions.revoke_session(request.cookies.get(SESSION_COOKIE))
        token = sessions.create_session(identity.account_id)
    except GitHubOAuthError:
        return _sign_in_failed()
    except (sessions.SessionStoreUnavailable, sessions.SessionStoreCapacity):
        return unavailable()
    response = RedirectResponse("/", status_code=303)
    _clear_binding(response)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=sessions.SESSION_TTL_SECONDS,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return security_headers(response)


@ROUTER.get("/auth/me", include_in_schema=False)
def auth_me(request: Request):
    return {
        "role": request.state.hosted_role.value,
        "session": request.state.hosted_session,
    }


@ROUTER.post("/auth/logout", status_code=204, include_in_schema=False)
def logout(request: Request):
    try:
        sessions.revoke_session(request.cookies.get(SESSION_COOKIE))
    except sessions.SessionStoreUnavailable:
        return unavailable()
    response = Response(status_code=204)
    clear_session_cookie(response)
    _clear_binding(response)
    return security_headers(response)
