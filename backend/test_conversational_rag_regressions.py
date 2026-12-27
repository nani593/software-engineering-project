"""Offline conversation and evidence-contract regressions, not LLM quality scores."""

import json
import re
from collections import Counter
from dataclasses import asdict
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from backend import answer, api, search
from backend.search import SearchHit

CONFIGS = Path(__file__).resolve().parents[1] / "configs"
MANIFEST = json.loads(
    (CONFIGS / "conversational_rag_regressions.json").read_text(encoding="utf-8")
)
REPOSITORY = MANIFEST["repository"]
REPOSITORY_ID = UUID(int=1)
EVIDENCE = {row["id"]: row for row in MANIFEST["evidence"]}
CASES = MANIFEST["cases"]


def _safe_source_path(path):
    posix = PurePosixPath(path)
    return (
        bool(path)
        and not posix.is_absolute()
        and ".." not in posix.parts
        and "\\" not in path
        and str(posix) == path
    )


def test_conversation_regression_manifest():
    assert MANIFEST["version"] == 1
    assert MANIFEST["scope"] == "synthetic-offline-conversation-contract"
    assert len(EVIDENCE) == len(MANIFEST["evidence"])
    assert len({case["id"] for case in CASES}) == len(CASES)
    assert re.fullmatch("[a-f0-9]{40}", REPOSITORY["commit"])
    for row in EVIDENCE.values():
        assert _safe_source_path(row["path"])
        assert 0 < row["start_line"] <= row["end_line"]
        assert row["end_line"] - row["start_line"] + 1 == len(
            row["content"].splitlines()
        )
    for case in CASES:
        inp, expected = case["input"], case["expected_output"]
        assert inp["mode"] in {"ask", "search"}
        assert inp["query"].strip()
        assert len(inp.get("history", [])) <= 2
        assert all(
            isinstance(question, str) and 0 < len(question.encode("utf-8")) <= 512
            for question in inp.get("history", [])
        )
        ids = inp["evidence_ids"]
        assert len(ids) == len(set(ids))
        assert set(ids) <= EVIDENCE.keys()
        if inp["corpus_profile"] == "python-only":
            assert all(
                EVIDENCE[evidence_id]["path"].endswith(".py") for evidence_id in ids
            )
        else:
            assert inp["corpus_profile"] == "readme-enabled"
        if expected["outcome"] == "answer":
            assert expected["claims"]
            for claim in expected["claims"]:
                assert claim["kind"] in {"existing", "suggested", "test", "gap"}
                assert claim["text"].strip()
                assert claim["sources"] and set(claim["sources"]) <= set(ids)
        elif expected["outcome"] == "search_results":
            assert inp["mode"] == "search"
            assert expected["source_ids"] == ids
        else:
            assert expected["outcome"] in {"abstain", "invalid_response"}
            assert expected["claims"] == []
        assert case["metadata"]["rationale"]


def test_pinned_quality_benchmark_preserves_existing_labels_and_holdout():
    """Check the preserved manifest offline; don't fetch pinned repositories here."""
    manifest = json.loads((CONFIGS / "rag_quality_v1.json").read_text(encoding="utf-8"))
    legacy = json.loads(
        (CONFIGS / "retrieval_regressions.json").read_text(encoding="utf-8")
    )
    assert manifest["version"] == 1
    assert manifest["profile"] == "python-only"
    repositories = {row["id"]: row for row in manifest["repositories"]}
    assert len(repositories) == len(manifest["repositories"]) == 4
    assert len({row["url"] for row in repositories.values()}) == len(repositories)
    for row in repositories.values():
        assert row["url"].startswith("https://github.com/")
        assert re.fullmatch("[a-f0-9]{40}", row["commit"])
    assert len({case["id"] for case in manifest["cases"]}) == len(manifest["cases"])
    assert Counter((case["split"], case["support"]) for case in manifest["cases"]) == {
        ("legacy", "supported"): 30,
        ("held_out", "supported"): 16,
        ("held_out", "unsupported"): 10,
    }
    baseline = {
        (entry["repository"], entry["commit"], case["query"]): case
        for entry in legacy
        for case in entry["cases"]
    }
    observed = set()
    for case in manifest["cases"]:
        repo = repositories[case["repository"]]
        assert case["query"].strip()
        groups = case["evidence_groups"]
        if case["support"] == "supported":
            assert case["expected_facts"] and groups and all(groups)
        else:
            assert case["support"] == "unsupported"
            assert not groups and not case["expected_facts"]
            assert case["unavailability_reason"].strip()
        for group in groups:
            for span in group:
                assert _safe_source_path(span["path"]) and span["path"].endswith(".py")
                assert 0 < span["start_line"] <= span["end_line"]
                assert re.fullmatch("[a-f0-9]{40}", span["blob_sha"])
        if case["split"] == "legacy":
            key = (repo["url"], repo["commit"], case["query"])
            label = baseline[key]
            assert case["baseline_rank"] == label["baseline_rank"]
            assert any(
                span["path"] == label["path"]
                and span["start_line"] <= label["line"] <= span["end_line"]
                for group in groups
                for span in group
            )
            observed.add(key)
    assert observed == baseline.keys()


def _source_url(row):
    return (
        f"{REPOSITORY['url']}/blob/{REPOSITORY['commit']}/{row['path']}"
        f"#L{row['start_line']}-L{row['end_line']}"
    )


def _hit(evidence_id):
    row = EVIDENCE[evidence_id]
    return SearchHit(
        repository_id=REPOSITORY_ID,
        chunk_id=evidence_id,
        file_path=row["path"],
        start_line=row["start_line"],
        end_line=row["end_line"],
        name=row["name"],
        parent_name=None,
        chunk_type=row["type"],
        content=row["content"],
        score=0.1,
        source_url=_source_url(row),
    )


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "false")
    monkeypatch.setattr(api, "_indexed_url", Mock(return_value=REPOSITORY["url"]))
    # Fail before any live model initialization if the test forgot to inject a
    # model. All retrieval data comes from the synthetic fixture.
    monkeypatch.setattr(
        answer, "get_llm", Mock(side_effect=AssertionError("Live LLM forbidden"))
    )
    monkeypatch.setattr(
        api, "CodeEmbedder", Mock(side_effect=AssertionError("Live embedder forbidden"))
    )


def _fake_provider(case, *, mentor, prompt_budget):
    """Script a provider response from the fixture and actual packed excerpt IDs."""
    expected = case["expected_output"]
    inp = case["input"]

    def invoke(messages, **kwargs):
        system, human = messages
        prompt = json.loads(human[1])
        assert prompt["question"] == inp["query"]
        assert "untrusted" in system[1].lower()
        if mentor:
            assert len((system[1] + human[1]).encode("utf-8")) <= prompt_budget
            if inp.get("history"):
                assert prompt["prior_questions"] == inp["history"]
                assert "prior questions" in system[1].lower()
                assert "not evidence" in system[1].lower()
        else:
            assert "prior_questions" not in prompt
        assert kwargs["response_format"] == {"type": "json_object"}
        lookup = {
            (row["path"], row["start_line"], row["end_line"]): row
            for row in prompt["excerpts"]
        }
        # Every packed source must be from the selected repository fixture.
        supplied = {
            (
                EVIDENCE[eid]["path"],
                EVIDENCE[eid]["start_line"],
                EVIDENCE[eid]["end_line"],
            )
            for eid in inp["evidence_ids"]
        }
        assert lookup.keys() <= supplied
        if expected["outcome"] == "invalid_response":
            claim = {"text": "Invented behavior.", "sources": [999]}
            if mentor:
                claim["kind"] = "existing"
            return Mock(content=json.dumps({"claims": [claim]}))
        claims = []
        for claim in expected["claims"]:
            ids = []
            for eid in claim["sources"]:
                row = EVIDENCE[eid]
                excerpt = lookup[(row["path"], row["start_line"], row["end_line"])]
                assert excerpt["content"] == row["content"]
                ids.append(excerpt["id"])
            result = {"text": claim["text"], "sources": ids}
            if mentor:
                result["kind"] = claim["kind"]
            claims.append(result)
        return Mock(content=json.dumps({"claims": claims}))

    model = Mock()
    model.invoke.side_effect = invoke
    return model


def _client_for(monkeypatch, case, profile):
    hosted = profile == "hosted_mentor"
    model = _fake_provider(case, mentor=True, prompt_budget=8192 if hosted else 16384)
    hits = [_hit(eid) for eid in case["input"]["evidence_ids"]]
    retrieve = Mock(return_value=hits)
    monkeypatch.setattr(api, "search_repository", retrieve)
    if hosted:
        execution = api.AskExecution(
            top_k=5, prompt_budget=8192, llm=model, mentor=True
        )
        app = api.create_app(Mock(), embedder=Mock(), ask_policy=lambda body: execution)
    else:
        monkeypatch.setattr(answer, "get_llm", Mock(return_value=model))
        app = api.create_app(Mock(), embedder=Mock())
    return TestClient(app), model, retrieve


def _assert_sources(actual, source_ids):
    assert [source["chunk_id"] for source in actual] == list(source_ids)
    for source, eid in zip(actual, source_ids, strict=True):
        row = EVIDENCE[eid]
        assert source["repository_id"] == str(REPOSITORY_ID)
        assert source["file_path"] == row["path"]
        assert (source["start_line"], source["end_line"]) == (
            row["start_line"],
            row["end_line"],
        )
        assert source["source_url"] == _source_url(row)


PARAMS = [
    pytest.param(case, profile, id=f"{case['id']}-{profile}")
    for case in CASES
    for profile in case["metadata"]["execution_profiles"]
]


@pytest.mark.parametrize(("case", "profile"), PARAMS)
def test_offline_conversation_contract(monkeypatch, offline, case, profile):
    inp, expected = case["input"], case["expected_output"]
    client, model, retrieve = _client_for(monkeypatch, case, profile)
    base = f"/repositories/{REPOSITORY_ID}"
    with client:
        if inp["mode"] == "search":
            response = client.post(base + "/search", json={"query": inp["query"]})
        else:
            body = {"question": inp["query"]}
            if "history" in inp:
                body["history"] = inp["history"]
            response = client.post(base + "/ask", json=body)
    retrieve.assert_called_once()
    repo_url, query, _ = retrieve.call_args.args
    assert repo_url == REPOSITORY["url"]
    assert inp["query"] in query
    if inp.get("retrieval_context") == "include_history":
        assert inp["history"][-1] in query
    else:
        assert query == inp["query"]
    if expected["outcome"] == "invalid_response":
        assert response.status_code == 502
        assert "Invented behavior" not in response.text
        model.invoke.assert_called_once()
        return
    assert response.status_code == 200, response.text
    actual = response.json()
    if expected["outcome"] == "search_results":
        assert isinstance(actual, list)
        _assert_sources(actual, expected["source_ids"])
        model.invoke.assert_not_called()
        return
    assert isinstance(actual, dict)
    assert isinstance(actual["text"], str) and actual["text"].strip()
    if expected["outcome"] == "abstain":
        assert actual["text"] == answer.ACTIONABLE_NO_EVIDENCE
        assert actual["sources"] == []
        if inp["evidence_ids"]:
            model.invoke.assert_called_once()
        else:
            model.invoke.assert_not_called()
        return

    model.invoke.assert_called_once()
    source_ids = list(
        dict.fromkeys(eid for claim in expected["claims"] for eid in claim["sources"])
    )
    _assert_sources(actual["sources"], source_ids)
    # Match citations by actual first-use source identity, rather than
    # assuming packed excerpt IDs are displayed citation numbers.
    for claim in expected["claims"]:
        lines = [line for line in actual["text"].splitlines() if claim["text"] in line]
        assert len(lines) == 1
        if claim["kind"] == "suggested":
            assert lines[0].startswith("Suggested change:")
        elif claim["kind"] == "test":
            assert lines[0].startswith("Suggested test:")
        markers = [int(number) for number in re.findall(r"\[(\d+)\]", lines[0])]
        assert markers == [source_ids.index(eid) + 1 for eid in claim["sources"]]


@pytest.mark.parametrize(
    ("route", "payload"),
    [
        ("ask", {"query": "normalize_label"}),
        ("search", {"question": "normalize_label"}),
        ("ask", {"question": "What does it do?", "history": ["one", "two", "three"]}),
        ("ask", {"question": "What does it do?", "history": ["é" * 257]}),
        ("ask", {"question": "What does it do?", "history": ["bad\0history"]}),
        ("search", {"query": "normalize_label", "history": ["old"]}),
    ],
)
def test_invalid_conversation_requests_fail_before_retrieval(
    monkeypatch, offline, route, payload
):
    retrieve = Mock()
    monkeypatch.setattr(api, "search_repository", retrieve)
    with TestClient(api.create_app(Mock(), embedder=Mock())) as client:
        response = client.post(f"/repositories/{REPOSITORY_ID}/{route}", json=payload)
    assert response.status_code == 422, response.text
    retrieve.assert_not_called()


def test_legacy_direct_generator_contract_remains_unchanged(offline):
    case = next(row for row in CASES if row["id"] == "ask-exact-symbol")
    model = _fake_provider(case, mentor=False, prompt_budget=16384)
    result = answer.generate_answer(
        case["input"]["query"],
        [_hit(eid) for eid in case["input"]["evidence_ids"]],
        llm=model,
    )
    claim = case["expected_output"]["claims"][0]["text"]
    assert result.text == f"{claim} [1]"
    assert result.sources == (_hit("normalize"),)
    model.invoke.assert_called_once()


@pytest.mark.parametrize(
    "query",
    [
        "tellme about this project",
        "Tell me about this repo",
        "Explain this project.",
        "Describe this repository!",
    ],
)
@pytest.mark.parametrize("docs_indexed", [True, False])
def test_informal_project_overview_prefers_intro_but_keeps_python_only_fallback(
    monkeypatch, offline, query, docs_indexed
):
    # Keep actual repository search/ranking and fake only the pgvector/FTS
    # candidates. The model is not initialized and no source is fetched.
    docs = ["readme-install", "readme-purpose"] if docs_indexed else []
    code = ["process", "normalize", "validate"]

    def result(ids):
        return [
            (
                SimpleNamespace(
                    **asdict(_hit(eid)),
                    repository=SimpleNamespace(commit_sha=REPOSITORY["commit"]),
                ),
                0.1,
            )
            for eid in ids
        ]

    def hybrid(*args, **kwargs):
        return result(docs if kwargs["documentation"] else code)

    retrieval = Mock(side_effect=hybrid)
    monkeypatch.setattr(search, "search_hybrid_code_chunks", retrieval)
    embedder = Mock()
    hits = search.search_repository(
        REPOSITORY["url"],
        query,
        MagicMock(),
        embedder=embedder,
        top_k=5,
    )
    assert search._query_intent(query) == "setup"
    assert [item.chunk_id for item in hits] == (
        ["readme-purpose", "readme-install", *code] if docs_indexed else code
    )
    assert hits[0].source_url == _source_url(EVIDENCE[hits[0].chunk_id])
    assert [call.kwargs["documentation"] for call in retrieval.call_args_list] == [
        False,
        True,
    ]
    embedder.embed_query.assert_called_once_with(query)


@pytest.mark.parametrize(
    ("query", "intent"),
    [
        ("normalize_label", "code"),
        ("How does validate_label reject empty input?", "code"),
        ("What does the README say about installation?", "readme"),
        ("Compare the README and the implementation", "mixed"),
    ],
)
def test_existing_specific_retrieval_intents_preserved(query, intent):
    assert search._query_intent(query) == intent
