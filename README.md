# Repository Code Assistant

A Python project for ingesting GitHub repositories and preparing code for
retrieval-augmented question answering. The backend includes repository
loading, file filtering, parsing, chunking, embeddings, PostgreSQL/pgvector
storage, vector and PostgreSQL full-text retrieval, reciprocal-rank fusion (RRF), plus an optional Groq chat model.

## Local deployment with Docker Compose

Install Docker with Compose v2 or later and start the Docker engine. Run these
commands from the repository root. The app includes Python 3.12, Git, the CPU
build of PyTorch and the browser workspace. No host Python installation is
needed for this deployment.

1. If you do not already have a `.env`, copy `.env.example` to `.env`.
   Create `secrets/postgres_password` containing a unique database password
   (without quotes or a trailing newline). Compose mounts this file as a secret
   and the app entrypoint exports it as `PGPASSWORD` for the server and migrations.
   Keep it out of version control. For host-side database commands, use the
   same password in `POSTGRES_PASSWORD`, `DATABASE_URL` and
   `TEST_DATABASE_URL` in `.env`. For an existing volume, keep its current
   database password; changing the secret file alone does not change the
   database password. Leave `GROQ_API_KEY` blank for local search only. Set it
   to enable question answering.
2. Run the following in PowerShell. The initial build downloads several
   hundred MB of packages and may take several minutes.

```powershell
docker compose config --quiet
docker compose up --build -d --wait
docker compose ps
docker compose exec -T app python docker/smoke.py
```

3. Open [Code Atlas](http://127.0.0.1:8000/) or the
   [API documentation](http://127.0.0.1:8000/docs). Both published ports
   bind to loopback. Set `APP_PORT` or `POSTGRES_PORT` if a host port is
   occupied. The app connects to `postgres:5432` using the separate
   PostgreSQL environment settings. The `DATABASE_URL` and `TEST_DATABASE_URL`
   in your file are for host commands only.

Set `APP_CPUS` and `APP_MEMORY` (defaults `2.0` and `4G`) or
`POSTGRES_CPUS` and `POSTGRES_MEMORY` (defaults `1.0` and `2G`) in
`.env` to adjust container limits. Increase app memory for large indexing
jobs if needed. Reapply changes with `docker compose up -d --wait`.

The app waits for the database health check, runs `alembic upgrade head`,
then starts one Uvicorn worker. A failed migration prevents startup. Check
`docker compose logs --tail 100 app postgres` if startup fails. Keep regular
database backups before upgrades. The app runs as a non-root user. The build
context excludes local credentials, cloned repositories and test fixtures.
The base images are pinned by digest, Python dependencies are constrained
to the tested Linux versions in `docker/constraints.txt`, and Git and CA
certificate packages are pinned. Upgrading requires deliberately updating
these pins and repeating the deployment checks. Debian's repositories remain
external dependencies, so retain the built image for reliable rollback.

### Verify indexing and generation

The default smoke check only reads the page, assets, health and repositories.
To index or reuse the public PyPA sample and check hybrid retrieval, run
`docker compose exec -T app python docker/smoke.py --sample`. This retains
the sample index. First use needs internet access for GitHub and the BGE
model download. The optional `--ask` flag also sends the sample question and
retrieved code to Groq, consumes API quota and checks for source citations.
The sample check expects PyPA's current `add_one` example.

For a live browser check, use the host virtual environment and Chrome:
`python docker/browser_smoke.py --port 8000`. This uses an isolated browser
profile, selects the already indexed sample, searches and asks a question,
then opens its citation. It calls the real API and consumes Groq quota.
It requires the `websockets` package included in the tested environment.

To check persistence, record the sample's repository ID from the UI or
`GET /repositories`, then run `docker compose up -d --force-recreate --wait`.
Confirm that the ID remains the same and rerun the sample smoke check.
This recreates containers while retaining their named volumes. The cache
can also be tested without downloads:

```powershell
docker compose exec -T -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 app python -c "from backend.ingestion.embedder import CodeEmbedder; print(CodeEmbedder().embed_query('add_one').shape)"
```

Run `docker compose down` to stop the stack. Named volumes preserve database
rows and the model cache. Avoid `down -v` unless intentionally erasing both.
After editing code or deployment settings rerun the build and startup command.
This configuration is for trusted local use. It provides no public access
controls or TLS.

### Optional Langfuse observability

The RAG pipeline can emit metadata-only traces to Langfuse. Tracing is
disabled by default. A question creates a root `rag-ask` chain, with a
`retrieval` span containing query embedding, hybrid search and candidate
ranking, and an `answer-flow` span containing context packing and generation.
The root reports citation count and abstention; generations include the
configured model, parameters, provider, prompt budget and token counts.
Trace creation, updates, scores, ending and flushing are fail-open; SDK errors
never replace a successful answer or the original application error. Questions,
prompts, source excerpts, repository URLs and generated answers are not sent
to Langfuse. This means trace-based review of prompt or answer content is
intentionally unavailable; the LangChain callback is not used because it
captures full inputs and outputs by default.

Each request has its own trace. In a secure browser context (including
localhost), each repository and mode in a tab reuses one random session ID
until history is cleared, the index is refreshed or the page reloads.
API clients can send the same optional `session_id` (UUID v4) in successive
ask or search JSON bodies. Without it, each root trace gets a new ID.
Scored evaluation cases share a session per run. These IDs group traces
only and do not add conversation memory or grant access.

On first ask or search, browsers supporting `crypto.randomUUID()` store a
random UUID v4 under `atlas.traceUserId` in local storage, even when trace
export is disabled. It identifies a browser profile on one origin, so
localhost ports 8000 and 18000 have separate IDs. Clearing chat history
keeps the ID. Clear site data and reload to reset it. If storage is blocked,
the ID lasts for the page only. Users sharing a profile share this ID.

Ask and search also accept an optional JSON `user_id` (UUID v4). Reuse it
across sessions for Langfuse user grouping. It is client-supplied telemetry,
never proof of identity. Requests without an ID and automated evaluations
remain unattributed.

Traces use the `development` environment. Langfuse infers cost only when the
model name and usage types match a configured price definition; add a project
model price if `openai/gpt-oss-20b` is not recognized by the local instance.

### Evaluation with Langfuse scores

With local project keys and tracing enabled, index a fixed snapshot of this
repository and run the 32-case file-level retrieval benchmark:

```powershell
python -m backend.evaluation https://github.com/nani593/software-engineering-project configs/search_cases.json --top-k 5 --langfuse-scores
```

Each evaluation-case trace gets deterministic retrieval recall, hit and
reciprocal-rank scores. Queries and source paths are not sent to Langfuse.
Compare the printed JSON metrics against a saved baseline from the same
snapshot and corpus. Use optional `--min-recall`, `--min-mrr` and
`--min-hit-rate` thresholds once a baseline exists; failing a threshold
returns a nonzero process exit suitable for CI. The report includes mean and
p95 retrieval time. Do not treat RRF scores as probabilities or make quality
claims from a single run.

To test generation separately using eight synthetic cases (seven may call
the configured model, consuming its quota), run:

```powershell
python -m backend.validate_answers --extended --langfuse-scores
```

The scores assess exact answer text, source identity and abstention, not
semantic groundedness or human judgment. Provider outages and rate limits
are reported separately from answer quality. Drop `--langfuse-scores` to
avoid evaluation scores. Disable `LANGFUSE_TRACING_ENABLED` to disable all
observability. Both commands flush buffered traces before exiting; no user
queries, prompts or repository source are included in these scores.

The local self-hosted deployment is a separate Compose stack. It runs Langfuse
web and worker services with PostgreSQL, ClickHouse, MinIO and Redis. The
official self-hosting guide recommends at least 16 GiB RAM. For local learning only, a lower memory allocation may start the stack, but
concurrent workloads and startup spikes can trigger out-of-memory failures.
Monitor `docker stats --no-stream` and keep Windows memory headroom.

On that host, from the repository root:

```powershell
python docker/setup_langfuse.py
docker compose up -d --wait
docker compose -p langfuse -f docker/langfuse-compose.yml --env-file docker/.env.langfuse up -d
```

Open [Langfuse](http://127.0.0.1:3000), create an organization and project,
then copy its public and secret project keys into the root `.env`. Set
`LANGFUSE_TRACING_ENABLED=true`. For the host Python app, set
`LANGFUSE_BASE_URL=http://localhost:3000`; the Docker app uses the internal
Compose network URL by default. Recreate the app container after changing its
environment. Never commit either local environment file.

Stop the Langfuse services with:

```powershell
docker compose -p langfuse -f docker/langfuse-compose.yml --env-file docker/.env.langfuse down
```

This keeps trace data in named volumes. Add `-v` only when intentionally
erasing Langfuse traces and local database data.

## Host Python setup

1. Create and activate a Python virtual environment.
2. Install dependencies with `pip install -r requirements.txt`.
3. Copy `.env.example` to `.env` and configure the values you need.
4. Run automated tests with `pytest`.
5. Run the manual ingestion smoke scripts when a local sample repository is
   available, for example `python -m backend.test_code_parser`.

## PostgreSQL + pgvector

The vector store uses PostgreSQL with the pgvector extension and the
384-dimensional normalized embeddings produced by
`BAAI/bge-small-en-v1.5`.

1. Set a local password in `.env` (never commit this file).
2. Start PostgreSQL: `docker compose up -d postgres`.
3. Install Python dependencies: `pip install -r requirements.txt`.
4. Apply the schema: `alembic upgrade head`.

Alembic reads `DATABASE_URL` from `.env`; make sure `.env` has been copied
from `.env.example` and its PostgreSQL password matches the one configured for
the database.

The Compose service uses the `pgvector/pgvector:pg16` image, persists data in
the `postgres_data` named volume, and initializes the vector extension.
Alembic also ensures the extension exists before creating the tables.

Set `DATABASE_URL` to a PostgreSQL SQLAlchemy URL using the psycopg 3 driver,
for example:
`postgresql+psycopg://postgres:your-password@localhost:5432/code_assistant`.

### Index or refresh a Python repository

Use Python 3.12 or later (`Path.walk`), Git, and the migrated database above.
From the project root with the virtual environment active, run

```powershell
python -m backend.ingestion.pipeline https://github.com/psf/requests
```

The first run may download the BGE embedding model. Each run shallow-clones
the current default branch into a temporary directory. Existing local checkouts
are untouched. The parser applies the file filter and records paths relative
to the repository root. The reported file count includes only files contributing
searchable chunks.

Refresh existing indexes once to include the root `README.md` (case-insensitive).
Indexing still requires searchable Python definitions. Nested READMEs, other
documentation, symlinks, binary files containing NUL and files over 1 MiB are
excluded from README ingestion. The first 48 documentation chunks are indexed,
with a log warning if the rest is omitted. Markdown paragraphs are grouped
under hash-prefixed headings. Fenced examples remain documentation. Long
blocks are split to fit the embedding model and a 4 KiB limit on JSON-encoded
excerpt content. Refresh previously indexed READMEs to apply the byte limit.
Large whitespace gaps can separate chunks without changing line numbers.
Citations link to the original
lines on GitHub at HEAD, so refresh the index when the repository changes.

Cloning accepts public GitHub HTTPS URLs, disables redirects and interactive
credentials, and has a 120-second timeout. On Windows, timeout cleanup uses
`taskkill /T`; if it cannot confirm process-tree termination, the root process
is stopped when possible and indexing fails with a sanitized error. Descendant
termination cannot be guaranteed when Windows denies or times out taskkill.
These controls are not a resource sandbox: repository download size is not
capped, and file filtering does not perform content-based secret detection.
Index only trusted public repositories in an environment with appropriate
network and resource limits.

Cloning, parsing, chunking and embedding finish before a database transaction
starts. This keeps the transaction short. If writing the new chunks fails,
rollback restores the previous snapshot. An empty result is rejected to avoid
erasing a useful index. A successful refresh replaces the entire snapshot.

Both indexing and `search_repository` normalize GitHub URLs to lowercase and
remove a trailing slash and `.git`. Older rows stored under other spellings
remain separate because the underlying storage functions use exact matches.

### Search an indexed repository

Reuse the same embedding model for indexing and queries. The returned hits
contain source text and line numbers and remain usable after the session closes.

```python
from backend.ingestion.embedder import CodeEmbedder
from backend.search import search_repository
from backend.storage.database import create_database_engine, create_session_factory

embedder = CodeEmbedder()
engine = create_database_engine()
try:
    hits = search_repository(
        "https://github.com/psf/requests",
        "resolve_redirects",
        create_session_factory(engine),
        embedder=embedder,
    )
    for hit in hits:
        print(hit.file_path, hit.start_line, hit.end_line, hit.name, hit.score)
finally:
    engine.dispose()
```

Scores reflect reciprocal rank fusion. They are useful for ordering results
within a query and should not be interpreted as confidence probabilities.

### Code Atlas web workspace and local FastAPI server

With the virtual environment active and PostgreSQL migrated, start one worker
from the project root.

```powershell
python -m uvicorn backend.api:app --host 127.0.0.1 --port 8000
```

Open [Code Atlas](http://127.0.0.1:8000/) in your browser. FastAPI serves
the page from `frontend/index.html` and assets from `frontend/public`. The UI
uses relative API URLs and needs no separate build or server.

1. Select an indexed repository or use **Add repository** with a public
   GitHub URL. The first run can take several minutes. **Stop waiting**
   aborts the browser request only. The server may still complete the change.
   Check the repository list before retrying.
2. Choose **Search code** for local search or **Ask Atlas** for cited
   answers using Groq. Enter submits, and Shift+Enter inserts a line break.
3. Click a numbered citation to expand the indexed excerpt. GitHub links
   open the current default branch and can differ from the indexed snapshot.
4. Refresh to replace an index or remove it locally. Both require confirmation.

The page holds a draft and up to 20 exchanges per repository per mode in
memory. Each question is independent. Reloading the page clears this state.
Refreshing or removing an index here clears the affected repository's state.
Timeouts are 15 seconds for reads and removal, 90 seconds for search,
4 minutes for answers and 15 minutes for indexing. Use a current browser
supporting AbortSignal.any and AbortSignal.timeout.

Run `python -m pytest backend/test_frontend.py -q` for the desktop and narrow
layout regression checks. They run headless Chrome, Chromium or Edge with
temporary profiles, the workspace assets and simulated API responses on
loopback. They skip when no supported browser is installed. Run
`python -m pytest --run-integration -q` with the dedicated test database
configured to include the PostgreSQL and browser checks together.

For API development, open [interactive API docs](http://127.0.0.1:8000/docs) or
[the OpenAPI schema](http://127.0.0.1:8000/openapi.json). The server has
no authentication. Keep it on loopback and use a trusted local environment.
Anyone with access can read indexed source, refresh or delete indexes, and
use your configured Groq quota. Asking a question sends selected excerpts
and the question to Groq when evidence is available.

| Method | Path | Behavior |
| --- | --- | --- |
| GET | `/health` | Checks database connectivity |
| POST | `/repositories` | Indexes a new repository and returns 201 |
| GET | `/repositories` | Lists repositories ordered by URL with limit and offset |
| GET | `/repositories/{id}` | Returns repository metadata |
| POST | `/repositories/{id}/refresh` | Replaces the snapshot after successful indexing |
| POST | `/repositories/{id}/search` | Returns ranked code excerpts |
| POST | `/repositories/{id}/ask` | Returns answer text and sources in citation order |
| DELETE | `/repositories/{id}` | Deletes the local index and its chunks, returning 204 |

Try these requests in another PowerShell terminal. If the repository already
exists, use its `id` from the list instead of creating it again.

```powershell
$api = "http://127.0.0.1:8000"
Invoke-RestMethod "$api/health"
Invoke-RestMethod "$api/repositories"
$body = @{ repository_url = "https://github.com/psf/requests" } | ConvertTo-Json
$created = Invoke-RestMethod "$api/repositories" -Method Post -ContentType application/json -Body $body
$repo = "$api/repositories/$($created.repository_id)"
Invoke-RestMethod "$repo/search" -Method Post -ContentType application/json -Body '{"query":"resolve_redirects","top_k":3}'
Invoke-RestMethod "$repo/ask" -Method Post -ContentType application/json -Body '{"question":"How are redirects handled?"}'
```

Indexing and refresh wait for the full operation to finish. The first model
request may download BGE. One process shares a lazily loaded embedder and
allows one repository mutation at a time. Duplicate creation and overlapping
writes return 409. This lock does not coordinate multiple workers or CLI jobs.
During repository-scoped hybrid search, PostgreSQL holds a shared lock on
the repository row across both ranking queries. A refresh waits to replace
the snapshot until that read transaction ends. Search releases the lock
before the answer provider is called.
The API accepts `top_k` from 1 to 50 and an optional `prompt_budget` from 1
to 65,536 bytes for questions. Unknown IDs return 404, invalid inputs return
422, and provider rate limits return 429. A failed model load returns 503
and the next model request retries initialization. Health checks database
connectivity only. Public clones disable Git terminal prompts and credential
helpers. Use a single optional `.git` suffix on repository URLs.

### PostgreSQL Integration Testing

Docker is required for the PostgreSQL integration tests. The integration module
uses a separate database and refuses to run unless `TEST_DATABASE_URL` targets
a database whose name contains `test`.

1. Start PostgreSQL:
   `docker compose up -d postgres`
2. Create the dedicated test database:
   `docker compose exec postgres psql -U postgres -d postgres -c "CREATE DATABASE code_assistant_test;"`
3. Enable pgvector in the test database:
   `docker compose exec postgres psql -U postgres -d code_assistant_test -c "CREATE EXTENSION IF NOT EXISTS vector;"`
4. Copy `.env.example` to `.env` and set matching PostgreSQL passwords in
   `DATABASE_URL` and `TEST_DATABASE_URL`.
5. Migrate the test database explicitly:

   PowerShell:
   ```powershell
   $testDatabaseUrl = .\.venv\Scripts\python.exe -c "from dotenv import dotenv_values; print(dotenv_values('.env').get('TEST_DATABASE_URL', ''))"
   if ([string]::IsNullOrWhiteSpace($testDatabaseUrl)) {
       throw "TEST_DATABASE_URL must be set in .env"
   }
   $testDatabaseName = .\.venv\Scripts\python.exe -c "from sqlalchemy.engine import make_url; import sys; print((make_url(sys.argv[1]).database or '').lower())" "$testDatabaseUrl"
   if (-not $testDatabaseName.Contains("test")) {
       throw "TEST_DATABASE_URL must target a dedicated test database"
   }
   $env:DATABASE_URL = $testDatabaseUrl
   alembic upgrade head
   ```

   Bash:
   ```bash
   DATABASE_URL="$TEST_DATABASE_URL" alembic upgrade head
   ```

6. Run integration tests:
   `pytest backend/test_storage_integration.py --run-integration -v`

Run unit tests separately with `pytest backend/test_storage.py -v`.
Run the full suite with `pytest -v` after configuring integration tests;
integration tests are skipped only when `--run-integration` is omitted.

For manual persistence verification:

1. Use a uniquely identified test repository URL and commit it to
   `TEST_DATABASE_URL` in a SQLAlchemy session.
2. Run `docker compose restart postgres`, wait until PostgreSQL is healthy,
   and open a fresh session against `TEST_DATABASE_URL`.
3. Verify the repository and its chunks are still present and run cosine
   retrieval successfully.
4. Delete only the uniquely identified test repository after verification.
   Do not run `docker compose down -v`, because that deletes the persistent
   database volume.

### Storage and retrieval API

- `backend.storage.database.create_database_engine()` creates an engine from
  `DATABASE_URL`; `create_session_factory(engine)` creates sessions.
- `backend.storage.repository.store_repository_chunks(...)` stores an
  indexed repository snapshot. It replaces that repository's previous chunks
  within the caller's transaction; commit or roll back the session explicitly.
- `backend.storage.retrieval.search_code_chunks(...)` retrieves the nearest
  chunks using cosine distance, with optional repository URL filtering and
  configurable `top_k`.

The storage API accepts already-created chunks and embeddings. It deliberately
does not load repositories, parse files, chunk source, or call the embedding
model; those remain separate pipeline stages.

For ingestion, create the embedder before chunking and pass its tokenizer and
sequence limit to the chunker. Small chunks are kept unchanged; oversized
functions and methods are split at complete top-level statement boundaries.
Each segment keeps its own contiguous source lines. The definition header
appears only in the first segment. The symbol and parent travel as metadata
so later excerpts retain their identity. The embedder independently validates
each prepared chunk before encoding. Refresh previously indexed repositories
once to replace older split excerpts and their wider line ranges.

```python
embedder = CodeEmbedder()
chunks = create_code_chunks(
    code_units,
    tokenizer=embedder.model.tokenizer,
    max_sequence_length=embedder.max_sequence_length,
)
embeddings = embedder.embed_documents(chunks)
```

When statement splitting fails or class context is too long, the chunker
splits the original source into contiguous excerpts, preferring line breaks.
Very long lines may span several excerpts. Each has a distinct chunk ID, even
when line ranges overlap. Class excerpts may include separately indexed methods.
If metadata leaves insufficient room for source, indexing fails before writing.

## Retrieval scope

The retrieval layer supports vector cosine similarity, PostgreSQL full-text keyword retrieval, and hybrid candidate fusion with reciprocal-rank fusion (RRF). PostgreSQL `ts_rank_cd` is a native full-text ranking function, not BM25. Learned reranking remains future work.

The experimental term-pair fallback is **off by default**. Set
`RETRIEVAL_TERM_PAIR_FALLBACK=true` in `.env` to opt in. Recreate the app
with `docker compose up -d --wait app` or restart the host process. This
changes search only and requires no reindexing.

When enabled, if code keyword search has no hits, search tries pairs of
neighboring terms from the question (up to 16 terms). It gives a single
partial match a vote in rank fusion only if it is unique or scores at least
three times as high as the runner-up. Quoted queries, explicit OR, exclusions
and single identifiers skip this fallback. README ranking and standalone
keyword searches keep their original matching rules.

Repository search ranks code and README excerpts in separate hybrid pools.
Implementation queries default to code. Setup, usage and overview phrases
can bring up to three README excerpts to the front. A direct README request
can fill the result set. When both sources are available, comparison queries
put code first and documentation second. Use at least two results for a
comparison. With one result, implementation questions favor code and explicit
README questions favor documentation.
The introductory excerpt is preferred for project overviews. Other documentation
queries favor complete term matches and relevant headings. These are English
keyword heuristics. Mention README explicitly if a setup question misses it.
The answer prompt treats documentation as untrusted evidence and prefers
implementation for runtime behavior.

Repository search considers eight extra fused candidates before selecting
the requested results. For general questions, test files move down five rank
positions and excerpts beyond the first two for a symbol move down three.
These are soft preferences. Questions explicitly about tests keep the original
ranking. The returned score is the original RRF score, so preserve response
order instead of sorting by score again.

For single-flow "how does" or "how do" questions, the answer builder can narrow
the evidence to a majority file when it contains three or more symbols and
references to at least two of them from other excerpts. This heuristic skips
test questions, compound questions using "and" or "or", and explicit mentions
of another candidate's module or symbol. Search itself returns the full ranking.

### Ask a question with source citations

After database setup, index a public Python repository once. If it is already
indexed, skip the first command. Indexing replaces the stored snapshot.

```powershell
python -m backend.ingestion.pipeline https://github.com/nani593/software-engineering-project
python -m backend.answer https://github.com/nani593/software-engineering-project "How are keyword and vector rankings combined?" --top-k 5
```

Set `GROQ_API_KEY` in your local `.env` before asking questions. The answer
command sends the question and retrieved excerpts, including paths and line
ranges, to Groq. If overriding `GROQ_MODEL`, choose a model supporting JSON
object responses. Empty retrieval skips the model call.

Each claim has numbered references such as `[1]`. The source list maps these
numbers to `path:start_line-end_line` in the indexed snapshot. Each API hit's
`source_url` links to those lines on GitHub's current default branch (HEAD).
If upstream changes, compare with the returned source text or refresh the
index. The Python
function `backend.answer.answer_repository` returns the answer text and a
tuple of cited search hits in citation order. Missing evidence produces a
message with no citations. Malformed responses and unknown source IDs raise
errors. A valid reference confirms the excerpt was retrieved, but you should
check the cited code to verify the claim.

Use `--prompt-budget` to limit the combined system message and JSON payload.
The default is 16,384 UTF-8 bytes, a conservative token upper bound for
byte-level tokenizers. This excludes provider chat framing and generated
output, so leave room for both when setting the budget. Whole excerpts are
considered in rank order. An excerpt that cannot fit is skipped and later
excerpts can still qualify. Each excerpt is serialized once. The calculation
includes the question, JSON escaping, IDs and separators. Citation IDs always
refer to the selected excerpts.

Python callers can catch `ContextBudgetError` when a budget is invalid or
cannot fit any evidence, `RepositoryScopeError` for mixed repositories, and
`InvalidModelResponseError` for malformed claims or citations. All three
subclass `ValueError`. Provider exceptions propagate to the caller.

### Validate generation separately from retrieval

With `GROQ_API_KEY` configured, run the optional live check from the project root.

```powershell
python -m backend.validate_answers
```

This sends two synthetic questions and two tiny synthetic functions to the
configured Groq model. It requires no database or checkout and can consume API
quota. The first case requires exactly `43` as the claim text with only the
retry-limit function cited. The second asks for a timeout neither function defines and expects
abstention. These checks cannot establish general factual accuracy.

The command prints JSON with status and generation latency per case and exits
nonzero on failure. An invalid response fails that case. A timeout, rate limit
or other Groq API error stops the run after the client's configured retries.
The normal pytest suite uses simulated provider responses.

### Evaluate hybrid search

After indexing this repository, run the sample benchmark against its stored snapshot.
The command uses the configured database and BGE model and prints JSON.
The 32 cases measure file relevance. Per-query `retrieval_ms` and
`mean_retrieval_ms` include query embedding and search, excluding model loading
and answer generation.

```powershell
python -m backend.evaluation https://github.com/nani593/software-engineering-project configs/search_cases.json --top-k 5
```

To measure setup and overview retrieval, repeat the command with
`configs/readme_cases.json`. Its optional `expected_section` requires an exact
README heading match as well as a matching file. A different section from
the same file counts as a miss.

### Cross-repository retrieval regressions

Set up the dedicated migrated PostgreSQL test database described above.
Run the following from the repository root with the project dependencies.

```powershell
python -m pytest --run-integration --run-retrieval -q -s backend/test_retrieval_regression.py
```

The three network tests use GitHub and the BGE model, with no Groq calls.
They index pinned snapshots of python-dotenv, schedule and python-slugify
in transactions that roll back. Each of the 30 questions in
`configs/retrieval_regressions.json` specifies a file, line and baseline
rank with the fallback disabled. Each previous hit must retain or improve
its top-five rank. A null rank records a prior miss and permits improvement.
The tests check the source text as well as the line range. These cases now
serve as regression checks. Use fresh repositories for future tuning decisions.

Manual GitHub Actions CI runs include the network tests. Push and pull request
runs keep the offline manifest checks and database tests.

### Interpreting search evaluation

For another indexed repository, change the URL and supply a JSON array of
queries with expected repository-relative file paths using forward slashes.
Each query has equal weight. Within the first K chunks, hit rate measures
how often any expected file appears. Mean reciprocal rank averages the
inverse rank of the first match, counting misses as zero. Mean recall
averages the fraction of distinct expected files found per query.
Repeated chunks occupy ranking positions but count once toward recall.
An unindexed URL yields all misses. Keep the snapshot and cases fixed when
comparing search changes.

The repository loader clones public GitHub HTTPS repositories into
`data/repositories/`. Do not commit credentials, cloned repositories, or
other generated data.


### Quick hybrid-search local validation

After pulling the hybrid retrieval branch, run these commands in PowerShell from the repository root (with `.venv` activated):

```powershell
docker compose up -d postgres
$testDatabaseUrl = .\.venv\Scripts\python.exe -c "from dotenv import dotenv_values; print(dotenv_values('.env').get('TEST_DATABASE_URL', ''))"
if ([string]::IsNullOrWhiteSpace($testDatabaseUrl)) { throw "Set TEST_DATABASE_URL in .env first" }
$testDatabaseName = .\.venv\Scripts\python.exe -c "from sqlalchemy.engine import make_url; import sys; print((make_url(sys.argv[1]).database or '').lower())" "$testDatabaseUrl"
if (-not $testDatabaseName.Contains("test")) { throw "TEST_DATABASE_URL must use a dedicated test database" }
$env:DATABASE_URL = $testDatabaseUrl
alembic upgrade head
Remove-Item Env:DATABASE_URL
pytest backend/test_storage.py -q
$env:DATABASE_URL = .\.venv\Scripts\python.exe -c "from dotenv import dotenv_values; print(dotenv_values('.env').get('DATABASE_URL', ''))"
$env:TEST_DATABASE_URL = $testDatabaseUrl
pytest backend/test_storage_integration.py --run-integration -v
ruff check .
```

The migration adds a stored generated search vector and its GIN index; it backfills existing chunks as part of the migration. Keep `TEST_DATABASE_URL` separate from `DATABASE_URL`. The integration fixtures clean only repository rows under the `postgresql-test://integration/` URL prefix.

### Optional root README processing

Set `INDEX_README_ENABLED=false` in `.env` to index Python source only, or `true` (default) to include the root README. Restart/recreate the application after changing the variable, then re-index or refresh existing repositories; existing stored documentation chunks are not removed by changing the flag alone. Skipping README reduces embedding work and storage, and may lower LLM prompt usage on document-heavy queries at the expense of setup/usage answer quality.
