"""GitHub OAuth protocol client (not yet wired to hosted routes).

The callback must consume the one-time state with the browser binding before
calling `exchange_verified_code`. This module never saves provider tokens.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

import httpx

AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
TOKEN_URL = "https://github.com/login/oauth/access_token"
USER_URL = "https://api.github.com/user"
_CALLBACK_PATH = "/auth/callback"
_PKCE_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}", re.ASCII)
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DNS_HOST = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})+", re.ASCII)
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", re.ASCII)
_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{1,4096}", re.ASCII)
_MAX_ACCOUNT_ID = 2**63 - 1
_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_TOKEN_LIMIT = 16 * 1024
_USER_LIMIT = 64 * 1024


class GitHubOAuthError(RuntimeError):
    """Provider failure, safe for presentation without a raw response."""


def _failure() -> GitHubOAuthError:
    return GitHubOAuthError("GitHub sign-in failed.")


def _visible_ascii(value: object, max_length: int) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= max_length
        and all("!" <= character <= "~" for character in value)
    )


def _valid_callback(url: object) -> bool:
    if not _visible_ascii(url, 2048):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return (
            len(host) <= 253
            and _DNS_HOST.fullmatch(host) is not None
            and url == f"https://{host}{_CALLBACK_PATH}"
        )
    except ValueError:
        return False


@dataclass(frozen=True, slots=True)
class GitHubOAuthConfig:
    client_id: str
    client_secret: str = field(repr=False)
    callback_url: str

    def __post_init__(self) -> None:
        if not _visible_ascii(self.client_id, 256) or not _visible_ascii(
            self.client_secret, 512
        ):
            raise ValueError("Invalid GitHub OAuth credentials.")
        if not _valid_callback(self.callback_url):
            raise ValueError(
                "GitHub OAuth callback must be a fixed HTTPS /auth/callback URL."
            )


@dataclass(frozen=True, slots=True)
class OAuthAttempt:
    authorization_url: str = field(repr=False)
    state: str = field(repr=False)
    code_verifier: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class VerifiedGitHubIdentity:
    account_id: int
    login: str


def create_authorization_attempt(config: GitHubOAuthConfig) -> OAuthAttempt:
    """Generate independent OAuth state and PKCE S256 values using secure RNG."""
    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    # No scope grants only public-profile access. read:user would also give
    # access to private profile fields, which are unnecessary for sign-in.
    query = urlencode(
        {
            "client_id": config.client_id,
            "redirect_uri": config.callback_url,
            "scope": "",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "allow_signup": "false",
        }
    )
    return OAuthAttempt(f"{AUTHORIZE_URL}?{query}", state, code_verifier)


def _read_json(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    limit: int,
    **kwargs: object,
) -> dict:
    """Read bounded JSON only; never surface provider response bodies."""
    with client.stream(method, url, follow_redirects=False, **kwargs) as response:
        if response.status_code != 200:
            raise _failure()
        chunks = bytearray()
        for chunk in response.iter_bytes():
            if len(chunks) + len(chunk) > limit:
                raise _failure()
            chunks.extend(chunk)
        data = json.loads(chunks)
        if not isinstance(data, dict):
            raise _failure()
        return data


def exchange_verified_code(
    config: GitHubOAuthConfig,
    *,
    code: str,
    code_verifier: str,
    transport: httpx.BaseTransport | None = None,
) -> VerifiedGitHubIdentity:
    """Exchange a code only after the caller atomically verifies/consumes state.

    The caller must validate the OAuth callback against a server-stored state
    and browser binding, then supply its stored verifier. Never use a
    request-supplied verifier or choose a callback from the request host.
    """
    if (
        not _visible_ascii(code, 2048)
        or not isinstance(code_verifier, str)
        or not _PKCE_VERIFIER.fullmatch(code_verifier)
    ):
        raise _failure()

    try:
        with httpx.Client(
            transport=transport,
            timeout=_TIMEOUT,
            follow_redirects=False,
            trust_env=False,
            headers={"Accept-Encoding": "identity"},
        ) as client:
            token = _read_json(
                client,
                "POST",
                TOKEN_URL,
                limit=_TOKEN_LIMIT,
                headers={"Accept": "application/json"},
                data={
                    "client_id": config.client_id,
                    "client_secret": config.client_secret,
                    "code": code,
                    "redirect_uri": config.callback_url,
                    "code_verifier": code_verifier,
                },
            )
            access_token = token.get("access_token")
            token_type = token.get("token_type")
            # GitHub may carry forward scopes from an earlier authorization.
            # Fail closed rather than accepting an over-privileged token.
            if (
                "error" in token
                or token.get("scope") != ""
                or not isinstance(token_type, str)
                or token_type.lower() != "bearer"
                or not isinstance(access_token, str)
                or not _TOKEN.fullmatch(access_token)
            ):
                raise _failure()
            profile = _read_json(
                client,
                "GET",
                USER_URL,
                limit=_USER_LIMIT,
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {access_token}",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
            account_id = profile.get("id")
            login = profile.get("login")
            if (
                type(account_id) is not int
                or not 0 < account_id <= _MAX_ACCOUNT_ID
                or not isinstance(login, str)
                or not _LOGIN.fullmatch(login)
            ):
                raise _failure()
            return VerifiedGitHubIdentity(account_id, login)
    except (httpx.HTTPError, ValueError, TypeError, UnicodeError, RecursionError):
        # Never keep the raw exception, which can include request data or JSON.
        raise _failure() from None
