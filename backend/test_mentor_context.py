"""Offline tests for mentor context packing. No provider calls."""

import json
from dataclasses import replace
from unittest.mock import Mock
from uuid import UUID

import pytest

from backend import answer
from backend.search import SearchHit


def hit(name, *, path="flow.py", content=None, start=10):
    content = content or f"def {name}():\n    return 1\n"
    # GitHub counts LF-delimited physical lines, not Unicode line separators.
    line_count = len(content.rstrip("\n").split("\n"))
    end = start + line_count - 1
    return SearchHit(
        repository_id=UUID(int=1),
        chunk_id=f"{path}:{start}-{end}:{name}",
        file_path=path,
        start_line=start,
        end_line=end,
        name=name,
        parent_name=None,
        chunk_type="function",
        content=content,
        score=0.1,
        source_url=f"https://github.com/example/project/blob/abc/{path}#L{start}-L{end}",
    )


def mentor_answer(*args, **kwargs):
    return answer.generate_answer(*args, **kwargs, mentor=True)


def fake_model(claims, *, mentor=True):
    if mentor:
        claims = [{"kind": "existing", **claim} for claim in claims]
    model = Mock()
    model.invoke.return_value.content = json.dumps({"claims": claims})
    return model


def test_context_v2_keeps_cross_file_call_path(monkeypatch):
    question = "How does request processing happen?"
    hits = [
        hit("handle", content="def handle():\n    return validate()\n", start=1),
        hit("validate", content="def validate():\n    return dispatch()\n", start=3),
        hit("dispatch", content="def dispatch():\n    return persist()\n", start=5),
        hit("persist", path="storage.py", start=20),
    ]
    # Demonstrate the current heuristic's loss before trying the alternative.
    assert answer._focus_evidence(question, hits) == hits[:3]
    model = fake_model([{"text": "Persists the result.", "sources": [3, 4]}])
    result = mentor_answer(question, hits, llm=model, prompt_budget=8192)
    assert result.sources == (hits[2], hits[3])
    messages = model.invoke.call_args.args[0]
    payload = json.loads(messages[1][1])
    assert [x["path"] for x in payload["excerpts"]] == [
        "flow.py",
        "flow.py",
        "flow.py",
        "storage.py",
    ]
    assert len((messages[0][1] + messages[1][1]).encode("utf-8")) <= 8192


def test_context_v2_clips_whole_lines_and_keeps_small_excerpts(monkeypatch):
    question = "Where is checksum validated?"
    many_lines = [
        "def validate():\n",
        *['    payload = "界🙂"\n' for _ in range(90)],
        "    checksum = verify_digest(payload)\n",
        *["    payload = 0\n" for _ in range(20)],
    ]
    large = hit("validate", content="".join(many_lines), start=100)
    small = hit("verify_digest", path="digest.py", start=30)
    model = fake_model([{"text": "Checksum verified.", "sources": [1, 2]}])
    budget = 3200
    result = mentor_answer(question, [large, small], llm=model, prompt_budget=budget)
    window, preserved = result.sources
    assert preserved == small
    assert window.chunk_id == large.chunk_id
    assert "checksum = verify_digest(payload)" in window.content
    start_offset = window.start_line - large.start_line
    end_offset = window.end_line - large.start_line + 1
    assert window.content == "".join(many_lines[start_offset:end_offset])
    assert window.source_url == (
        "https://github.com/example/project/blob/abc/flow.py"
        f"#L{window.start_line}-L{window.end_line}"
    )
    assert window.end_line < large.end_line or window.start_line > large.start_line
    messages = model.invoke.call_args.args[0]
    serialized = messages[1][1]
    assert len((messages[0][1] + serialized).encode("utf-8")) <= budget
    excerpts = json.loads(serialized)["excerpts"]
    assert [x["id"] for x in excerpts] == [1, 2]
    assert excerpts[0]["content"] == window.content
    assert excerpts[0]["start_line"] == window.start_line
    assert excerpts[0]["end_line"] == window.end_line


def test_context_v2_never_slices_noncontiguous_class_or_bad_source_url():
    content = "\n".join("x = '界' * 50" for _ in range(300))
    synthetic = replace(hit("Class", content=content), chunk_type="class")
    wrong_url = replace(
        hit("bad", content=content), source_url="https://github.com/a/b"
    )
    real = hit("small", path="small.py")
    selected, payload = answer._pack_context_v2(
        "What is x?", [synthetic, wrong_url, real], 2700
    )
    assert selected == [real]
    assert json.loads(payload)["excerpts"][0]["id"] == 1


def test_context_v2_never_splits_oversized_single_line():
    huge = hit("large", content='x = "' + "界" * 2000 + '"')
    small = hit("small", path="small.py")
    selected, payload = answer._pack_context_v2("What is x?", [huge, small], 2700)
    assert selected == [small]
    assert json.loads(payload)["excerpts"][0]["content"] == small.content


def test_context_v2_retries_full_share_if_no_candidate_fits():
    hits = [hit("a", content="x = " + "1" * 150), hit("b", content="y = " + "2" * 150)]
    question = "What is x?"
    one_excerpt_size = len(answer.MENTOR_SYSTEM_PROMPT.encode()) + len(
        (
            '{"question": '
            + json.dumps(question)
            + ', "excerpts": ['
            + answer._excerpt_json(hits[0], 1)
            + "]}"
        ).encode()
    )
    selected, payload = answer._pack_context_v2(question, hits, one_excerpt_size)
    assert selected == [hits[0]]
    assert len((answer.MENTOR_SYSTEM_PROMPT + payload).encode()) == one_excerpt_size


def test_context_experiment_default_preserves_existing_strategy(monkeypatch):
    huge = hit("huge", content='x = "' + "界" * 2000 + '"')
    small = hit("small", path="small.py")
    model = fake_model([{"text": "Details.", "sources": [1]}], mentor=False)
    result = answer.generate_answer(
        "why?", [huge, small], llm=model, prompt_budget=2700
    )
    assert result.sources == (small,)


def test_context_v2_actionable_abstention_no_evidence(monkeypatch):
    model = fake_model([])
    result = mentor_answer("How?", [], llm=model)
    assert result == answer.Answer(answer.ACTIONABLE_NO_EVIDENCE, ())
    model.invoke.assert_not_called()
    result = mentor_answer("How?", [hit("a")], llm=model)
    assert result == answer.Answer(answer.ACTIONABLE_NO_EVIDENCE, ())
    model.invoke.assert_called_once()


def test_context_v2_abstains_without_provider_if_budget_cannot_fit(monkeypatch):
    model = fake_model([{"text": "Unsupported.", "sources": [1]}])
    result = mentor_answer("How?", [hit("a")], llm=model, prompt_budget=1)
    assert result == answer.Answer(answer.CONTEXT_LIMITED_EVIDENCE, ())
    model.invoke.assert_not_called()
    with pytest.raises(answer.ContextBudgetError):
        mentor_answer("How?", [hit("a")], llm=model, prompt_budget=-1)


def test_context_v2_keeps_citation_validation_and_repository_scope(monkeypatch):
    model = fake_model([{"text": "Unsupported.", "sources": [9]}])
    with pytest.raises(answer.InvalidModelResponseError):
        mentor_answer("How?", [hit("a")], llm=model)
    model.reset_mock()
    other = replace(hit("other"), repository_id=UUID(int=2))
    with pytest.raises(answer.RepositoryScopeError):
        mentor_answer("How?", [hit("a"), other], llm=model)
    model.invoke.assert_not_called()
