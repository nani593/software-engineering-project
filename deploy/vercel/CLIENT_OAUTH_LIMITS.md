# Client-scoped OAuth admission

The prior cap of 6 per minute / 30 per UTC hour was global: unrelated
visitors could exhaust the same budget. The new default-off flag
`ATLAS_HOSTED_CLIENT_LIMITS_ENABLED=true` selects a durable layered limiter.

| Flow | Per network client/minute | Per network client/hour | Global/minute | Global/hour |
|---|---:|---:|---:|---:|
| GitHub sign-in | 5 | 20 | 30 | 240 |
| Viewer access initiation | 3 | 12 | 12 | 60 |

Viewer request submission (20/day), pending-state, session and approval
bounds remain unchanged. The two initiation flows are independently bounded.

Only on Vercel, use the platform-overwritten X-Forwarded-For header (not
user-agent, cookies or arbitrary proxy headers). A trusted single IPv4 or
IPv6 /64 is HMACed with domain separation using the existing server-side
GitHub client secret; raw addresses, emails and provider tokens are not stored.
Missing/malformed or non-Vercel headers use one restrictive shared key.
The runtime logs only a fixed source classification once per process; an
unexpected fallback warning warrants checking Vercel system variables and
edge headers before relying on the new quotas. No IPs or keyed digests are logged.
Clients behind the same NAT share a budget; a distributed attack can still
exhaust global safety ceilings. These are admission limits, not identity
authentication. See [Vercel header documentation](https://vercel.com/docs/headers/request-headers#x-forwarded-for).

A single PostgreSQL row per flow serializes both counters. Rejected clients
never consume the global admission budget. Only positively admitted requests
create/update client rows, bounded by the global count. Old keys are cleaned
on the next admitted request per flow; no worker or new paid service.
Existing cookies and approved viewers are not changed. Cross-site login links
return to the sign-in page without allocating OAuth state. Rate-limited
navigations return a themed HTTP 429 page without a false Retry-After,
automatic retry, redirect to GitHub, or new cookie.

## Release

1. Test the owner migration and admission behavior in disposable CI.
2. Owner applies the additive migration from the trusted feature branch:
   `python deploy/vercel/setup_client_oauth_limits.py --project-id <project-id> --apply`.
3. Enable `ATLAS_HOSTED_CLIENT_LIMITS_ENABLED=true` in the existing Vercel
   Production configuration only after migration; confirm Vercel automatic
   system variables are enabled (VERCEL=1). Do not rotate OAuth credentials.
4. Merge only after CI passes, verify exact automatic CD candidate, then
   promote with owner approval. Test normal sign-in on the canonical host
   from two networks (do not deliberately exhaust production budgets).
5. Rollback to the last known-good GitHub-only deployment if necessary.
   Flag-off uses the old strict counters, not an unauthenticated fallback.
