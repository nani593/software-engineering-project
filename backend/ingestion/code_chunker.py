import ast
import json
from typing import Optional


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
                prefix = line[: column + 1].strip()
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

    class_nodes = [node for node in module.body if isinstance(node, ast.ClassDef)]
    if not class_nodes:
        return content

    class_node = class_nodes[0]
    context_nodes = []

    for node in class_node.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Pass):
            continue
        if isinstance(node, ast.Expr):
            if isinstance(node.value, ast.Constant) and isinstance(
                node.value.value, str
            ):
                context_nodes.append(node)
                continue
            if isinstance(node.value, ast.Constant) and node.value.value is Ellipsis:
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


def format_embedding_document(chunk: dict) -> str:
    """Use identical metadata during token budgeting and embedding."""
    if chunk["type"] == "documentation":
        section = " > ".join(
            filter(None, (chunk.get("parent_name"), chunk.get("name")))
        )
        return (
            f"Repository README: {chunk['file_path']}\n"
            f"Section: {section}\nDocumentation:\n{chunk['content']}"
        )
    return (
        f"\nCode type: {chunk['type']}\n"
        f"Function/Class name: {chunk.get('name')}\n"
        f"Parent: {chunk.get('parent_name')}\n"
        f"File: {chunk['file_path']}\n\n"
        f"Source code:\n{chunk['content']}\n"
    )


def _token_count(chunk: dict, tokenizer) -> int:
    encoded = tokenizer(
        format_embedding_document(chunk),
        add_special_tokens=True,
        truncation=False,
    )
    return len(encoded["input_ids"])


class _NeedsSourceSplit(ValueError):
    """A complete statement cannot fit into one embedding."""


def _content_bytes(text: str) -> int:
    """Count escaped UTF-8 bytes as serialized by the answer context packer."""
    return len(json.dumps(text, ensure_ascii=False).encode())


def _split_source(
    chunk: dict,
    tokenizer,
    limit: int,
    *,
    max_parts: int | None = None,
    max_content_bytes: int | None = None,
) -> list[dict]:
    """Bisect contiguous source, preferring newlines, without dropping text."""
    parts = []

    def split(text: str, line: int) -> None:
        if max_parts is not None and len(parts) >= max_parts:
            return
        if max_content_bytes is not None:
            if not text.strip():
                return
            if _content_bytes(text) > max_content_bytes:
                # Extremely long lines or runs of whitespace can use few tokens.
                # Bisect before tokenizing and never emit whitespace-only parts.
                middle = len(text) // 2
                cut = text.rfind("\n", middle // 2, middle) + 1 or middle
                split(text[:cut], line)
                split(text[cut:], line + text[:cut].count("\n"))
                return
        end = line + text.rstrip("\n").count("\n")
        part = {
            **chunk,
            "content": text,
            "start_line": line,
            "end_line": end,
            "chunk_id": f"{chunk['chunk_id']}:part{len(parts) + 1}",
        }
        if _token_count(part, tokenizer) <= limit:
            parts.append(part)
            return
        # Keep at least one non-whitespace character on each side.
        lower = len(text) - len(text.lstrip()) + 1
        upper = len(text.rstrip()) - 1
        if lower > upper:
            raise ValueError(f"Token budget too small for {chunk['chunk_id']}")
        middle = (lower + upper) // 2
        # Prefer a nearby line boundary. A long literal may occupy a single line.
        cut = (
            text.rfind("\n", (lower + middle) // 2, middle) + 1
            or text.find("\n", middle, (middle + upper) // 2) + 1
            or middle
        )
        split(text[:cut], line)
        split(text[cut:], line + text[:cut].count("\n"))

    split(chunk["content"], chunk["start_line"])
    return parts


def _split_oversized_function(
    chunk: dict,
    tokenizer,
    max_sequence_length: int,
) -> list[dict]:
    """Split a function/method at complete top-level statement boundaries."""
    try:
        module = ast.parse(chunk["content"])
    except SyntaxError as exc:
        raise _NeedsSourceSplit(
            f"Cannot safely split oversized chunk '{chunk['chunk_id']}': "
            "its source could not be parsed."
        ) from exc

    definitions = [
        node
        for node in module.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    if not definitions or not definitions[0].body:
        raise _NeedsSourceSplit(
            f"Oversized chunk '{chunk['chunk_id']}' has no splittable function body."
        )

    definition = definitions[0]
    lines = chunk["content"].splitlines(keepends=True)
    # Split only after complete statements. Preserve intervening comments,
    # decorators and whitespace, including multiple statements on one line.
    boundaries = sorted({node.end_lineno for node in definition.body} | {len(lines)})

    parts = []
    group_start = group_end = 0

    def make_part(start: int, end: int) -> dict:
        source_start = chunk["start_line"] + start
        source_end = chunk["start_line"] + end - 1
        part = {
            **chunk,
            "content": "".join(lines[start:end]),
            "start_line": source_start,
            "end_line": source_end,
            # An isolated nested definition can also have its own standalone chunk.
            "chunk_id": (
                f"{chunk['file_path']}:{source_start}-{source_end}:part{len(parts) + 1}"
            ),
        }
        return part

    for end in boundaries:
        candidate = make_part(group_start, end)

        if _token_count(candidate, tokenizer) <= max_sequence_length:
            group_end = end
            continue

        if group_end > group_start:
            parts.append(make_part(group_start, group_end))
            group_start = group_end
        group_end = end
        single_statement = make_part(group_start, group_end)

        if _token_count(single_statement, tokenizer) > max_sequence_length:
            raise _NeedsSourceSplit(
                f"Statement in oversized chunk '{chunk['chunk_id']}' "
                "exceeds the model token limit by itself; a safe "
                "statement-level split is not available."
            )

    if group_end > group_start:
        parts.append(make_part(group_start, group_end))

    if len(parts) < 2:
        raise _NeedsSourceSplit(
            f"Could not split oversized chunk '{chunk['chunk_id']}' "
            "into smaller chunks."
        )

    return parts


def create_code_chunks(
    code_units: list[dict],
    tokenizer=None,
    max_sequence_length: Optional[int] = None,
) -> list[dict]:
    """Create retrieval chunks and optionally split oversized functions.

    Pass the embedding model tokenizer and its sequence limit together to
    split oversized functions/methods at complete top-level statement
    boundaries. Small chunks remain unchanged. The embedder should retain its
    own length validation as a final safeguard.

    Class chunks intentionally coexist with method chunks: the class-level
    chunk retains documentation, attributes, and other class context that
    would otherwise be lost when methods are indexed individually.
    """
    if (tokenizer is None) != (max_sequence_length is None):
        raise ValueError("tokenizer and max_sequence_length must be provided together.")
    if max_sequence_length is not None and (
        not isinstance(max_sequence_length, int)
        or isinstance(max_sequence_length, bool)
        or max_sequence_length <= 0
    ):
        raise ValueError("max_sequence_length must be a positive integer.")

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
                f"{unit['file_path']}:{unit['start_line']}-{unit['end_line']}"
            ),
        }

        if (
            tokenizer is not None
            and _token_count(chunk, tokenizer) > max_sequence_length
        ):
            if unit_type in {"function", "method", "nested_function"}:
                try:
                    parts = _split_oversized_function(
                        chunk, tokenizer, max_sequence_length
                    )
                except _NeedsSourceSplit:
                    pass
                else:
                    chunks.extend(parts)
                    continue
            # Class context omits methods. Use original lines for accurate spans.
            source = {**chunk, "content": unit["content"]}
            chunks.extend(_split_source(source, tokenizer, max_sequence_length))
        else:
            chunks.append(chunk)

    return chunks
