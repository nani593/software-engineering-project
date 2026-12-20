# Testing instructions

- Add focused pytest coverage for behavior changes and regressions.
- Keep tests deterministic and avoid network calls unless a test explicitly
  covers an integration boundary.
- Run the affected test module first; run the full suite when practical.
- Report skipped or environment-dependent tests clearly.
