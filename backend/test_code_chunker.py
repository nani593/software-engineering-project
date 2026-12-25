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


def test_class_context_and_method_chunks_are_both_preserved():
    class_content = (
        "class Client:\n"
        "    \"\"\"HTTP client configuration.\"\"\"\n"
        "    timeout = 10\n"
        "    def get(self):\n"
        "        return self.timeout"
    )
    code_units = [
        _unit("class", "Client", 1, 5, class_content),
        _unit(
            "method",
            "get",
            4,
            5,
            "def get(self):\n    return self.timeout",
            parent_name="Client",
        ),
    ]

    chunks = create_code_chunks(code_units)

    assert [chunk["type"] for chunk in chunks] == ["class", "method"]
    assert "HTTP client configuration." in chunks[0]["content"]
    assert "timeout = 10" in chunks[0]["content"]
    assert "def get" not in chunks[0]["content"]
    assert "return self.timeout" not in chunks[0]["content"]
    assert chunks[1]["parent_name"] == "Client"
    assert [chunk["chunk_id"] for chunk in chunks] == [
        "client.py:1-5",
        "client.py:4-5",
    ]


def test_class_with_only_methods_does_not_create_empty_context_chunk():
    code_units = [
        _unit("class", "Client", 1, 2, "class Client:\n    def get(self): pass"),
        _unit(
            "method",
            "get",
            2,
            2,
            "def get(self): pass",
            parent_name="Client",
        ),
    ]

    chunks = create_code_chunks(code_units)

    assert len(chunks) == 1
    assert chunks[0]["type"] == "method"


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


def test_nested_class_is_removed_from_outer_class_context():
    code_units = [
        _unit(
            "class",
            "Outer",
            1,
            5,
            "class Outer:\n    enabled = True\n    class Inner:\n"
            "        value = 1\n        def read(self): pass",
        ),
        _unit(
            "class",
            "Inner",
            3,
            5,
            "class Inner:\n    value = 1\n    def read(self): pass",
            parent_name="Outer",
        ),
        _unit(
            "method",
            "read",
            5,
            5,
            "def read(self): pass",
            parent_name="Inner",
        ),
    ]

    chunks = create_code_chunks(code_units)

    outer_chunk = next(chunk for chunk in chunks if chunk["name"] == "Outer")
    inner_chunk = next(chunk for chunk in chunks if chunk["name"] == "Inner")

    assert "enabled = True" in outer_chunk["content"]
    assert "class Inner" not in outer_chunk["content"]
    assert "value = 1" in inner_chunk["content"]
    assert "def read" not in inner_chunk["content"]


def test_same_named_classes_do_not_inherit_each_others_children():
    code_units = [
        _unit(
            "class",
            "Client",
            1,
            3,
            "class Client:\n    timeout = 10\n    def get(self): pass",
        ),
        _unit(
            "method",
            "get",
            3,
            3,
            "def get(self): pass",
            parent_name="Client",
        ),
        _unit("class", "Client", 10, 11, "class Client:\n    pass"),
    ]

    chunks = create_code_chunks(code_units)

    same_named_class = next(
        chunk for chunk in chunks
        if chunk["type"] == "class" and chunk["start_line"] == 10
    )
    assert same_named_class["content"] == "class Client:\n    pass"



class _CharacterTokenizer:
    def __call__(self, text, add_special_tokens=True, truncation=False):
        return {"input_ids": list(range((len(text) + 9) // 10))}


def test_oversized_function_is_split_at_statement_boundaries():
    from backend.ingestion.code_chunker import _token_count

    content = (
        "def calculate(argument_number):\n"
        "    first_result = calculate_value(argument_number)\n"
        "    second_result = calculate_value(argument_number)\n"
        "    third_result = calculate_value(argument_number)\n"
        "    fourth_result = calculate_value(argument_number)\n"
        "    return first_result + second_result + third_result + fourth_result"
    )
    unit = _unit("function", "calculate", 10, 15, content)

    chunks = create_code_chunks(
        [unit],
        tokenizer=_CharacterTokenizer(),
        max_sequence_length=24,
    )

    assert len(chunks) > 1
    assert len({chunk["chunk_id"] for chunk in chunks}) == len(chunks)
    assert all(
        _token_count(chunk, _CharacterTokenizer()) <= 24
        for chunk in chunks
    )
    assert "".join(chunk["content"] for chunk in chunks) == content
    lines = content.splitlines(keepends=True)
    for chunk in chunks:
        start = chunk["start_line"] - 10
        end = chunk["end_line"] - 9
        assert chunk["content"] == "".join(lines[start:end])
    assert chunks[1]["start_line"] == chunks[0]["end_line"] + 1
    assert chunks[-1]["end_line"] == 15


def test_tokenizer_aware_chunking_preserves_small_chunks():
    unit = _unit(
        "function",
        "small",
        3,
        4,
        "def small():\n    return 1",
    )

    chunks = create_code_chunks(
        [unit],
        tokenizer=_CharacterTokenizer(),
        max_sequence_length=100,
    )

    assert len(chunks) == 1
    assert chunks[0]["content"] == unit["content"]
    assert chunks[0]["chunk_id"] == "client.py:3-4"


def test_split_session_send_cites_only_contiguous_lines():
    source = (
        "def send(self, request, **kwargs):\r\n"
        "    response = self.adapter.send(request, **kwargs)\r\n"
        "    # Follow redirects when enabled\r\n"
        "    if allow_redirects:\r\n"
        "        history = list(self.resolve_redirects(response, request))\r\n"
        "    response.history = history\r\n"
        "    return response"
    )
    unit = _unit("method", "send", 752, 758, source, parent_name="Session")
    chunks = create_code_chunks([unit], _CharacterTokenizer(), 26)
    assert len(chunks) > 1
    assert "".join(c["content"] for c in chunks) == source
    lines = source.splitlines(keepends=True)
    for chunk in chunks:
        start, end = chunk["start_line"], chunk["end_line"]
        assert chunk["content"] == "".join(lines[start - 752:end - 751])
        assert chunk["chunk_id"].startswith(f"client.py:{start}-{end}:")


def test_tokenizer_and_limit_must_be_provided_together():
    import pytest

    unit = _unit("function", "small", 1, 2, "def small():\n    return 1")

    with pytest.raises(ValueError, match="provided together"):
        create_code_chunks([unit], tokenizer=_CharacterTokenizer())


def test_source_fallback_preserves_long_statements_and_class_line_numbers():
    from backend.ingestion.code_chunker import _token_count

    tokenizer = _CharacterTokenizer()
    for kind, header in [("class", "class Data:"), ("function", "def data():")]:
        source = header + "\n    value = '" + "abc " * 160 + "'\n    done = True"
        unit = _unit(kind, "data", 11, 13, source)
        chunks = create_code_chunks([unit], tokenizer, 24)
        assert len(chunks) > 1
        assert len({part["chunk_id"] for part in chunks}) == len(chunks)
        assert "".join(part["content"] for part in chunks) == source
        line = 11
        for part in chunks:
            assert _token_count(part, tokenizer) <= 24
            assert part["start_line"] == line
            assert part["end_line"] == line + part["content"].rstrip("\n").count("\n")
            line += part["content"].count("\n")
