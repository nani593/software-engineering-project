from unittest.mock import MagicMock, Mock
from uuid import UUID

import pytest

from backend import answer
from backend.core import observability
from backend.search import SearchHit


def _hit():
    return SearchHit(
        UUID(int=1),
        "private_symbol",
        "private_file.py",
        1,
        2,
        "private_symbol",
        None,
        "function",
        "private source excerpt",
        0.1,
    )


def _enable(monkeypatch, client):
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "public")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "secret")
    monkeypatch.setattr(observability, "_get_langfuse_client", lambda: client)


def _span(index: int, trace_id: str = "a" * 32):
    span = Mock()
    span.id = f"{index:016x}"
    span.trace_id = trace_id
    return span


def _model():
    model = Mock()
    model.invoke.return_value.content = (
        '{"claims":[{"text":"private answer","sources":[1]}]}'
    )
    model.invoke.return_value.usage_metadata = {
        "input_tokens": 23,
        "output_tokens": 4,
        "total_tokens": 27,
    }
    return model


def test_answer_tracing_records_metadata_and_usage_only(monkeypatch):
    root, pack, generation = [_span(i) for i in range(1, 4)]
    client = Mock()
    client.start_observation.return_value = root
    root.start_observation.side_effect = [pack, generation]
    _enable(monkeypatch, client)
    result = answer.generate_answer(
        "private question", [_hit()], llm=_model(), prompt_budget=2048
    )
    calls = (
        client.start_observation.call_args_list + root.start_observation.call_args_list
    )
    assert [call.kwargs["name"] for call in calls] == [
        "answer-flow",
        "context-packing",
        "generate-answer",
    ]
    assert calls[2].kwargs == {
        "name": "generate-answer",
        "as_type": "generation",
        "model": "openai/gpt-oss-20b",
        "metadata": {
            "feature": "repository-qa",
            "provider": "groq",
            "retrieved_excerpt_count": 1,
            "prompt_budget_bytes": 2048,
        },
        "model_parameters": {"temperature": 0, "response_format": "json_object"},
    }
    client.start_observation.assert_called_once()
    assert root.start_observation.call_count == 2
    generation.update.assert_called_once_with(usage_details={"input": 23, "output": 4})
    for span in (root, pack, generation):
        span.end.assert_called_once_with()
    trace_data = repr(calls) + repr(
        [s.update.call_args_list for s in (root, pack, generation)]
    )
    for private_value in (
        "private question",
        "private source excerpt",
        "private answer",
        "private_file.py",
    ):
        assert private_value not in trace_data
    assert result.text == "private answer [1]"


def test_answer_generation_does_not_trace_without_explicit_opt_in(monkeypatch):
    monkeypatch.delenv("LANGFUSE_TRACING_ENABLED", raising=False)
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "public")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "secret")
    client = Mock()
    monkeypatch.setattr(observability, "_get_langfuse_client", lambda: client)
    answer.generate_answer("why?", [_hit()], llm=_model())
    client.start_observation.assert_not_called()


def test_generation_failure_is_recorded_without_error_text(monkeypatch):
    root, pack, generation = [_span(i) for i in range(1, 4)]
    client = Mock()
    client.start_observation.return_value = root
    root.start_observation.side_effect = [pack, generation]
    _enable(monkeypatch, client)
    model = Mock()
    model.invoke.side_effect = ValueError("private provider error")

    with pytest.raises(ValueError, match="private provider error"):
        answer.generate_answer("why?", [_hit()], llm=model)

    for observation in (root, generation):
        observation.update.assert_called_once_with(
            level="ERROR", status_message="ValueError"
        )
        assert "private provider error" not in repr(observation.update.call_args)
    for observation in (root, pack, generation):
        observation.end.assert_called_once_with()


def test_telemetry_start_failure_keeps_answer_available(monkeypatch):
    client = Mock()
    client.start_observation.side_effect = RuntimeError("sensitive SDK error")
    _enable(monkeypatch, client)
    model = _model()
    result = answer.generate_answer("why?", [_hit()], llm=model)
    assert result.text == "private answer [1]"
    model.invoke.assert_called_once()


def test_telemetry_update_and_end_failure_keep_original_provider_error(monkeypatch):
    client = Mock()
    span = _span(1)
    client.start_observation.return_value = span
    span.start_observation.return_value = span
    span.update.side_effect = RuntimeError("sensitive SDK error")
    span.end.side_effect = RuntimeError("sensitive SDK error")
    _enable(monkeypatch, client)
    error = ValueError("original provider error")
    model = Mock()
    model.invoke.side_effect = error
    with pytest.raises(ValueError) as raised:
        answer.generate_answer("why?", [_hit()], llm=model)
    assert raised.value is error
    model.invoke.assert_called_once()


def test_nested_context_restores_parent_and_does_not_leak_across_traces(monkeypatch):
    root, child, sibling, next_root = [_span(i) for i in range(1, 5)]
    client = Mock()
    client.start_observation.side_effect = [root, next_root]
    root.start_observation.side_effect = [child, sibling]
    _enable(monkeypatch, client)
    with observability.trace_span("root"):
        with observability.trace_span("child"):
            pass
        with observability.trace_span("sibling"):
            pass
    with observability.trace_span("next-root"):
        pass
    assert [
        call.kwargs["name"] for call in client.start_observation.call_args_list
    ] == ["root", "next-root"]
    assert [call.kwargs["name"] for call in root.start_observation.call_args_list] == [
        "child",
        "sibling",
    ]
    child.start_observation.assert_not_called()


def test_score_and_flush_fail_open(monkeypatch):
    client = Mock()
    _enable(monkeypatch, client)
    span = _span(1)
    observability.score_trace(span, "retrieval-recall", 0.5)
    span.score_trace.assert_called_once_with(
        name="retrieval-recall", value=0.5, data_type="NUMERIC"
    )
    span.score_trace.side_effect = RuntimeError("sdk failure")
    observability.score_trace(span, "retrieval-recall", 0.0)
    client.flush.side_effect = RuntimeError("sdk failure")
    observability.flush_langfuse()


def test_repository_request_has_complete_nested_trace(monkeypatch):
    from backend import search

    client = Mock()
    spans = {}
    start_calls = {}
    actual_parents = {}

    def start(parent=None, **kwargs):
        name = kwargs["name"]
        span = _span(len(spans) + 1)
        spans[name] = span
        start_calls[name] = kwargs
        actual_parents[name] = parent
        span.start_observation.side_effect = lambda **kw: start(name, **kw)
        return span

    client.start_observation.side_effect = start
    _enable(monkeypatch, client)
    monkeypatch.setattr(
        search, "search_hybrid_code_chunks", Mock(return_value=[(_hit(), 0.1)])
    )
    embedder = Mock()
    model = _model()
    result = answer.answer_repository(
        "https://github.com/private/repo",
        "private question",
        Mock(return_value=MagicMock()),
        embedder=embedder,
        llm=model,
    )
    assert result.text == "private answer [1]"
    parents = {
        "retrieval": "rag-ask",
        "query-embedding": "retrieval",
        "hybrid-search": "retrieval",
        "rank-candidates": "retrieval",
        "answer-flow": "rag-ask",
        "context-packing": "answer-flow",
        "generate-answer": "answer-flow",
    }
    assert set(start_calls) == {"rag-ask", *parents}
    assert actual_parents == {"rag-ask": None, **parents}
    assert "private question" not in repr(start_calls)
    assert "https://github.com/private/repo" not in repr(start_calls)
    assert "private source excerpt" not in repr(start_calls)
    model.invoke.assert_called_once()
    embedder.embed_query.assert_called_once()


@pytest.mark.parametrize("sampled", [True, False])
def test_real_sdk_parent_child_and_sampling(monkeypatch, sampled):
    """Check SDK v5 with in-memory export; no Langfuse server or model is used."""
    import httpx
    from langfuse import Langfuse
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )
    from opentelemetry.sdk.trace.sampling import ALWAYS_OFF, ALWAYS_ON

    # The SDK constructs an unused async HTTP client; don't use a host proxy.
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON if sampled else ALWAYS_OFF)
    http = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})),
        trust_env=False,
    )
    client = Langfuse(
        public_key=f"pk-lf-unit-test-{sampled}",
        secret_key="sk-lf-unit-test",
        base_url="http://127.0.0.1:9",
        httpx_client=http,
        span_exporter=exporter,
        tracer_provider=provider,
        tracing_enabled=True,
    )
    _enable(monkeypatch, client)
    try:
        session_id = UUID("11111111-1111-4111-8111-111111111111")
        user_id = UUID("22222222-2222-4222-8222-222222222222")
        with observability.trace_span(
            "root", as_type="chain", session_id=session_id, user_id=user_id
        ) as root:
            with observability.trace_span("child", as_type="retriever") as child:
                assert root.trace_id == child.trace_id
        with observability.trace_span("next"):
            pass
        observability.flush_langfuse()
        provider.force_flush()
        spans = {span.name: span for span in exporter.get_finished_spans()}
        if sampled:
            assert set(spans) == {"root", "child", "next"}
            for name in ("root", "child"):
                assert spans[name].attributes["session.id"] == str(session_id)
                assert spans[name].attributes["user.id"] == str(user_id)
            assert "user.id" not in spans["next"].attributes
            assert UUID(spans["next"].attributes["session.id"]) != session_id
            assert spans["child"].parent.span_id == spans["root"].context.span_id
        else:
            assert not spans
    finally:
        client.shutdown()
        http.close()
