"""Deployment entrypoint: authenticated preview with a read-only sample index."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

os.environ.setdefault("ATLAS_ONNX_MODEL_DIR", str(Path(__file__).parent / "model"))
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"
# Git operations are blocked; the function runtime has no git binary.
os.environ["GIT_PYTHON_REFRESH"] = "quiet"
from backend.api import create_app

if __package__:
    from .hosted_ask import ask_enabled, hosted_ask_policy
    from .hosted_jobs import (
        JobRejected,
        enqueue_job,
        fail_queued_job,
        get_job,
        indexing_enabled,
    )
    from .hosted_worker import publish_job
else:
    from hosted_ask import ask_enabled, hosted_ask_policy
    from hosted_jobs import (
        JobRejected,
        enqueue_job,
        fail_queued_job,
        get_job,
        indexing_enabled,
    )
    from hosted_worker import publish_job

app = create_app(read_only_snapshot=True, ask_policy=hosted_ask_policy)
_SEARCH = re.compile(r"/repositories/[0-9a-fA-F-]{36}/search")
_ASK = re.compile(r"/repositories/[0-9a-fA-F-]{36}/ask")
_JOB = re.compile(r"/hosted-index/jobs/[0-9a-fA-F-]{36}")
_REPO = re.compile(r"/repositories/[0-9a-fA-F-]{36}")


@app.get("/capabilities", include_in_schema=False)
def capabilities():
    return {"ask_enabled": ask_enabled(), "indexing_enabled": indexing_enabled()}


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


@app.middleware("http")
async def protect_preview(request: Request, call_next):
    # Fail closed without the deployment password. The credential is never
    # sent to client code. HTTP Basic relies on the provider's HTTPS endpoint.
    expected = os.environ.get("ATLAS_PREVIEW_PASSWORD", "")
    try:
        scheme, value = request.headers.get("authorization", "").split(" ", 1)
        supplied = base64.b64decode(value, validate=True).decode().split(":", 1)
        authenticated = (
            scheme.lower() == "basic"
            and supplied[0] == "atlas"
            and bool(expected)
            and hmac.compare_digest(
                hashlib.sha256(supplied[1].encode()).digest(),
                hashlib.sha256(expected.encode()).digest(),
            )
        )
    except (ValueError, UnicodeError, IndexError):
        authenticated = False
    if not authenticated:
        return JSONResponse(
            {"detail": "Preview authentication required."},
            status_code=401,
            headers={
                "WWW-Authenticate": 'Basic realm="Code Atlas"',
                "Cache-Control": "no-store",
            },
        )
    path = request.url.path
    if request.method == "POST" and path == "/hosted-index/jobs":
        if not indexing_enabled():
            return JSONResponse(
                {"detail": "Hosted indexing is disabled."}, status_code=403
            )
        origin = request.headers.get("origin")
        if origin and origin != "https://code-atlas-sage.vercel.app":
            return JSONResponse({"detail": "Invalid request origin."}, status_code=403)
        if (
            request.headers.get("content-type", "").split(";", 1)[0].lower()
            != "application/json"
        ):
            return JSONResponse({"detail": "JSON request required."}, status_code=415)
        length = request.headers.get("content-length", "")
        if not length.isdigit() or int(length) > 2048:
            return JSONResponse({"detail": "Index request too large."}, status_code=413)
    elif request.method == "POST" and (_SEARCH.fullmatch(path) or _ASK.fullmatch(path)):
        if _ASK.fullmatch(path) and not ask_enabled():
            return JSONResponse(
                {"detail": "Ask Atlas is not enabled."}, status_code=403
            )
        length = request.headers.get("content-length", "")
        if not length.isdigit() or int(length) > 20000:
            return JSONResponse(
                {"detail": "Search request too large."}, status_code=413
            )
    elif request.method not in {"GET", "HEAD"} or not (
        path
        in {"/", "/health", "/repositories", "/docs", "/openapi.json", "/capabilities"}
        or path.startswith("/ui/")
        or _REPO.fullmatch(path)
        or _JOB.fullmatch(path)
    ):
        return JSONResponse(
            {
                "detail": (
                    "This hosted preview is read-only; repository changes are disabled."
                )
            },
            status_code=403,
        )
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response
