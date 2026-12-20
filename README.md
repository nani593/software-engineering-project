# Repository Code Assistant

A Python project for ingesting GitHub repositories and preparing code for
retrieval-augmented question answering. The current backend includes repository
loading, file filtering, parsing, chunking, embeddings, and an optional Groq
chat model.

## Setup

1. Create and activate a Python virtual environment.
2. Install dependencies with `pip install -r requirements.txt`.
3. Copy `.env.example` to `.env` and set `GROQ_API_KEY` to use the chat model.
4. Run automated tests with `pytest`.
5. Run the manual ingestion smoke scripts when a local sample repository is
   available, for example `python -m backend.test_code_parser` or
   `python -m backend.test_code_chunker`.

The repository loader currently clones public GitHub HTTPS repositories into
`data/repositories/`. Do not commit credentials, cloned repositories, or other
generated data.
