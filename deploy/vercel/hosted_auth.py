"""GitHub-only authentication or explicitly selected legacy Basic preview."""

from __future__ import annotations

import base64
import hashlib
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
      <a class="sign-in-link" href="/auth/login">
        Continue with GitHub
        <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
          <path d="M5 12h14m-6-6 6 6-6 6"/>
        </svg>
      </a>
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


def _sign_in_response(*, failed: bool = False) -> HTMLResponse:
    return security_headers(
        HTMLResponse(
            _SIGN_IN_HTML.replace(
                "<!--SIGN_IN_ERROR-->", _SIGN_IN_ERROR if failed else ""
            ),
            status_code=403 if failed else 200,
            headers={"Content-Security-Policy": _SIGN_IN_CSP},
        )
    )


def _sign_in_failed() -> Response:
    response = _sign_in_response(failed=True)
    _clear_binding(response)
    return response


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
    response = _sign_in_response()
    if token:
        clear_session_cookie(response)
    return response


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
