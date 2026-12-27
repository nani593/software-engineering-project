"""Bounded, fail-closed search admission for authenticated hosted requests."""

from functools import lru_cache

from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from backend.api import SearchRequest
from backend.storage.database import get_database_url

GLOBAL_DAILY_LIMIT = 60
GLOBAL_MINUTE_LIMIT = 6
PRINCIPAL_DAILY_LIMIT = 20
PRINCIPAL_MINUTE_LIMIT = 3
MAX_QUERY_BYTES = 1024
MAX_TOP_K = 5
_MAX_PRINCIPAL_ID = (1 << 63) - 1


def _validate_principal(principal_id: int) -> None:
    # The caller must resolve this from the authenticated identity, never JSON.
    if type(principal_id) is not int or not 0 < principal_id <= _MAX_PRINCIPAL_ID:
        raise HTTPException(401, "Authenticated identity required.")


@lru_cache(maxsize=1)
def quota_engine():
    # A short writable transaction through the same least-privilege reader
    # role is needed only for the constrained SECURITY DEFINER function.
    return create_engine(
        get_database_url(),
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={"connect_timeout": 5},
    )


def reserve_search(principal_id: int) -> bool:
    _validate_principal(principal_id)
    try:
        # Commit on successful exit before any ONNX work. Failed downstream
        # searches are not refunded; even a timeout can consume compute.
        with quota_engine().begin() as connection:
            connection.execute(text("SET LOCAL statement_timeout = '5s'"))
            connection.execute(text("SET LOCAL lock_timeout = '3s'"))
            return (
                connection.scalar(
                    text("SELECT atlas_hosted.reserve_search(:principal_id)"),
                    {"principal_id": principal_id},
                )
                is True
            )
    except (SQLAlchemyError, RuntimeError) as exc:
        raise HTTPException(503, "Search quota service unavailable.") from exc


def hosted_search_policy(body: SearchRequest, *, principal_id: int) -> SearchRequest:
    """Validate and reserve before embedding; ignore client-provided identity."""
    _validate_principal(principal_id)
    try:
        query_size = len(body.query.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise HTTPException(422, "Invalid UTF-8 query.") from exc
    if query_size > MAX_QUERY_BYTES:
        raise HTTPException(422, "Query exceeds the 1024-byte hosted limit.")
    if not reserve_search(principal_id):
        raise HTTPException(
            429,
            "Hosted search quota reached: 3 per UTC minute and 20 per UTC day "
            "per account; 6 per UTC minute and 60 per UTC day globally.",
        )
    return body.model_copy(
        update={
            "top_k": min(body.top_k, MAX_TOP_K),
            "user_id": None,
            "session_id": None,
        }
    )
