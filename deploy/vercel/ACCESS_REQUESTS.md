# Hosted viewer access requests

This is an opt-in extension to the existing GitHub-only hosted preview.
Local Docker remains the development/test environment. Production is the
existing Code Atlas Vercel project and Neon database, with the existing OAuth
app registered to the exact HTTPS callback. No new hosting project, mail
service, OAuth secret, account or paid service is needed.

## Access model

- `ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED=false` (unset is also disabled) is
  the safe default. With the feature disabled, the pre-existing GitHub-only
  sign-in and static admin/viewer allowlists work against the old schema.
  The feature is not enabled in production merely by merging the code.
- Static admin and viewer IDs are still read from
  `ATLAS_GITHUB_ADMIN_IDS` and `ATLAS_GITHUB_VIEWER_IDS`. They take
  precedence over dynamic access decisions. Only existing admins can manage
  access requests; an administrator cannot self-modify or change static
  assignments via this UI. Static invite changes still require the existing
  owner-reviewed env/epoch procedure in [OPERATIONS.md](OPERATIONS.md).
- Dynamic approval grants **viewer** access only: browse/search already
  indexed repositories within the existing search quota. It cannot grant
  admin, Ask, add/refresh, deletion, job inspection or access management.
  Neither browser controls nor client-supplied user IDs grant privilege.
- The feature identifies the requester through the existing server-side
  GitHub OAuth exchange and verified numeric account ID. There is no
  anonymous form accepting a claimed identity. No GitHub password, provider
  token, email address or private-repo scope is needed.
- Approval, rejection, revocation and reapproval are database-backed.
  Ordinary dynamic access changes need no redeployment and no global session
  epoch rotation. Revocation invalidates sessions for the affected dynamic
  grant; subsequent reapproval has a new grant identity and never resurrects
  the revoked token. An approved person must sign in again after approval.

## Requester and owner workflow

1. A visitor opens the existing sign-in page and chooses **Request access
   with GitHub** when the feature is enabled. The browser completes the
   purpose-bound GitHub flow on that same canonical hostname. Already
   invited users should choose normal sign-in; the request flow does not
   issue a workspace session and clears any prior login in that browser.
2. A valid GitHub-verified request is pending owner review, not an automatic
   invitation. A generic acknowledgement does not grant a workspace session
   or reveal other users' state. The person can return later and try normal
   **Continue with GitHub** after receiving approval from the owner.
3. Owner signs in normally as an existing admin, opens **Manage access**,
   and uses the dialog to manually refresh and review the verified accounts.
   Choose approve (viewer only), reject, or revoke previously approved access.
   This is manual review, not public sign-up or an automatically delivered
   notification. There is no email integration, inbox polling or per-user
   deployment. The owner may communicate approval separately.
4. The dashboard reloads its list after a decision. If concurrent review
   changes the record, refresh and reconsider rather than retrying a stale
   decision. Pending, rejected and revoked accounts cannot sign in as
   dynamic viewers. Approved users sign in normally to search. Repeat requests
   during a retained pending/rejected/revoked/approved record preserve its
   existing state and revision; they do not silently create another request.
   An owner can explicitly reapprove a still-retained rejected/revoked
   record, then the viewer signs in afresh. After expiry, a requester can
   submit a new request within the abuse budget.

Expected route contract when enabled (tests also exercise feature-off denial):

| Route | Authorization and behavior |
| --- | --- |
| `GET /auth/request-access` | Anonymous initiation of separate, purpose-bound request OAuth; same existing fixed callback; explicit `Sec-Fetch-Site` other than `same-origin` or `none` (including `cross-site` and `same-site`) is rejected 403 before reserving request quota; missing header permitted for non-browser clients, still subject to OAuth checks; never grants a session |
| `GET /auth/access-requests` | Authenticated existing admin only; bounded review list for manual refresh |
| `POST /auth/access-requests/decision` | Admin only, exact same-origin JSON request, verified target numeric ID, recognized decision and expected revision; stale/hard conflict returns 409; no change to static IDs or self |

The decision body uses decimal **strings** for `account_id` and
`expected_revision` to preserve 64-bit integer precision in JavaScript,
and a `decision` of `approve`, `reject` or `revoke`. A dynamic viewer
or unauthenticated browser must be denied even if it calls the API directly.
Do not retry a 409 blindly; refresh first. Access-request admission has
separate durable abuse limits so request activity cannot silently consume the
normal login allowance. Limits are global across function instances:
6 request-flow starts per UTC minute, 30 per UTC hour; at most 32 pending
request OAuth states, separate from the normal sign-in bound of 128 (at most 160 combined when enabled); 20 durable new access requests per UTC day; 25 pending,
25 approved and 128 total retained request records. Pending requests expire
after 30 days; rejected/revoked records retain a seven-day tombstone to
limit repeat requests. Expired pending/tombstone rows disappear from the
review list and are pruned on admission/decision; there is no separate
expired status. Approved grants remain until revoked. Only a new durable
record uses a daily submission reservation; a repeat OAuth flow still uses
the initiation allowance. Request admission quota exhaustion returns 429;
storage/capacity exhaustion fails safely and can reject a valid request.
Honor response/backoff, investigate, and do not reset counters or disable
security controls. No polling loops, auto-approval or retry spam.

Dynamic viewer sessions are limited to 64 active per current auth epoch
within the existing 128 total active sessions/epoch and 5 per-account limit,
to leave active-session capacity for existing owner/static viewers. The
physical session table remains bounded at 1,024 rows across epochs and
sessions have an eight-hour absolute expiry. This is a capacity reserve,
not a guarantee that normal login or the physical table can never fill.

## Local test gate (before any production migration)

Use the original source repo, feature branch/PR and existing Docker workflow
plus exact hosted-runtime CI. Test with real disposable loopback Postgres
(pgvector), synthetic accounts and mocked GitHub OAuth; never use the live
Neon DB or real OAuth/Groq credentials. Do not change shared local stacks
or volumes. Test old-schema flag-off both before and after applying the new
access-request migration; run the owner's additive provisioning logic twice
in the fixture, verifying pre-existing static identities/sessions, quota
counts, repository snapshots and restricted roles do not change. Invalid
role/schema/grant tests must reject and roll back in one transaction.

Required cases:

- Feature off, old schema: static GitHub sign-in, search, logout and admin
  capabilities work as before. Access-request entry/API is absent or denied.
- Feature on: verified OAuth purpose/state/PKCE and canonical callback,
  request acknowledgement without a session; forged/bad/cancelled/replayed
  requests denied; explicit cross-site/same-site request initiation returns
  403 before OAuth reservation; no direct session or role grant from
  request initiation.
- Repeated request, concurrency/capacity exhaustion, separate request-budget
  limits and the dynamic viewer active-session bound fail safely without
  consuming unrelated sign-in allowance or causing unbounded rows. Test
  owner/static session capacity remains available when the dynamic cap is
  reached. No raw OAuth code, cookie, token or prompt in logs.
- Pending → approve/reject; viewer only on approval and subsequent new login.
  A repeated decision with the current revision and same status is
  idempotent; stale revision or incompatible transition conflicts safely.
  Reject only pending records, revoke only approved records, approve pending
  or retained rejected/revoked records. Viewer and anonymous callers cannot invoke admin APIs, grant admin or modify static
  assignments. Decision checks exact Origin, JSON and body/ID/revision
  validation.
- Approved viewer can use normal search quota but no Ask/index/job/admin
  routes. Owner revoke blocks an already authenticated session; reapproval
  produces a new grant and old cookies remain invalid. Static viewers and
  admin sessions remain unaffected by a dynamic viewer decision.
- Manual dashboard refresh/decision/reload and feature-off visibility;
  sign-in, owner review modal and viewer workspace behavior in Chromium.
- Disable feature with migrated schema and exercise earlier GitHub-only
  compatibility behavior. Test planned re-enable/rollback with a fresh
  global session epoch when needed so a rollback cannot revive a dynamic
  grant token. Existing static admin remains usable.

Run the complete PR CI, including lint, Python/pgvector integration tests,
exact hosted runtime, staged build manifest, hosted/browser behavior and
local Docker smoke. Record tested commit and results. Tests that need a
disposable DB or browser must actually run, not silently skip.

## Owner-only production migration and controlled release

Use the standard repository CD workflow. After a reviewed merge to
`main`, successful push CI can automatically build a protected
production **candidate** when the owner has configured the GitHub
`production` environment with `VERCEL_TOKEN` (secret),
`VERCEL_ORG_ID` and `VERCEL_PROJECT_ID` (variables) and opted in with
repository variable `VERCEL_CD_ENABLED=true`. See the existing
[CD setup](README.md#continuous-delivery). The workflow builds the exact
tested commit with `--prod --skip-domain`, never changes the live domain
or applies owner-only database grants. The normal candidate build after
merge may therefore have the feature safely off. This feature needs a
**one-time** additive migration and flag setting before a new feature-enabled
candidate build/promotion, not a separate manual deploy for every viewer.
After owner configuration/migration, use the GitHub Actions
**CD - Vercel release candidate** manual dispatch on `main` (it runs CI
first) to build the enabled candidate if the earlier automatic build was
flag-off. Do not promote a stale artifact that captured the wrong flag.

1. Keep `ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED=false` in the existing
   Vercel project until the local/CI gate has passed, the owner personally
   reviews the additive SQL and confirms exact production project, branch,
   database, existing auth role and available recovery point. Follow
   [OPERATIONS.md](OPERATIONS.md) for backup/restore evidence and current
   free-tier usage. Use the reviewed merged commit.
2. The owner personally runs the dedicated additive migration command from
   the reviewed checkout, after verifying the production target:

   ```powershell
   python deploy/vercel/setup_access_requests.py --project-id lively-lake-46716767 --apply
   ```

   The script defaults to branch `main`, database `neondb`; the owner
   verifies those are correct for the production target (explicit
   `--branch`/`--database` options are available). Confirm successful
   schema and scoped grant checks. It applies `access_requests.sql`
   transactionally after the existing auth schema, adding nullable
   purpose/generation fields for old session/state compatibility and separate
   bounded request/quota tables. It uses the
   existing owner-authorized Neon CLI connection ephemerally; never put an
   owner URL into Vercel or chat/log output. This migration does not create
   a replacement login, reset a password or request new secrets. Keep the
   existing `ATLAS_AUTH_DATABASE_URL`, GitHub OAuth keys, fixed callback,
   reader/indexer DSNs and other credentials unchanged. Do not rerun the
   original Phase 3 provisioning just to add this feature.
3. Set the existing Vercel Production non-secret flag
   `ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED=true` only after migration success,
   prior tests and owner approval. Do not auto-promote. Build the exact
   candidate via normal CD (or authorized manual workflow dispatch as
   above), retaining `--prod --skip-domain`; record SHA and deployment ID.
   Candidate artifact carries real production config: verify protection,
   build/manifest, sanitized unauthenticated/denied guards and supported
   read-only checks. No OAuth callback/login on the unique deployment URL,
   no real access requests, decisions or repository writes merely as
   candidate smoke. Keep the exact fixed callback
   `https://code-atlas-sage.vercel.app/auth/callback`.
4. Owner present, confirm previous known-good GitHub-only deployment and
   rollback compatibility/protection. Promote the exact candidate only
   after checks. Controlled canary on the stable production hostname:
   verify current owner login, existing static viewer behavior if configured,
   capability/health and one bounded search. With one consenting non-static
   GitHub account, exercise request → pending → admin approve → fresh login
   → search → revoke → old cookie rejected. Verify rejected account cannot
   sign in and reapproval never resurrects the old token (use the disposable
   local test fixture for exhaustive state transitions, not a production
   quota-exhaustion or stress test). Do not use unauthorized or unsuspecting
   users as test subjects. Stop at first unexpected authorization behavior.
5. Confirm feature status, search-only dynamic capabilities, admin refresh,
   stable-domain sign-in/logout, old aliases protected, provider budgets and
   no raw sensitive values in logs. Record UTC time, commit, candidate and
   promotion IDs, redacted results and issues. Ordinary future decisions
   use the dashboard without redeploy.

## Disable/rollback and incidents

If there is any privilege escape, unexpected viewer admission, revoked-token
reuse, incorrect request identity or harmful abuse, stop expansion and
inform the owner. Disable via `ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED=false`
in a reviewed new candidate and verify stable routing after promotion, or
with explicit owner authorization roll back to the previous compatible
GitHub-only deployment (Vercel Hobby supports the previous production
deployment). A changed dashboard value alone does not change an old build.
Only GitHub-only recovery is acceptable; never silently fall back to Basic.

The additive request tables/columns/data remain in place on disable/rollback:
do not drop tables, reset quotas, reset passwords, regrant admin privileges
or roll back the production database as an application rollback. Flag-off
must deny dynamic viewers and keep existing static access. Inspect older
unique deployment URLs/aliases and Standard Protection; old artifacts may
still have the captured enabled flag. Contain those URLs by owner-approved
protection/retirement. Disabling is not permanent revocation: if re-enabled
within the eight-hour session lifetime with the same unchanged grant and
session epoch, a previously valid dynamic token can become usable again.
Revoke affected dynamic grants before enabling again, or use a fresh
non-secret global session epoch (all users sign in again) with the owner's
explicit decision. When recovering from a security incident, verify any
previously revoked tokens remain denied across re-enable/rollback. Never
reuse an epoch.

Review Vercel usage (CPU, invocations, memory), Neon compute/storage/transfer
and request/login 429/503s; keep request reviews manual, not automated
background polling. The feature adds bounded database/OAuth requests to
existing free-tier usage, not a paid service. No provider upgrades or email
service without explicit owner decision. Follow the incident process and
release record in [OPERATIONS.md](OPERATIONS.md).
