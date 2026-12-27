"""Fail-closed request policy for the password-protected hosted demo."""

import os
from functools import lru_cache

from fastapi import HTTPException
from langchain_groq import ChatGroq
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from backend.api import AskExecution, AskRequest
from backend.storage.database import get_database_url

DAILY_LIMIT = 20
MINUTE_LIMIT = 2
MAX_QUESTION_BYTES = 1024
MAX_PROMPT_BYTES = 8192
MAX_TOP_K = 5
MAX_COMPLETION_TOKENS = 1024


def ask_enabled() -> bool:
    return os.getenv("ATLAS_HOSTED_ASK_ENABLED", "").lower() == "true" and bool(
        os.getenv("GROQ_API_KEY", "").strip()
    )


@lru_cache(maxsize=1)
def quota_engine():
    # Same least-privilege role, but a short writable transaction is needed
    # exclusively to call the constrained SECURITY DEFINER counter function.
    # It still has no direct write permissions on repository or quota tables.
    return create_engine(get_database_url(), poolclass=NullPool)


def reserve_ask() -> bool:
    # The reservation commits before we make a provider call. Never refund
    # failures: a timeout may still have consumed provider quota.
    try:
        with quota_engine().begin() as connection:
            return connection.scalar(text("SELECT atlas_hosted.reserve_ask()")) is True
    except (SQLAlchemyError, RuntimeError) as exc:
        raise HTTPException(503, "Ask quota service unavailable.") from exc


def hosted_ask_policy(body: AskRequest) -> AskExecution:
    if not ask_enabled():
        raise HTTPException(403, "Ask Atlas is not enabled in this preview.")
    if len(body.question.encode("utf-8")) > MAX_QUESTION_BYTES:
        raise HTTPException(422, "Question exceeds the 1024-byte preview limit.")
    if (
        sum(len(prior.encode("utf-8")) for prior in body.history)
        + len(body.question.encode("utf-8"))
        > MAX_QUESTION_BYTES
    ):
        raise HTTPException(
            422, "Question and recent history exceed the 1024-byte Ask limit."
        )
    if not reserve_ask():
        raise HTTPException(
            429, "Preview quota reached: 2 requests per UTC minute and 20 per UTC day."
        )
    llm = ChatGroq(
        model="openai/gpt-oss-20b",
        temperature=0,
        max_tokens=MAX_COMPLETION_TOKENS,
        reasoning_effort="low",
        timeout=25,
        max_retries=0,
    )
    return AskExecution(
        top_k=min(body.top_k, MAX_TOP_K),
        prompt_budget=min(body.prompt_budget, MAX_PROMPT_BYTES),
        llm=llm,
        mentor=True,
    )
