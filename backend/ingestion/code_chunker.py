
from collections import defaultdict


def create_code_chunks(code_units: list[dict]) -> list[dict]:
    methods_by_class = defaultdict(list)

    # Group methods by their parent class and file.
    for unit in code_units:
        if unit["type"] == "method":
            key = (unit["file_path"], unit["parent_name"])
            methods_by_class[key].append(unit)

    chunks = []

    for unit in code_units:
        unit_type = unit["type"]

        # Imports are metadata, not standalone retrieval chunks.
        if unit_type == "import":
            continue

        # Avoid duplicating a class and its individual methods.
        if unit_type == "class":
            key = (unit["file_path"], unit["name"])
            if methods_by_class.get(key):
                continue

        chunk = {
            **unit,
            "chunk_id": (
                f"{unit['file_path']}:"
                f"{unit['start_line']}-{unit['end_line']}"
            )
        }

        chunks.append(chunk)

    return chunks
