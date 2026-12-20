# Repository Code Assistant

A Python project for ingesting GitHub repositories and preparing code for
retrieval-augmented question answering. The current backend includes repository
loading, file filtering, parsing, chunking, embeddings, and an optional Groq
chat model.

## Setup

1. Create and activate a virtual environment.
2. Install dependencies with `pip install -r requirements.txt`.
3. Copy `.env.example` to `.env` and set `GROQ_API_KEY` to use the chat model.
4. Use `pytest` for automated tests as they are added. The existing
   `backend/test_*.py` files are manual scripts, not collected pytest tests.

The repository loader currently clones public GitHub HTTPS repositories into
`data/repositories/`. Do not commit credentials, cloned repositories, or other
generated data.