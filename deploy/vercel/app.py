"""Deployment entrypoint: authenticated preview with a read-only sample index."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

os.environ.setdefault("ATLAS_ONNX_MODEL_DIR", str(Path(__file__).parent / "model"))
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"
# Git operations are blocked; the function runtime has no git binary.
os.environ["GIT_PYTHON_REFRESH"] = "quiet"
from backend.api import AskRequest, SearchRequest, create_app

if __package__:
    from . import hosted_auth as auth
    from .hosted_ask import ask_enabled, hosted_ask_policy
    from .hosted_jobs import (
        JobRejected,
        enqueue_job,
        fail_queued_job,
        get_job,
        indexing_enabled,
    )
    from .hosted_role_policy import Role, capabilities_for, is_authorized
    from .hosted_search_policy import hosted_search_policy
    from .hosted_worker import publish_job
else:
    import hosted_auth as auth
    from hosted_ask import ask_enabled, hosted_ask_policy
    from hosted_jobs import (
        JobRejected,
        enqueue_job,
        fail_queued_job,
        get_job,
        indexing_enabled,
    )
    from hosted_role_policy import Role, capabilities_for, is_authorized
    from hosted_search_policy import hosted_search_policy
    from hosted_worker import publish_job


def _hosted_search(body: SearchRequest, request: Request) -> SearchRequest:
    principal = request.state.hosted_principal_id
    if principal is None:  # Existing Basic preview; scoped quota enables with OAuth.
        return body.model_copy(update={"user_id": None, "session_id": None})
    return hosted_search_policy(body, principal_id=principal)


def _hosted_ask(body: AskRequest, request: Request) -> AskRequest:
    return body.model_copy(update={"user_id": None, "session_id": None})


app = create_app(
    read_only_snapshot=True,
    ask_policy=hosted_ask_policy,
    search_policy=_hosted_search,
    ask_request_policy=_hosted_ask,
)
app.include_router(auth.ROUTER)

_ASK = re.compile(r"/repositories/[0-9a-fA-F-]{36}/ask")


@app.get("/capabilities", include_in_schema=False)
def capabilities(request: Request):
    return capabilities_for(
        request.state.hosted_role,
        ask_enabled=ask_enabled(),
        indexing_enabled=indexing_enabled(),
    )


class IndexJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    repository_url: str = Field(min_length=1, max_length=500)
    mode: Literal["add", "refresh"] = "add"


@app.post("/hosted-index/jobs", status_code=202)
async def submit_index_job(body: IndexJobRequest):
    if not indexing_enabled():
        raise HTTPException(403, "Hosted indexing is not enabled.")
    try:
        job_id = await run_in_threadpool(enqueue_job, body.repository_url, body.mode)
    except JobRejected as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, "Enter a valid public GitHub repository URL.") from exc
    try:
        await publish_job(job_id)
    except Exception:
        await run_in_threadpool(fail_queued_job, job_id)
        # If the queue accepted the message before timing out, a job already
        # claimed by the worker is not overwritten. Expose its current status.
    return await run_in_threadpool(get_job, job_id)


@app.get("/hosted-index/jobs/{job_id}")
def index_job_status(job_id: UUID):
    if not indexing_enabled():
        raise HTTPException(403, "Hosted indexing is not enabled.")
    result = get_job(job_id)
    if result is None:
        raise HTTPException(404, "Indexing job not found.")
    return result


def _basic_authenticated(request: Request) -> bool:
    expected = os.environ.get("ATLAS_PREVIEW_PASSWORD", "")
    try:
        scheme, value = request.headers.get("authorization", "").split(" ", 1)
        supplied = base64.b64decode(value, validate=True).decode().split(":", 1)
        return (
            scheme.lower() == "basic"
            and supplied[0] == "atlas"
            and bool(expected)
            and hmac.compare_digest(
                hashlib.sha256(supplied[1].encode()).digest(),
                hashlib.sha256(expected.encode()).digest(),
            )
        )
    except (ValueError, UnicodeError, IndexError):
        return False


def _error(detail: str, status: int, *, basic: bool = False):
    headers = {"WWW-Authenticate": 'Basic realm="Code Atlas"'} if basic else None
    return auth.security_headers(
        JSONResponse({"detail": detail}, status_code=status, headers=headers)
    )


def _post_guard(request: Request, origin: str, session: bool):
    supplied_origin = request.headers.get("origin")
    # Cookie sessions always require the exact fixed configured origin. Basic
    # CLI clients without an Origin remain compatible with the existing demo.
    if (session and supplied_origin != origin) or (
        supplied_origin is not None and supplied_origin != origin
    ):
        return _error("Invalid request origin.", 403)
    path = request.url.path
    maximum = (
        2048
        if path
        in {"/hosted-index/jobs", "/auth/logout", "/auth/access-requests/decision"}
        else 20000
    )
    length = request.headers.get("content-length", "")
    if (
        not length.isascii()
        or not length.isdecimal()
        or len(length) > 10
        or int(length) > maximum
    ):
        return _error("Request too large.", 413)
    if (
        request.headers.get("content-type", "").split(";", 1)[0].lower()
        != "application/json"
    ):
        return _error("JSON request required.", 415)
    return None


@app.middleware("http")
async def protect_preview(request: Request, call_next):
    path = request.url.path
    try:
        mode = auth.auth_mode()
        settings = auth.auth_settings() if mode != "basic" else None
    except ValueError:
        return auth.unavailable()

    request.state.hosted_principal_id = None
    request.state.hosted_session = False
    origin = "https://code-atlas-sage.vercel.app"
    if settings is not None:
        request.state.auth_settings = settings
        origin = settings.origin
        if request.method == "GET" and path in auth.PUBLIC_AUTH_PATHS:
            # OAuth host-only cookies must round-trip through one canonical
            # registered callback hostname, never a deployment alias.
            if request.url.netloc != urlsplit(origin).netloc:
                return _error("Use the canonical sign-in hostname.", 403)
            return auth.security_headers(await call_next(request))
        if request.method == "POST" and path == "/auth/logout":
            # An expired, deauthorized, or epoch-invalid cookie must be
            # clearable safely; exact origin and JSON still required.
            failure = _post_guard(request, origin, session=True)
            if failure is not None:
                return failure
            return auth.security_headers(await call_next(request))
        try:
            identity = await auth.authenticated_identity(request, settings)
        except auth.sessions.SessionStoreUnavailable:
            return auth.unavailable()
        if identity is not None:
            role, account_id = identity
            request.state.hosted_principal_id = account_id
            request.state.hosted_session = True
        else:
            if request.method == "GET" and path == "/":
                response = auth.security_headers(
                    RedirectResponse("/auth/sign-in", status_code=303)
                )
            else:
                response = _error("Sign-in required.", 401)
            if request.cookies.get(auth.SESSION_COOKIE):
                auth.clear_session_cookie(response)
            return response
    else:
        if not _basic_authenticated(request):
            return _error("Preview authentication required.", 401, basic=True)
        role = Role.ADMIN
        if path.startswith("/auth/"):
            return _error("Auth mode not enabled.", 403)

    request.state.hosted_role = role
    if not is_authorized(role, request.method, path):
        return _error("This action is not permitted.", 403)
    if request.method == "POST":
        if _ASK.fullmatch(path) and not ask_enabled():
            return _error("Ask Atlas is not enabled.", 403)
        if path == "/hosted-index/jobs" and not indexing_enabled():
            return _error("Hosted indexing is disabled.", 403)
        failure = _post_guard(request, origin, session=request.state.hosted_session)
        if failure is not None:
            return failure
    return auth.security_headers(await call_next(request))
