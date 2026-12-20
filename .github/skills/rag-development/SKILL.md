# RAG development

- Preserve clear boundaries between repository loading, parsing, chunking,
  embedding, retrieval, and generation.
- Keep source and location metadata attached to chunks so answers can be traced
  back to repository files.
- Make external model or embedding calls explicit and testable at their
  boundaries.
- Avoid silently returning empty or fabricated results after failures.
