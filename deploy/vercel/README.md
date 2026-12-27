# Free-tier deployment preview

The normal Docker and local Python workflows are unchanged. This isolated Vercel
preview uses an alternate ONNX CPU backend for the same 384-dimensional
BAAI/bge-small-en-v1.5 model, PostgreSQL full-text search and pgvector through a
separate Neon database. It requires authentication and a pre-indexed public
sample. The preview intentionally disallows index mutations and LLM calls until
public-deployment resource controls and quota management are ready. It is not
full feature parity or a production service.

Provision a separate Neon Free project; run `alembic upgrade head` against the
admin connection, then pre-index a trusted public repository using the same
ONNX assets for indexing and queries. Create a non-owner role with only SELECT
on repositories and code_chunks for the hosted preview. Never use the admin URL
in Vercel. Set DATABASE_URL (postgresql+psycopg://..., TLS required) and a new
random ATLAS_PREVIEW_PASSWORD in the deployment's server-side secrets. Username
is `atlas`. Do not include secret files in the staging directory. The deployed
preview has Langfuse disabled and never needs a Groq key.

From the repository root, run `python deploy/vercel/prepare.py <empty-directory>`;
optionally supply `--model-cache <directory>` containing the pinned ONNX and
tokenizer files. The script verifies SHA-256. Deploy that generated directory on
Vercel's Hobby plan, not the full local Docker stack. Validate login, health, a
real search, and rejection of index creation/deletion/refresh and Ask calls. A
claimable temporary Neon project expires in 72 hours if not claimed; claiming
rotates credentials and requires updating the deployment's database secret.

For a remote Hobby deployment, pass `--defer-model-download` to `prepare.py`. Vercel runs `python download_model.py` during the build to materialize and verify the pinned model instead of uploading the 127 MB model from the laptop. The model is included in the function bundle, not served publicly.

Hosted retrieval uses a read-only REPEATABLE READ transaction, which provides a consistent snapshot without requiring a parent row lock or UPDATE privileges. Local concurrent refresh behavior retains its original shared row lock.

### Hosted Ask Atlas (Phase 1)

Run `ask_quota.sql` in the separate hosted Neon database as its owner, in a transaction. It creates a single usage-counter row and grants `atlas_preview` execution permission on one parameterless, scoped quota function only. The role must retain no direct INSERT/UPDATE/DELETE privileges on either repository or quota tables. Store a dedicated free-tier Groq key as `GROQ_API_KEY` in Vercel Production Secrets and set `ATLAS_HOSTED_ASK_ENABLED=true` only after testing. Without both, Ask stays disabled. The app reserves at most two requests per UTC minute and 20 per UTC day in PostgreSQL (shared across all function instances). Failed provider attempts still count; database failure fails closed. Max five retrieved hits, 8192 prompt bytes, 1024 question bytes, 1024 completion tokens, no provider retries, 25-second request timeout. Groq receives user questions and public sample excerpts. This is a small shared-password learning demo, not a multi-user production service. No repository mutations are enabled.

### Hosted indexing (Phase 2)

The web service remains authenticated and read-only for repository search/Ask. New indexing requests enqueue a job in Vercel Queues using the deployment identity. A private subscriber fetches a public GitHub archive at a pinned commit SHA, validates content and limits, computes BGE embeddings in batches of four, and only then atomically replaces the repository snapshot and completes the job. Duplicate deliveries cannot rerun a completed job; failed refreshes retain existing chunks. The browser polls durable job status. The worker refuses oversized/untrusted archives and detectable credential formats; the scanner is not comprehensive. No repository content is executed.

Limits: 3 jobs/UTC day, 1 active job, 5 repositories, 5 MiB compressed and 20 MiB expanded archive, 1,500 entries, 60 selected source files, 128 KiB/file, 768 KiB total selected source, 300 definitions and 200 chunks (512 KiB total chunk content). Indexing supports public GitHub Python source and optionally the root README. `INDEX_README_ENABLED=false` excludes README extraction and indexing. Existing documentation chunks remain until refreshed. New snapshot citations pin the exact commit; old/local snapshots without SHA use HEAD. Removal is intentionally disabled in the hosted preview.

Sensitive setup (run yourself after reviewing the script): from the deployment checkout, run `python deploy/vercel/setup_indexer.py --project-id YOUR_NEON_PROJECT_ID --apply`. This adds a nullable snapshot SHA column and creates a restricted `atlas_indexer` database login with no repository DELETE privilege. It creates the job table and narrow grants, without printing credentials. Reset the newly created indexing role password in Neon Console (Roles → atlas_indexer → Reset password) to avoid retaining the temporary SQL-generated password in query history. Use `neon connection-string main --project-id YOUR_NEON_PROJECT_ID --role-name atlas_indexer --database-name neondb --pooled` on your machine and store only this connection string as Vercel Production Secret `ATLAS_INGEST_DATABASE_URL`. Never paste the owner URL in Vercel or chat. Enable `ATLAS_HOSTED_INDEX_ENABLED=true` only once configured. The existing `DATABASE_URL` continues to use `atlas_preview`.

### Continuous delivery

The CI workflow also tests hosted archive limits, Python-only indexing,
authenticated queue submission, embedded queue dispatch, and atomic snapshots
against an isolated pgvector test database. No cloud secrets are needed for CI.

The `CD - Vercel release candidate` workflow targets `main` only. Manual
dispatch runs CI first; automated delivery is opt-in with the repository
variable `VERCEL_CD_ENABLED=true` and triggers only after successful push CI
on main. It checks out the exact tested commit, stages only deployable files
and creates a production-configured candidate using `--skip-domain`.
Production traffic is unchanged until the candidate is smoke-tested and promoted.
Review deployment changes through a pull request and require CI before merging.
The workflow must be on the default branch before GitHub permits dispatch.

One-time owner setup for CD (not required for direct local CLI deployments):
create a GitHub Actions environment named `production`, add environment secret
`VERCEL_TOKEN` (a narrowly scoped Vercel access token) and variables
`VERCEL_ORG_ID` / `VERCEL_PROJECT_ID` from the linked Vercel project.
Restrict deployment branches to `main` if available. To enable automatically staged releases after successful main CI, add repository variable `VERCEL_CD_ENABLED=true` only after the Vercel credentials are configured. Leave it unset for manual dispatch only.
Keep database URLs, Groq API keys and preview authentication in Vercel
Production environment variables, not GitHub. Set `INDEX_README_ENABLED=false`
in Vercel Production to index Python only; changes to runtime settings take
effect on a new deployment. Do not put owner credentials in either CI or runtime.
Apply reviewed additive schema migrations separately before building a candidate.
Verify authenticated health, repository list, real search and enabled capabilities
on the candidate before promoting it in the Vercel dashboard.
