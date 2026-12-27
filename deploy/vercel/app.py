"""Deployment entrypoint: authenticated preview with a read-only sample index."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse

os.environ.setdefault("ATLAS_ONNX_MODEL_DIR", str(Path(__file__).parent / "model"))
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"
# Git operations are blocked; the function runtime has no git binary.
os.environ["GIT_PYTHON_REFRESH"] = "quiet"
from backend.api import create_app

app = create_app(read_only_snapshot=True)
_SEARCH = re.compile(r"/repositories/[0-9a-fA-F-]{36}/search")
_REPO = re.compile(r"/repositories/[0-9a-fA-F-]{36}")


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
    if request.method == "POST" and _SEARCH.fullmatch(path):
        length = request.headers.get("content-length", "")
        if not length.isdigit() or int(length) > 20000:
            return JSONResponse(
                {"detail": "Search request too large."}, status_code=413
            )
    elif request.method not in {"GET", "HEAD"} or not (
        path in {"/", "/health", "/repositories", "/docs", "/openapi.json"}
        or path.startswith("/ui/")
        or _REPO.fullmatch(path)
    ):
        return JSONResponse(
            {
                "detail": (
                    "This hosted preview is read-only; "
                    "indexing and model calls are disabled."
                )
            },
            status_code=403,
        )
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response
