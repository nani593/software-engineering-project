from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError

from backend.api import AskRequest
from deploy.vercel import hosted_ask


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("ATLAS_HOSTED_ASK_ENABLED", "true")
    monkeypatch.setenv("GROQ_API_KEY", "fake-test-key")


def test_not_enabled_does_not_reserve(monkeypatch):
    monkeypatch.delenv("ATLAS_HOSTED_ASK_ENABLED", raising=False)
    reserve = Mock()
    monkeypatch.setattr(hosted_ask, "reserve_ask", reserve)
    with pytest.raises(HTTPException) as error:
        hosted_ask.hosted_ask_policy(AskRequest(question="hello"))
    assert error.value.status_code == 403
    reserve.assert_not_called()


def test_missing_key_disabled(monkeypatch):
    monkeypatch.setenv("ATLAS_HOSTED_ASK_ENABLED", "true")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    assert not hosted_ask.ask_enabled()


def test_invalid_question_not_counted(enabled, monkeypatch):
    reserve = Mock()
    monkeypatch.setattr(hosted_ask, "reserve_ask", reserve)
    with pytest.raises(HTTPException) as error:
        hosted_ask.hosted_ask_policy(AskRequest(question="é" * 600))
    assert error.value.status_code == 422
    reserve.assert_not_called()


def test_quota_denial_precedes_model(enabled, monkeypatch):
    monkeypatch.setattr(hosted_ask, "reserve_ask", lambda: False)
    provider = Mock()
    monkeypatch.setattr(hosted_ask, "ChatGroq", provider)
    with pytest.raises(HTTPException) as error:
        hosted_ask.hosted_ask_policy(AskRequest(question="hello"))
    assert error.value.status_code == 429
    provider.assert_not_called()


def test_caps_and_no_retries(enabled, monkeypatch):
    monkeypatch.setattr(hosted_ask, "reserve_ask", lambda: True)
    provider = Mock()
    monkeypatch.setattr(hosted_ask, "ChatGroq", provider)
    result = hosted_ask.hosted_ask_policy(
        AskRequest(question="hello", top_k=50, prompt_budget=65536)
    )
    assert result.top_k == 5
    assert result.prompt_budget == 8192
    assert provider.call_args.kwargs["max_tokens"] == 1024
    assert provider.call_args.kwargs["max_retries"] == 0
    assert provider.call_args.kwargs["timeout"] == 25
    assert provider.call_args.kwargs["model"] == "openai/gpt-oss-20b"


def test_database_failure_denies_quota(monkeypatch):
    engine = Mock()
    engine.begin.side_effect = OperationalError("test", {}, Exception("test"))
    monkeypatch.setattr(hosted_ask, "quota_engine", lambda: engine)
    with pytest.raises(HTTPException) as error:
        hosted_ask.reserve_ask()
    assert error.value.status_code == 503
