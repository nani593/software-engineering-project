import ast


def _get_class_header(content: str) -> str:
    lines = content.splitlines()
    if not lines:
        return ""

    bracket_depth = 0
    quote = None
    escaped = False

    for line_index, line in enumerate(lines):
        for column, character in enumerate(line):
            if escaped:
                escaped = False
                continue
            if character == "\\" and quote:
                escaped = True
                continue
            if quote:
                if character == quote:
                    quote = None
                continue
            if character in {"'", '"'}:
                quote = character
                continue
            if character in "([{":
                bracket_depth += 1
            elif character in ")]}":
                bracket_depth = max(bracket_depth - 1, 0)
            elif character == ":" and bracket_depth == 0:
                header = "\n".join(lines[:line_index])
                prefix = line[:column + 1].strip()
                header = f"{header}\n{prefix}" if header else prefix
                return header

    return lines[0]


def _get_class_context(unit: dict, code_units: list[dict]) -> str | None:
    content = unit["content"]

    has_child_units = any(
        child["file_path"] == unit["file_path"]
        and child.get("parent_type") == "class"
        and child["parent_name"] == unit["name"]
        and child["type"] in {"method", "class"}
        and unit["start_line"] < child["start_line"] <= child["end_line"]
        and child["end_line"] <= unit["end_line"]
        for child in code_units
    )
    if not has_child_units:
        return content

    try:
        module = ast.parse(content)
    except SyntaxError:
        return content

    class_nodes = [
        node
        for node in module.body
        if isinstance(node, ast.ClassDef)
    ]
    if not class_nodes:
        return content

    class_node = class_nodes[0]
    context_nodes = []

    for node in class_node.body:
        if isinstance(
            node,
            (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
        ):
            continue
        if isinstance(node, ast.Pass):
            continue
        if isinstance(node, ast.Expr):
            if (
                isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                context_nodes.append(node)
                continue
            if (
                isinstance(node.value, ast.Constant)
                and node.value.value is Ellipsis
            ):
                continue
        context_nodes.append(node)

    header = _get_class_header(content)
    context_parts = [header]

    for node in context_nodes:
        segment = ast.get_source_segment(content, node)
        if segment and segment.strip():
            context_parts.append(segment)

    context = "\n".join(context_parts).strip()

    if has_child_units and len(context_parts) == 1:
        return None

    return context or None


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

        if unit_type == "class":
            class_context = _get_class_context(unit, code_units)
            if class_context is None:
                continue
        else:
            class_context = unit["content"]

        chunk = {
            **unit,
            "content": class_context,
            "chunk_id": (
                f"{unit['file_path']}:"
                f"{unit['start_line']}-{unit['end_line']}"
            ),
        }
        chunks.append(chunk)

    return chunks
