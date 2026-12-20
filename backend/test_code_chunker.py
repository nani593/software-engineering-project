from backend.ingestion.code_chunker import create_code_chunks


def _unit(
    unit_type,
    name,
    start_line,
    end_line,
    content,
    parent_name=None,
    file_path="client.py",
):
    return {
        "file_path": file_path,
        "name": name,
        "type": unit_type,
        "parent_name": parent_name,
        "parent_type": "class" if parent_name else None,
        "start_line": start_line,
        "end_line": end_line,
        "content": content,
    }


def test_class_and_method_chunks_are_both_preserved():
    class_content = (
        "class Client:\n"
        "    timeout = 10\n"
        "    def get(self):\n"
        "        return self.timeout"
    )
    code_units = [
        _unit("class", "Client", 1, 4, class_content),
        _unit(
            "method",
            "get",
            3,
            4,
            "def get(self):\n    return self.timeout",
            parent_name="Client",
        ),
    ]

    chunks = create_code_chunks(code_units)

    assert [chunk["type"] for chunk in chunks] == ["class", "method"]
    assert chunks[0]["content"] == class_content
    assert "timeout = 10" in chunks[0]["content"]
    assert chunks[1]["parent_name"] == "Client"
    assert [chunk["chunk_id"] for chunk in chunks] == [
        "client.py:1-4",
        "client.py:3-4",
    ]


def test_class_without_methods_is_preserved():
    class_unit = _unit(
        "class",
        "Settings",
        1,
        2,
        "class Settings:\n    enabled = True",
    )

    chunks = create_code_chunks([class_unit])

    assert len(chunks) == 1
    assert chunks[0]["type"] == "class"
    assert chunks[0]["content"] == class_unit["content"]


def test_imports_are_excluded_and_module_functions_are_preserved():
    code_units = [
        _unit("import", None, 1, 1, "import requests"),
        _unit(
            "function",
            "make_request",
            3,
            5,
            "def make_request():\n    pass",
        ),
    ]

    chunks = create_code_chunks(code_units)

    assert len(chunks) == 1
    assert chunks[0]["type"] == "function"
    assert chunks[0]["name"] == "make_request"
    assert chunks[0]["chunk_id"] == "client.py:3-5"


def test_same_named_classes_in_different_locations_are_not_collapsed():
    code_units = [
        _unit("class", "Client", 1, 2, "class Client: pass"),
        _unit(
            "class",
            "Client",
            10,
            11,
            "class Client: pass",
            file_path="other.py",
        ),
    ]

    chunks = create_code_chunks(code_units)

    assert len(chunks) == 2
    assert [chunk["chunk_id"] for chunk in chunks] == [
        "client.py:1-2",
        "other.py:10-11",
    ]


def main():
    """Manual smoke test against the locally cloned sample repository."""
    from collections import Counter

    from backend.ingestion.code_parser import parse_python_files

    repository_path = "data/repositories/psf_requests"
    code_units = parse_python_files(repository_path)
    chunks = create_code_chunks(code_units)

    print(f"\nTotal code units: {len(code_units)}")
    print(f"Total code chunks: {len(chunks)}")
    print("\nChunk breakdown:")
    for chunk_type, count in Counter(
        chunk["type"] for chunk in chunks
    ).items():
        print(f"{chunk_type}: {count}")

    print("\nSample chunks:")
    for chunk in chunks[:5]:
        print("\n" + "=" * 60)
        print(f"Type: {chunk['type']}")
        print(f"Name: {chunk['name']}")
        print(f"Parent: {chunk['parent_name']}")
        print(f"File: {chunk['file_path']}")
        print(f"Lines: {chunk['start_line']} - {chunk['end_line']}")
        print(f"Chunk ID: {chunk['chunk_id']}")
        print(f"Code:\n{chunk['content'][:500]}")


if __name__ == "__main__":
    main()
