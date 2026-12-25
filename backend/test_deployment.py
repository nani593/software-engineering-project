"""Offline coverage of the deployment smoke check's opt-in operations."""

import json
from email.message import Message
from io import BytesIO
from pathlib import Path
from runpy import run_path

import pytest


@pytest.mark.parametrize("operation", ["read", "index", "reuse", "ask", "wrong_scope"])
def test_deployment_check(monkeypatch, operation):
    posts = []

    def respond(request, timeout):
        path = request.selector
        if request.data:
            posts.append(path)
        if path == "/":
            data = b"/ui/client.js /ui/app.js /ui/style.css /ui/atlas.svg"
        elif path.startswith("/ui/"):
            data = b"asset"
        elif path == "/health":
            data = {"status": "ok"}
        elif path.startswith("/repositories?"):
            data = [] if operation == "index" else [{"id": "1", "url": smoke["SAMPLE"]}]
        elif path == "/repositories":
            data = {"repository_id": "1"}
        elif path == "/repositories/1/search":
            repo = "2" if operation == "wrong_scope" else "1"
            data = [{"name": "add_one", "repository_id": repo}]
        elif path == "/repositories/1/ask":
            data = {
                "text": "Adds one. [1]",
                "sources": [{"name": "add_one", "repository_id": "1"}],
            }
        else:
            pytest.fail(path)
        raw = isinstance(data, bytes)
        stream = BytesIO(data if raw else json.dumps(data).encode())
        stream.headers = Message()
        stream.headers["Content-Type"] = "text/plain" if raw else "application/json"
        return stream

    monkeypatch.setattr("urllib.request.urlopen", respond)
    smoke = run_path(str(Path(__file__).parents[1] / "docker" / "smoke.py"))
    if operation == "wrong_scope":
        with pytest.raises(RuntimeError, match="scoped search"):
            smoke["verify"](8000, sample=True, ask=False)
        return
    smoke["verify"](8000, sample=operation != "read", ask=operation == "ask")
    assert posts == {
        "read": [],
        "index": ["/repositories", "/repositories/1/search"],
        "reuse": ["/repositories/1/search"],
        "ask": ["/repositories/1/search", "/repositories/1/ask"],
    }[operation]
