"""GitHub-only authentication or explicitly selected legacy Basic preview."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import logging
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, Field

if __package__:
    from . import hosted_access_requests as access
    from . import hosted_session_store as sessions
    from .hosted_github_oauth import (
        GitHubOAuthConfig,
        GitHubOAuthError,
        create_authorization_attempt,
        exchange_verified_code,
    )
    from .hosted_role_policy import GitHubRolePolicy, Role
else:
    import hosted_access_requests as access
    import hosted_session_store as sessions
    from hosted_github_oauth import (
        GitHubOAuthConfig,
        GitHubOAuthError,
        create_authorization_attempt,
        exchange_verified_code,
    )
    from hosted_role_policy import GitHubRolePolicy, Role


logger = logging.getLogger(__name__)

SESSION_COOKIE = "__Host-atlas_session"
BINDING_COOKIE = "__Host-atlas_oauth"
PUBLIC_AUTH_PATHS = frozenset(
    {"/auth/sign-in", "/auth/login", "/auth/request-access", "/auth/callback"}
)
ROUTER = APIRouter()
# The sign-in document is self-contained, so the public auth routes never need
# anonymous access to workspace assets. The static stylesheet and theme helper
# are allowed by exact CSP hashes, not by unsafe-inline.
_SIGN_IN_STYLE = """
* { box-sizing:border-box }
:root {
  color-scheme:light;
  --canvas:#f8f8fc; --surface:#fff; --ink:#211f31; --dim:#676478;
  --line:#e5e3ee; --violet:#6240ce; --primary:#6240ce;
  --primary-hover:#5131b6; --hover:#eeebf6; --soft:#efeaff;
  --focus:#9271ec; --error:#96223c; --error-bg:#fff1f4;
  --shadow:#38246a14;
}
:root[data-theme="dark"] {
  color-scheme:dark;
  --canvas:#171622; --surface:#222033; --ink:#f2eefb; --dim:#c1bacf;
  --line:#49435d; --violet:#c4b3ff; --primary:#6b46ce;
  --primary-hover:#5935b4; --hover:#302c43; --soft:#352950;
  --focus:#c4b3ff; --error:#ff9ab1; --error-bg:#412638;
  --shadow:#09081155;
}
body {
  margin:0; min-height:100vh; min-height:100dvh; display:flex;
  flex-direction:column; background:var(--canvas); color:var(--ink);
  font:15px/1.55 "Segoe UI",system-ui,sans-serif;
}
header {
  width:min(1120px,100%); margin:0 auto; padding:20px clamp(16px,4vw,38px);
  display:flex; align-items:center; justify-content:space-between; gap:12px;
}
.brand {
  display:flex; align-items:center; gap:10px; font-size:21px;
  font-weight:720; letter-spacing:-.75px;
}
.brand svg { width:32px; height:32px; flex:none }
#theme-toggle {
  font:inherit; font-size:14px; font-weight:550; color:var(--ink);
  display:inline-flex; gap:7px; align-items:center; min-height:40px;
  flex:none; border:1px solid var(--line); border-radius:9px;
  padding:8px 11px; background:transparent; white-space:nowrap; cursor:pointer;
}
#theme-toggle svg {
  width:18px; height:18px; fill:none; stroke:currentColor;
  stroke-width:1.7; stroke-linejoin:round;
}
#theme-toggle:hover { background:var(--hover) }
#theme-toggle[aria-pressed=true] { background:var(--soft); color:var(--violet) }
:focus-visible { outline:3px solid var(--focus); outline-offset:3px }
main { flex:1; display:grid; place-items:center; padding:24px 16px 48px }
.sign-in-card {
  width:min(100%,440px); border:1px solid var(--line); border-radius:24px;
  background:var(--surface); box-shadow:0 12px 42px var(--shadow);
  padding:clamp(24px,6vw,40px);
}
.badge {
  display:inline-block; background:var(--soft); color:var(--violet);
  border-radius:20px; padding:5px 10px; font-size:12px; font-weight:650;
}
h1 {
  font-size:clamp(27px,5vw,34px); letter-spacing:-.04em; line-height:1.18;
  margin:16px 0 10px; overflow-wrap:anywhere;
}
p { color:var(--dim); margin:0 0 22px }
.sign-in-link {
  display:flex; align-items:center; justify-content:center; gap:9px;
  min-height:48px; border-radius:12px; padding:12px 14px; font-weight:650;
  background:var(--primary); color:#fff; text-decoration:none; text-align:center;
}
.sign-in-link:hover { background:var(--primary-hover) }
.sign-in-link svg {
  flex:none; width:18px; height:18px; fill:none; stroke:currentColor;
  stroke-width:1.8; stroke-linecap:round; stroke-linejoin:round;
}
.request-link {
  display:flex; align-items:center; justify-content:center;
  min-height:44px; padding:10px 14px; margin-top:10px;
  border:1px solid var(--line); border-radius:12px; color:var(--violet);
  font-size:14px; font-weight:600; text-decoration:none; text-align:center;
}
.request-link:hover { background:var(--hover) }
.auth-requested {
  background:var(--soft); color:var(--ink); border-radius:10px;
  padding:12px; margin:0 0 18px; font-size:14px;
}
.auth-note {
  border-top:1px solid var(--line); padding-top:18px; margin:22px 0 0;
  font-size:13px;
}
.auth-error {
  background:var(--error-bg); color:var(--error); border-radius:10px;
  padding:12px; margin:0 0 18px; font-size:14px;
}
footer { text-align:center; color:var(--dim); font-size:12px; padding:0 20px 22px }
@media(max-width:360px) {
  #theme-toggle { justify-content:center; width:40px; padding:8px }
  #theme-toggle span { display:none }
}
"""
# Keep the cosmetic preference key and semantics aligned with client.js.
_SIGN_IN_SCRIPT = """
(() => {
  const key = "atlas.theme";
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  const readPreference = () => {
    try {
      const saved = localStorage.getItem(key);
      return saved === "light" || saved === "dark" ? saved : null;
    } catch { return null; }
  };
  let preference = readPreference();
  const current = () => preference ?? (media.matches ? "dark" : "light");
  const apply = () => {
    const theme = current();
    document.documentElement.dataset.theme = theme;
    document.getElementById("theme-toggle")?.setAttribute(
      "aria-pressed", String(theme === "dark")
    );
  };
  apply();
  document.addEventListener("DOMContentLoaded", () => {
    const toggle = document.getElementById("theme-toggle");
    apply();
    toggle.addEventListener("click", () => {
      preference = current() === "dark" ? "light" : "dark";
      try { localStorage.setItem(key, preference); } catch {}
      apply();
    });
  }, {once: true});
  media.addEventListener("change", () => {
    if (preference === null) apply();
  });
  window.addEventListener("storage", event => {
    if (event.key === key || event.key === null) {
      preference = readPreference();
      apply();
    }
  });
})();
"""


def _csp_hash(source: str) -> str:
    encoded = base64.b64encode(hashlib.sha256(source.encode("utf-8")).digest())
    return f"'sha256-{encoded.decode('ascii')}'"


_SIGN_IN_CSP = (
    f"default-src 'none'; style-src {_csp_hash(_SIGN_IN_STYLE)}; "
    f"script-src {_csp_hash(_SIGN_IN_SCRIPT)}; base-uri 'none'; "
    "form-action 'none'; object-src 'none'; frame-ancestors 'none'"
)
_SIGN_IN_HTML = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Sign in | Code Atlas</title>
  <style>{_SIGN_IN_STYLE}</style>
  <script>{_SIGN_IN_SCRIPT}</script>
</head>
<body>
  <header>
    <div class="brand">
      <svg viewBox="0 0 32 32" aria-hidden="true" focusable="false">
        <path d="M16 2 30 9 16 16 2 9Z" fill="#8262ed"/>
        <path d="M2 14 16 21 30 14M2 20 16 27 30 20" fill="none"
              stroke="#5935c9" stroke-width="3.5" stroke-linejoin="round"/>
      </svg>
      <span>Code Atlas</span>
    </div>
    <button id="theme-toggle" type="button" aria-label="Dark mode"
            aria-pressed="false" title="Toggle dark mode">
      <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
        <path d="M20.5 14A8.5 8.5 0 0 1 10 3.5 8.5 8.5 0 1 0 20.5 14Z"/>
      </svg><span>Dark mode</span>
    </button>
  </header>
  <main>
    <section class="sign-in-card" aria-labelledby="sign-in-title">
      <span class="badge">Invite-only workspace</span>
      <h1 id="sign-in-title">Welcome to Code Atlas</h1>
      <p>Explore repositories, search code, and get answers grounded in source.</p>
      <!--SIGN_IN_ERROR-->
      <!--ACCESS_REQUEST_STATUS-->
      <a class="sign-in-link" href="/auth/login">
        Continue with GitHub
        <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
          <path d="M5 12h14m-6-6 6 6-6 6"/>
        </svg>
      </a>
      <!--ACCESS_REQUEST_LINK-->
      <p class="auth-note">Sign in with your invited GitHub account.
        Code Atlas uses your public account identity; it never requests
        your GitHub password.</p>
    </section>
  </main>
  <footer>Code Atlas · Repository assistant</footer>
</body>
</html>"""
_SIGN_IN_ERROR = (
    '<p class="auth-error" role="alert">Sign-in was unsuccessful. Please try again.</p>'
)
_LOGIN_RATE_LIMIT = (
    '<p class="auth-error" role="alert">Too many sign-in attempts. '
    "Please wait a minute before trying again. If the limit persists, "
    "try after the next UTC hour.</p>"
)
_ACCESS_RATE_LIMIT = (
    '<p class="auth-error" role="alert">Too many access request attempts. '
    "Please wait a minute before trying again. If the limit persists, "
    "try after the next UTC hour.</p>"
)
_ACCESS_REQUEST_LINK = (
    '<a class="request-link" href="/auth/request-access">Request access with GitHub</a>'
)
_ACCESS_REQUEST_STATUS = (
    '<p class="auth-requested" role="status">'
    "Request received. If eligible, the owner will review it. "
    "Once your access is approved, sign in again with GitHub.</p>"
)
_POSITIVE_ID = re.compile(r"[1-9][0-9]{0,18}", re.ASCII)
_MAX_ID = 2**63 - 1


@dataclass(frozen=True, slots=True)
class AuthSettings:
    oauth: GitHubOAuthConfig
    roles: GitHubRolePolicy
    origin: str
    access_requests_enabled: bool = False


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
    return AuthSettings(
        oauth, roles, f"{parts.scheme}://{parts.netloc}", access.enabled()
    )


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


def _sign_in_response(
    *,
    failed: bool = False,
    show_request: bool = False,
    requested: bool = False,
    limited: Literal["signin", "access_request"] | None = None,
) -> HTMLResponse:
    error = (
        _LOGIN_RATE_LIMIT if limited == "signin"
        else _ACCESS_RATE_LIMIT if limited == "access_request"
        else _SIGN_IN_ERROR if failed else ""
    )
    content = (
        _SIGN_IN_HTML.replace("<!--SIGN_IN_ERROR-->", error)
        .replace(
            "<!--ACCESS_REQUEST_STATUS-->", _ACCESS_REQUEST_STATUS if requested else ""
        )
        .replace(
            "<!--ACCESS_REQUEST_LINK-->",
            _ACCESS_REQUEST_LINK if show_request and not requested else "",
        )
    )
    return security_headers(
        HTMLResponse(
            content,
            status_code=429 if limited else 403 if failed else 200,
            headers={"Content-Security-Policy": _SIGN_IN_CSP},
        )
    )


def _sign_in_failed(*, show_request: bool = False) -> Response:
    response = _sign_in_response(failed=True, show_request=show_request)
    _clear_binding(response)
    return response


def _request_received() -> Response:
    response = _sign_in_response(requested=True)
    _clear_binding(response)
    clear_session_cookie(response)
    return response


def _settings(request: Request) -> AuthSettings:
    return request.state.auth_settings


async def authenticated_identity(
    request: Request, settings: AuthSettings
) -> tuple[Role, int] | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    if settings.access_requests_enabled:
        identity = await run_in_threadpool(sessions.get_session_identity, token)
        if identity is None:
            return None
        account_id, dynamic_viewer = identity
    else:
        account_id = await run_in_threadpool(sessions.get_session_account, token)
        if account_id is None:
            return None
        dynamic_viewer = False
    role = settings.roles.role_for(account_id)
    if dynamic_viewer:
        # The database verified approval and generation. A dynamic token is
        # never a source of admin privilege, even if an allowlist changes.
        if role is not Role.ADMIN:
            return Role.VIEWER, account_id
    elif role is not None:
        return role, account_id
    await run_in_threadpool(sessions.revoke_session, token)
    return None


@ROUTER.get("/auth/sign-in", include_in_schema=False)
async def sign_in_page(request: Request):
    # A signed-in browser revisiting the sign-in URL should see its workspace.
    # Anonymous requests do not touch the session store.
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        try:
            identity = await authenticated_identity(request, _settings(request))
        except sessions.SessionStoreUnavailable:
            return unavailable()
        if identity is not None:
            return security_headers(RedirectResponse("/", status_code=303))
    response = _sign_in_response(
        show_request=_settings(request).access_requests_enabled
    )
    if token:
        clear_session_cookie(response)
    return response


@lru_cache(maxsize=3)
def _report_client_source(source: str) -> None:
    """Fixed, low-volume classification only; never log an address or HMAC."""
    if source == "fallback":
        logger.warning("oauth_client_admission_source=fallback")
    else:
        logger.info("oauth_client_admission_source=%s", source)


def _client_quota_key(request: Request, secret: str) -> bytes:
    """HMAC a platform-derived IPv4 address or IPv6 /64; never store raw IPs."""
    # Only trust Vercel's overwritten edge header in the Vercel runtime.
    # Duplicate, malformed, absent, and non-Vercel inputs share one bucket.
    values = request.headers.getlist("x-forwarded-for")
    identity = b"unknown"
    source = "fallback"
    if os.getenv("VERCEL") == "1" and len(values) == 1:
        value = values[0]
        if len(value) <= 45 and "%" not in value:
            try:
                address = ipaddress.ip_address(value)
                if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                    address = address.ipv4_mapped
                if isinstance(address, ipaddress.IPv4Address):
                    identity = b"ipv4:" + address.packed
                    source = "ipv4"
                else:
                    network = ipaddress.IPv6Network((address, 64), strict=False)
                    identity = b"ipv6-64:" + network.network_address.packed
                    source = "ipv6"
            except ValueError:
                pass
    _report_client_source(source)
    return hmac.new(
        secret.encode("utf-8"), b"code-atlas/oauth-client/v1\0" + identity,
        hashlib.sha256,
    ).digest()


def _start_oauth(
    request: Request, settings: AuthSettings,
    purpose: Literal["signin", "access_request"],
):
    try:
        attempt = create_authorization_attempt(settings.oauth)
        binding = sessions.new_browser_binding()
        kwargs = {}
        if settings.access_requests_enabled:
            kwargs["purpose"] = purpose
        if sessions.client_limits_enabled():
            kwargs["client_key"] = _client_quota_key(
                request, settings.oauth.client_secret
            )
        sessions.store_oauth_state(
            attempt.state, binding, attempt.code_verifier, **kwargs
        )
    except sessions.SessionStoreRateLimited:
        return _sign_in_response(
            show_request=settings.access_requests_enabled, limited=purpose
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


@ROUTER.get("/auth/login", include_in_schema=False)
def start_login(request: Request):
    site = request.headers.get("sec-fetch-site")
    if site is not None and site not in {"same-origin", "none"}:
        # External links reach the branded page without consuming a login slot.
        return security_headers(RedirectResponse("/auth/sign-in", status_code=303))
    return _start_oauth(request, _settings(request), "signin")


@ROUTER.get("/auth/request-access", include_in_schema=False)
def start_access_request(request: Request):
    settings = _settings(request)
    if not settings.access_requests_enabled:
        return security_headers(
            JSONResponse(
                {"detail": "Access requests are not enabled."}, status_code=404
            )
        )
    # Prevent cross-site browser navigation from silently initiating an
    # access request through an already-consented GitHub session. Typed URLs
    # (none) and clients without Fetch Metadata remain compatible; the state
    # and browser binding are still required.
    site = request.headers.get("sec-fetch-site")
    if site is not None and site not in {"same-origin", "none"}:
        return security_headers(
            JSONResponse({"detail": "Invalid request origin."}, status_code=403)
        )
    # Intent is bound to the one-use OAuth state at initiation, not read from
    # any user-controlled callback query parameter.
    return _start_oauth(request, settings, "access_request")


@ROUTER.get("/auth/callback", include_in_schema=False)
def finish_login(request: Request):
    settings = _settings(request)
    state = request.query_params.getlist("state")
    code = request.query_params.getlist("code")
    binding = request.cookies.get(BINDING_COOKIE)

    def failed():
        return _sign_in_failed(show_request=settings.access_requests_enabled)

    if len(state) != 1 or not binding:
        return failed()
    try:
        if settings.access_requests_enabled:
            attempt = sessions.consume_oauth_attempt(state[0], binding)
            if attempt is None:
                return failed()
            verifier, purpose = attempt
        else:
            verifier = sessions.consume_oauth_state(state[0], binding)
            purpose = "signin"
        if (
            not verifier
            or purpose not in {"signin", "access_request"}
            or len(code) != 1
            or request.query_params.get("error")
        ):
            return failed()
        identity = exchange_verified_code(
            settings.oauth, code=code[0], code_verifier=verifier
        )
        static_role = settings.roles.role_for(identity.account_id)
        if purpose == "access_request":
            if not settings.access_requests_enabled:
                return failed()
            # Request flow never issues a session, including for already
            # recognized accounts. Existing allowlists need no request row.
            if static_role is None:
                access.request_access(identity.account_id, identity.login)
            sessions.revoke_session(request.cookies.get(SESSION_COOKIE))
            return _request_received()
        dynamic = static_role is None
        if dynamic and not settings.access_requests_enabled:
            return failed()
        # A new login must not preserve a prior session token. Dynamic session
        # insertion rechecks approval and generation transactionally.
        sessions.revoke_session(request.cookies.get(SESSION_COOKIE))
        if dynamic:
            token = sessions.create_session(identity.account_id, dynamic_viewer=True)
        else:
            token = sessions.create_session(identity.account_id)
    except GitHubOAuthError:
        return failed()
    except sessions.DynamicViewerDenied:
        return clear_session_cookie(failed())
    except access.AccessRequestRateLimited:
        response = security_headers(
            JSONResponse(
                {"detail": "Access request daily limit reached. Try again later."},
                status_code=429,
            )
        )
        _clear_binding(response)
        return response
    except access.AccessRequestCapacity:
        response = security_headers(
            JSONResponse(
                {"detail": "Access request capacity reached. Try again later."},
                status_code=429,
            )
        )
        _clear_binding(response)
        return response
    except (
        sessions.SessionStoreUnavailable,
        sessions.SessionStoreCapacity,
        access.AccessRequestConflict,
        access.AccessRequestsDisabled,
    ):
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
    result = {
        "role": request.state.hosted_role.value,
        "session": request.state.hosted_session,
    }
    if (
        request.state.hosted_role is Role.ADMIN
        and request.state.hosted_session
        and _settings(request).access_requests_enabled
    ):
        result["access_requests_enabled"] = True
    return result


class AccessDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    account_id: str = Field(min_length=1, max_length=19)
    decision: Literal["approve", "reject", "revoke"]
    expected_revision: str = Field(min_length=1, max_length=19)


def _positive_decimal(value: str) -> int:
    if not _POSITIVE_ID.fullmatch(value):
        raise HTTPException(422, "Invalid access request identifier.")
    parsed = int(value)
    if parsed > _MAX_ID:
        raise HTTPException(422, "Invalid access request identifier.")
    return parsed


def _access_admin(request: Request) -> tuple[AuthSettings, int]:
    settings = _settings(request)
    if not settings.access_requests_enabled:
        raise HTTPException(404, "Access requests are not enabled.")
    principal = request.state.hosted_principal_id
    if (
        request.state.hosted_role is not Role.ADMIN
        or not request.state.hosted_session
        or settings.roles.role_for(principal) is not Role.ADMIN
    ):
        raise HTTPException(403, "This action is not permitted.")
    return settings, principal


def _public_request_record(record: dict, settings: AuthSettings) -> dict:
    # Decimal strings retain full numeric GitHub/row revision IDs in JS.
    account_id = int(record["account_id"])
    return {
        key: record[key]
        for key in (
            "github_login",
            "status",
            "requested_at",
            "updated_at",
            "expires_at",
        )
    } | {
        "account_id": str(account_id),
        "revision": str(record["revision"]),
        "managed_by_config": settings.roles.role_for(account_id) is not None,
    }


@ROUTER.get("/auth/access-requests", include_in_schema=False)
def access_requests(request: Request):
    settings, _ = _access_admin(request)
    try:
        rows = access.list_access_requests()
    except (sessions.SessionStoreUnavailable, access.AccessRequestsDisabled):
        return unavailable()
    return {"requests": [_public_request_record(row, settings) for row in rows]}


@ROUTER.post("/auth/access-requests/decision", include_in_schema=False)
def access_decision(request: Request, body: AccessDecision):
    settings, admin_id = _access_admin(request)
    account_id = _positive_decimal(body.account_id)
    revision = _positive_decimal(body.expected_revision)
    if account_id == admin_id or settings.roles.role_for(account_id) is not None:
        raise HTTPException(403, "Configured accounts cannot be changed here.")
    try:
        result = access.decide_access_request(
            account_id, body.decision, expected_revision=revision, admin_id=admin_id
        )
    except access.AccessRequestConflict as exc:
        raise HTTPException(
            409, "Access request changed or cannot be decided. Refresh and retry."
        ) from exc
    except access.AccessRequestCapacity as exc:
        raise HTTPException(
            429, "Viewer capacity reached. Revoke a viewer before approving another."
        ) from exc
    except (sessions.SessionStoreUnavailable, access.AccessRequestsDisabled):
        return unavailable()
    return _public_request_record(result, settings)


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
