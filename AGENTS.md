# Project guidance

- Read the relevant module and tests before changing behavior.
- Keep changes focused and follow existing Python conventions.
- Add or update focused tests for behavior changes.
- Run the narrowest relevant pytest selection, then broaden validation if
  needed.
- Keep secrets in local environment files; never commit `.env` or credentials.
- Treat `data/repositories/` as generated input, not application source.

See `.github/instructions/` for language, testing, and container guidance.
