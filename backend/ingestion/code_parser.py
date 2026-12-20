
from pathlib import Path

import tree_sitter_python as tspython
from tree_sitter import Language, Parser


PYTHON_LANGUAGE = Language(tspython.language())
parser = Parser(PYTHON_LANGUAGE)

DEFINITION_TYPES = {
    "function_definition",
    "class_definition",
}

IMPORT_TYPES = {
    "import_statement",
    "import_from_statement",
}


def extract_code_units(file_path: Path) -> list[dict]:
    source_code = file_path.read_bytes()
    tree = parser.parse(source_code)

    if tree is None:
        return []

    code_units = []

    def traverse(node, parent_scope=None):
        current_scope = parent_scope

        if node.type in DEFINITION_TYPES:
            name_node = node.child_by_field_name("name")

            name = (
                source_code[
                    name_node.start_byte:name_node.end_byte
                ].decode("utf-8", errors="replace")
                if name_node else None
            )

            if node.type == "class_definition":
                unit_type = "class"
            elif parent_scope is None:
                unit_type = "function"
            elif parent_scope["type"] == "class":
                unit_type = "method"
            else:
                unit_type = "nested_function"

            code = source_code[
                node.start_byte:node.end_byte
            ].decode("utf-8", errors="replace")

            code_units.append({
                "file_path": str(file_path),
                "name": name,
                "type": unit_type,
                "parent_name": (
                    parent_scope["name"] if parent_scope else None
                ),
                "parent_type": (
                    parent_scope["type"] if parent_scope else None
                ),
                "start_line": node.start_point.row + 1,
                "end_line": node.end_point.row + 1,
                "content": code,
            })

            current_scope = {
                "name": name,
                "type": unit_type,
            }

        elif node.type in IMPORT_TYPES:
            code = source_code[
                node.start_byte:node.end_byte
            ].decode("utf-8", errors="replace")

            code_units.append({
                "file_path": str(file_path),
                "name": None,
                "type": "import",
                "parent_name": (
                    parent_scope["name"] if parent_scope else None
                ),
                "parent_type": (
                    parent_scope["type"] if parent_scope else None
                ),
                "start_line": node.start_point.row + 1,
                "end_line": node.end_point.row + 1,
                "content": code,
            })

        for child in node.children:
            traverse(child, current_scope)

    traverse(tree.root_node)

    return code_units


def parse_python_files(repository_path: str) -> list[dict]:
    root = Path(repository_path).resolve()

    if not root.is_dir():
        raise NotADirectoryError(root)

    all_code_units = []

    for file_path in root.rglob("*.py"):
        if file_path.is_symlink():
            continue

        try:
            units = extract_code_units(file_path)
            all_code_units.extend(units)

        except (OSError, ValueError) as exc:
            print(f"Could not parse {file_path}: {exc}")

    return all_code_units
