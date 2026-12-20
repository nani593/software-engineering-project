# Repository Code Assistant

A Python project for ingesting GitHub repositories and preparing code for
retrieval-augmented question answering. The backend includes repository
loading, file filtering, parsing, chunking, embeddings, PostgreSQL/pgvector
storage and vector similarity retrieval, plus an optional Groq chat model.

## Setup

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

## Scope

This milestone implements vector persistence and cosine-similarity retrieval.
Hybrid retrieval (PostgreSQL full-text search/BM25, fusion such as RRF, and
reranking) is a later milestone.

The repository loader clones public GitHub HTTPS repositories into
`data/repositories/`. Do not commit credentials, cloned repositories, or
other generated data.
