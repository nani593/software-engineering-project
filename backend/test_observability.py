from unittest.mock import Mock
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


def test_answer_tracing_records_metadata_and_usage_only(monkeypatch):
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "public")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "secret")
    span = Mock()
    client = Mock()
    client.start_observation.return_value = span
    monkeypatch.setattr(observability, "_get_langfuse_client", lambda: client)

    model = Mock()
    model.invoke.return_value.content = (
        '{"claims":[{"text":"private answer","sources":[1]}]}'
    )
    model.invoke.return_value.usage_metadata = {
        "input_tokens": 23,
        "output_tokens": 4,
        "total_tokens": 27,
    }

    result = answer.generate_answer(
        "private question", [_hit()], llm=model, prompt_budget=2048
    )

    client.start_observation.assert_called_once_with(
        name="generate-answer",
        as_type="generation",
        model="openai/gpt-oss-20b",
        metadata={
            "feature": "repository-qa",
            "provider": "groq",
            "retrieved_excerpt_count": 1,
            "prompt_budget_bytes": 2048,
        },
        model_parameters={
            "temperature": 0,
            "response_format": "json_object",
        },
    )
    span.update.assert_called_once_with(usage_details={"input": 23, "output": 4})
    span.end.assert_called_once_with()
    trace_data = repr(client.start_observation.call_args) + repr(
        span.update.call_args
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
    model = Mock()
    model.invoke.return_value.content = '{"claims":[]}'

    answer.generate_answer("why?", [_hit()], llm=model)

    client.start_observation.assert_not_called()


def test_generation_failure_is_recorded_without_error_text(monkeypatch):
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "public")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "secret")
    span = Mock()
    client = Mock()
    client.start_observation.return_value = span
    monkeypatch.setattr(observability, "_get_langfuse_client", lambda: client)
    model = Mock()
    model.invoke.side_effect = ValueError("private provider error")

    with pytest.raises(ValueError, match="private provider error"):
        answer.generate_answer("why?", [_hit()], llm=model)

    span.update.assert_called_once_with(level="ERROR", status_message="ValueError")
    span.end.assert_called_once_with()
    assert "private provider error" not in repr(span.update.call_args)
