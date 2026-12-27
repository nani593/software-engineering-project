"""Provider protocol regressions using only synthetic OAuth fixtures."""

import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from deploy.vercel.hosted_github_oauth import (
    AUTHORIZE_URL,
    TOKEN_URL,
    USER_URL,
    GitHubOAuthConfig,
    GitHubOAuthError,
    VerifiedGitHubIdentity,
    create_authorization_attempt,
    exchange_verified_code,
)

CALLBACK = "https://atlas.example.test/auth/callback"
CONFIG = GitHubOAuthConfig("synthetic-client", "secret-fixture", CALLBACK)
CODE = "code-fixture"
VERIFIER = "z" * 86
TOKEN = {
    "access_token": "synthetic-token",
    "scope": "",
    "token_type": "bearer",
}
PROFILE = {"id": 937, "login": "viewer", "email": "ignored@example.test"}


def exchange(handler, **overrides):
    args = {"code": CODE, "code_verifier": VERIFIER, **overrides}
    return exchange_verified_code(
        CONFIG, **args, transport=httpx.MockTransport(handler)
    )


def test_authorization_url_is_fixed_and_uses_no_scope_and_pkce_s256():
    first = create_authorization_attempt(CONFIG)
    second = create_authorization_attempt(CONFIG)
    parts = urlsplit(first.authorization_url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == AUTHORIZE_URL
    query = parse_qs(parts.query, keep_blank_values=True)
    assert query["client_id"] == [CONFIG.client_id]
    assert query["redirect_uri"] == [CALLBACK]
    assert query["scope"] == [""]
    assert query["allow_signup"] == ["false"]
    assert query["state"] == [first.state]
    assert query["code_challenge_method"] == ["S256"]
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(first.code_verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    assert query["code_challenge"] == [expected]
    assert len(first.state) == 43 and len(first.code_verifier) == 86
    assert first.state != second.state
    assert first.code_verifier != second.code_verifier
    assert first.code_verifier not in first.authorization_url
    assert CONFIG.client_secret not in first.authorization_url
    assert CONFIG.client_secret not in repr(CONFIG)
    assert first.state not in repr(first) and first.code_verifier not in repr(first)


@pytest.mark.parametrize(
    "url",
    [
        "http://atlas.example.test/auth/callback",
        "https://atlas.example.test:443/auth/callback",
        "https://atlas.example.test/auth/callback/",
        "https://atlas.example.test/auth/callback?next=https://evil.test",
        "https://atlas.example.test/auth/callback#frag",
        "https://atlas.example.test@evil.test/auth/callback",
        "https://atlas.example.test/elsewhere",
        "//atlas.example.test/auth/callback",
        "https://atlas.example.test\n/auth/callback",
        "https://atlas..test/auth/callback",
        "https://localhost/auth/callback",
        "https://atlas.example.test/auth/%63allback",
    ],
)
def test_callback_is_fixed_canonical_https_path(url):
    with pytest.raises(ValueError, match="fixed HTTPS"):
        GitHubOAuthConfig("client", "secret", url)


@pytest.mark.parametrize("secret", ["", "a b", "secret\n", None])
def test_bad_credentials_are_rejected_without_disclosing_config(secret):
    with pytest.raises(ValueError, match="Invalid GitHub OAuth credentials"):
        GitHubOAuthConfig("client", secret, CALLBACK)


def test_exchange_and_identity_request_use_fixed_endpoints():
    calls = []

    def handler(request):
        calls.append((request.method, str(request.url)))
        assert request.headers["accept-encoding"] == "identity"
        assert request.extensions["timeout"]["connect"] == 5.0
        assert request.extensions["timeout"]["read"] == 10.0
        if str(request.url) == TOKEN_URL:
            form = parse_qs(request.content.decode())
            assert form == {
                "client_id": [CONFIG.client_id],
                "client_secret": [CONFIG.client_secret],
                "code": [CODE],
                "redirect_uri": [CALLBACK],
                "code_verifier": [VERIFIER],
            }
            assert "authorization" not in request.headers
            assert request.headers["accept"] == "application/json"
            return httpx.Response(200, json=TOKEN)
        assert str(request.url) == USER_URL
        assert request.headers["authorization"] == "Bearer synthetic-token"
        assert request.headers["accept"] == "application/vnd.github+json"
        assert request.headers["x-github-api-version"] == "2022-11-28"
        return httpx.Response(200, json=PROFILE)

    identity = exchange(handler)
    assert identity == VerifiedGitHubIdentity(937, "viewer")
    assert calls == [("POST", TOKEN_URL), ("GET", USER_URL)]
    assert "synthetic-token" not in repr(identity)
    assert not hasattr(identity, "email")


@pytest.mark.parametrize(
    "code,verifier",
    [("", VERIFIER), ("hello\nworld", VERIFIER), (CODE, "short"), (CODE, "x" * 129)],
)
def test_invalid_code_or_verifier_does_not_contact_provider(code, verifier):
    def handler(_):
        pytest.fail("Invalid callback input contacted provider")

    with pytest.raises(GitHubOAuthError, match="^GitHub sign-in failed\\.$"):
        exchange(handler, code=code, code_verifier=verifier)


@pytest.mark.parametrize(
    "token",
    [
        {**TOKEN, "scope": "read:user"},
        {**TOKEN, "scope": "repo"},
        {**TOKEN, "scope": "user:email"},
        {key: val for key, val in TOKEN.items() if key != "scope"},
        {**TOKEN, "token_type": "other"},
        {**TOKEN, "access_token": "bad\nheader"},
        {**TOKEN, "access_token": ""},
        {**TOKEN, "error": "bad_verification_code"},
        [],
    ],
)
def test_broad_scope_and_malformed_provider_token_never_fetch_identity(token):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json=token)

    with pytest.raises(GitHubOAuthError, match="^GitHub sign-in failed\\.$"):
        exchange(handler)
    assert calls == [TOKEN_URL]


@pytest.mark.parametrize(
    "profile",
    [
        {"id": True, "login": "owner"},
        {"id": "937", "login": "owner"},
        {"id": 0, "login": "owner"},
        {"id": 2**63, "login": "owner"},
        {"id": 937, "login": "<script>"},
        {"id": 937},
    ],
)
def test_identity_must_have_positive_numeric_id_and_safe_login(profile):
    def handler(request):
        return httpx.Response(
            200, json=TOKEN if str(request.url) == TOKEN_URL else profile
        )

    with pytest.raises(GitHubOAuthError, match="^GitHub sign-in failed\\.$"):
        exchange(handler)


@pytest.mark.parametrize("redirect_at", ["token", "profile"])
def test_provider_redirect_is_never_followed(redirect_at):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if redirect_at == "profile" and str(request.url) == TOKEN_URL:
            return httpx.Response(200, json=TOKEN)
        return httpx.Response(307, headers={"Location": "https://evil.test/leak"})

    with pytest.raises(GitHubOAuthError, match="^GitHub sign-in failed\\.$"):
        exchange(handler)
    assert calls == ([TOKEN_URL] if redirect_at == "token" else [TOKEN_URL, USER_URL])


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="provider leaked secret-fixture"),
        httpx.Response(200, text="malformed code-fixture"),
        httpx.Response(200, json={"access_token": "x" * (16 * 1024)}),
    ],
)
def test_failures_redact_provider_payload_and_bound_response(response):
    with pytest.raises(GitHubOAuthError) as err:
        exchange(lambda _: response)
    assert str(err.value) == "GitHub sign-in failed."
    assert err.value.__cause__ is None
    assert CONFIG.client_secret not in repr(err.value)
    assert CODE not in repr(err.value)


def test_timeout_is_redacted():
    def handler(request):
        raise httpx.ReadTimeout("provider leaked code-fixture", request=request)

    with pytest.raises(GitHubOAuthError) as err:
        exchange(handler)
    assert str(err.value) == "GitHub sign-in failed."
    assert err.value.__cause__ is None
