# ADR: hosted authentication and authorization (Phase 3)

Status: implementation candidate in an isolated feature branch; existing production continues to use the
protected Phase 2 preview until the cutover gates pass.

## Decision and threat model

Use GitHub's OAuth web application flow as the identity provider. The app is
developer-oriented, and no independent password database or new paid service is
necessary. Use the pinned HTTP client for the narrow GitHub OAuth exchange, following
the documented authorization code flow, random state, S256 PKCE,
a fixed allowlisted HTTPS redirect URI and server-side token exchange. Request
public identity only, never repository, organization or email scopes; retrieve
`/user` after each successful exchange and discard the provider token after
identity validation. Do not log authorization codes, tokens, user questions or
source code. GitHub identity does not grant GitHub repository access.

Roles are based only on the verified immutable numeric GitHub account ID and an
operator-defined invite list. Never trust a user-submitted name, role, viewer
flag, request body `user_id` or `session_id`. No anonymous access or public
self-registration to Code Atlas.

| Capability | Admin | Invited viewer | Anonymous |
| --- | --- | --- | --- |
| Browse/search indexed public Python code | yes | yes, quota-limited | no |
| Ask Atlas (Groq) | yes, existing quota | no | no |
| Enqueue/refresh repository; view indexing jobs | yes, existing limits | no | no |
| Remove repositories | not yet | no | no |
| Login/logout | yes | yes | login entry only |

The pure policy in `hosted_role_policy.py` is wired into hosted middleware in
this feature branch. Public login/callback endpoints use a separate explicit
allowlist. The existing shared-password behavior is retained only in explicitly selected
basic mode. There is no dual-mode fallback; production remains unchanged.

## Session implementation

Use high-entropy opaque random session tokens; only hashes are persisted in a
small dedicated Postgres auth schema. Add a separately scoped database role
that can access session/login-state tables only, not repositories or quotas.
Set a Secure, HttpOnly, SameSite=Lax, host-only session cookie (no localStorage
or public bearer token); short absolute expiry; revoke on logout. Use one-use,
expiring, server-stored OAuth state and PKCE verifier bound to a secure
temporary browser cookie. Consume state atomically; reject replay and
mismatched state. Handle denied OAuth and provider/network errors without
exposing tokens. Restrict callback URLs to registered, fixed origin; never
follow a request-provided redirect or host header. Apply exact same-origin
checks and JSON/body limits to all costly POST routes before AI work.
Protect unsafe requests against CSRF; logout must be a POST and clear the
session. Re-evaluate allowlist roles on every authenticated request and revoke a
session when its account is no longer invited. Bind the session digest to an
explicit unique non-secret `ATLAS_AUTH_SESSION_EPOCH` (32 lowercase hex chars).
Rotate to a new epoch whenever the invite list changes; never reuse old epochs,
including rollback. Stale sessions are invalid even if the user is re-invited.
Expired rows are cleaned in bounded admission transactions. Only current-epoch
sessions count toward active caps; a separate 1024-row physical cap bounds
repeated operator epoch rotations.
Never store GitHub access or refresh tokens for subsequent indexing.

Use separate session storage and least-privilege DB access from existing
`atlas_preview` and `atlas_indexer` roles. Keep indexing restricted to
public HTTPS GitHub archives; OAuth never changes that boundary. Enforce
authorization in the API before quota reservation, database writes, embeddings,
or LLM calls. UI capabilities are not security boundaries. Existing global
quota remains in force; add durable per-principal and global search limits before
inviting viewers, with low top-k and input size limits. No ad-hoc public access
to internal queue handlers; retain idempotent job behavior.

## Implementation and release order

1. Validate role policy, OAuth state/PKCE and callback behavior with local mocked
   provider tests; add real disposable PostgreSQL session/grant/concurrency tests.
2. Add additive migration/owner-run provisioning script and verify the new role
   cannot read or modify repository/code/usage data. Do not configure
   owner/admin database credentials in the app.
3. Integrate backend session middleware and frontend login/logout + role
   capabilities, preserving local Docker and existing authenticated preview
   behavior until an explicitly chosen rollout mode.
4. Validate exact hosted dependency/build runtime, browser tests, missing/invalid
   credential fail-closed, cookie flags, CSRF, replay, expiry, logout, role
   enforcement, spoofed claims, malformed paths, rate limits, queue behavior,
   repository snapshot consistency, no sensitive logs. CI must pass.
5. User personally registers the GitHub OAuth app and sets sensitive values.
   Planned environment secrets: `ATLAS_GITHUB_CLIENT_SECRET`,
   `ATLAS_AUTH_DATABASE_URL` (restricted role; not owner). Client ID and
   `ATLAS_GITHUB_ADMIN_IDS`/`ATLAS_GITHUB_VIEWER_IDS` are server-side config.
   Keep credentials in Vercel; no secret in repository, CI output or client
   script. Use the verified GitHub account ID, not mutable login names.
6. The selected release path is local Docker and the existing production
   project. Verify with a disposable populated PostgreSQL upgrade fixture,
   exact hosted dependencies, local mocked OAuth tests and the owner-reviewed
   production backup/rollback plan. Create a production-configured candidate
   with `--prod --skip-domain`; use its unique URL for artifact and fail-closed
   checks only, never attempt OAuth there. Owner confirms readiness for a brief
   authentication interruption and explicit rollback choice before promotion.
   Promote the exact candidate to the fixed production hostname, then test real
   owner GitHub login/search/logout/relogin, viewer denial, anonymous denial
   and epoch rotation before enabling expensive features. Reject mismatched
   login hostnames; do not widen cookies or origin checks. No mixed auth mode.
7. Monitor authentication failures/429s, latency, queue completion, Vercel CPU
   and Neon storage/compute. No raw source/prompt/session tokens in telemetry.
   If cutover fails, keep the last working deployment; any rollback that
   re-enables shared-password access requires an explicit operator decision.
   Additive changes remain backward compatible, with backup/restore rehearsal.

Official references:
- [GitHub OAuth application flow](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps)
- [GitHub OAuth app security practices](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/best-practices-for-creating-an-oauth-app)
- [Register an OAuth app](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/creating-an-oauth-app)

## Owner configuration (only after the release candidate passes CI)

Do not run these steps against production during development. The operator
reviews and runs them personally after disposable local upgrade/rollback tests
and backup verification.

1. From the reviewed Phase 3 checkout, run
   `python deploy/vercel/setup_auth.py --project-id YOUR_NEON_PROJECT_ID --apply`
   using the project's existing Python environment and authenticated Neon CLI.
   The script runs the search quota and session schemas in one transaction,
   creates the scoped `atlas_auth` login only if absent, verifies grants,
   and never prints a password. Reset the new role password in Neon Console
   (to replace the temporary password), use Connect with `atlas_auth` and
   the appropriate database/pooled endpoint, and save the DSN as a sensitive
   Vercel variable `ATLAS_AUTH_DATABASE_URL`. Do not change the existing
   reader or indexer DSNs.
2. In GitHub Settings -> Developer settings -> OAuth Apps, create a dedicated
   OAuth app with the Code Atlas HTTPS homepage and exact callback
   `https://code-atlas-sage.vercel.app/auth/callback` for the production app.
   Register the existing production hostname exactly; candidate URLs cannot
   complete this OAuth callback.
   Store OAuth client ID `ATLAS_GITHUB_CLIENT_ID` as a server-side config
   value and `ATLAS_GITHUB_CLIENT_SECRET` as a sensitive Vercel variable.
   No GitHub token or private-repo scopes are needed.
3. Set non-secret configuration `ATLAS_GITHUB_CALLBACK_URL` to the registered
   callback, `ATLAS_GITHUB_ADMIN_IDS` to the verified numeric owner ID, and
   optionally `ATLAS_GITHUB_VIEWER_IDS` to comma-separated invited account IDs.
   Set explicit non-secret `ATLAS_AUTH_SESSION_EPOCH` to a new 32-character
   lowercase hex identifier (e.g. Python `uuid.uuid4().hex`), never reuse
   one after a role change or rollback. Set `ATLAS_AUTH_MODE=github` only for
   the reviewed OAuth staging/cutover release. `ATLAS_AUTH_MODE=basic` is an
   explicitly selected compatibility mode, not a default. Missing/invalid
   configuration fails closed. Do not use or reintroduce mixed-mode access.
4. Once the GitHub-only release is proven, remove the obsolete Basic secret
   from the *new* production deployment configuration. Keep rollback policy
   explicit, with no silent re-enabling of shared-password access.

The production domain and OAuth callbacks require an operator-controlled test.
No live OAuth configuration or credential creation has been performed by this
branch. Production promotion remains blocked until local/candidate gates
pass and the operator confirms the cutover; real OAuth verification follows
promotion on the existing production hostname.
