def create_code_chunks(code_units: list[dict]) -> list[dict]:
    """Create retrieval chunks while preserving class and method context.

    Class chunks intentionally coexist with method chunks: the class-level
    chunk retains documentation, attributes, and other class context that
    would otherwise be lost when methods are indexed individually.
    """
    chunks = []

    for unit in code_units:
        unit_type = unit["type"]

        # Imports are metadata, not standalone retrieval chunks.
        if unit_type == "import":
            continue

        chunk = {
            **unit,
            "chunk_id": (
                f"{unit['file_path']}:"
                f"{unit['start_line']}-{unit['end_line']}"
            ),
        }
        chunks.append(chunk)

    return chunks
