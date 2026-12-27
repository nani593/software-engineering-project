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
