"""Opt-in browser smoke of staged OAuth routes using only localhost fixtures.

Run from the Phase 3 worktree with local Chrome, OpenSSL, uvicorn, websockets
and the hosted queue SDK available. No real identity provider, database, LLM,
model download or third-party network access is used.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit
from urllib.request import Request as URLRequest
from urllib.request import urlopen
from uuid import UUID

import uvicorn
import websockets
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

APP_HOST = "atlas-browser-smoke.test"
IDP_HOST = "identity-browser-smoke.test"
ORIGIN = f"https://{APP_HOST}"
IDP = f"https://{IDP_HOST}"
RID = UUID("77e6bd39-9d47-4edc-a0f7-813ca86b001b")
ROOT = Path(__file__).resolve().parents[1]


class Fixtures:
    """In-memory synthetic states, code exchange and revocable sessions."""

    def __init__(self):
        self.lock = threading.Lock()
        self.states = {}
        self.codes = {}
        self.pending = {}
        self.sessions = {}
        self.search_principals = []

    def store(self, state, binding, verifier):
        with self.lock:
            self.states[state] = (binding, verifier)

    def consume(self, state, binding):
        with self.lock:
            value = self.states.get(state)
            if value is None or value[0] != binding:
                return None
            return self.states.pop(state)[1]

    def create(self, account):
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.sessions[token] = account
        return token

    def get(self, token):
        with self.lock:
            return self.sessions.get(token)

    def revoke(self, token):
        with self.lock:
            self.sessions.pop(token, None)

    def expire(self):
        with self.lock:
            self.sessions.clear()

    def authorize(self, request):
        values = request.query_params
        assert values["redirect_uri"] == ORIGIN + "/auth/callback"
        assert values["scope"] == ""
        assert values["code_challenge_method"] == "S256"
        state, challenge = values["state"], values["code_challenge"]
        with self.lock:
            self.pending[state] = challenge
        links = []
        for account, label in [(42, "admin"), (99, "viewer"), (123, "uninvited")]:
            query = urlencode({"state": state, "account": account})
            links.append(f'<a id="choose-{label}" href="/approve?{query}">{label}</a>')
        return HTMLResponse("<!doctype html><title>Mock IdP</title>" + "".join(links))

    def approve(self, request):
        state = request.query_params["state"]
        account = int(request.query_params["account"])
        code = secrets.token_urlsafe(24)
        with self.lock:
            challenge = self.pending.pop(state)
            self.codes[code] = (challenge, account)
        return RedirectResponse(
            ORIGIN + "/auth/callback?" + urlencode({"state": state, "code": code}),
            status_code=303,
        )

    def exchange(self, config, *, code, code_verifier):
        assert config.callback_url == ORIGIN + "/auth/callback"
        challenge = (
            base64.urlsafe_b64encode(
                hashlib.sha256(code_verifier.encode("ascii")).digest()
            )
            .rstrip(b"=")
            .decode("ascii")
        )
        with self.lock:
            expected, account = self.codes.pop(code)
        assert challenge == expected
        return SimpleNamespace(account_id=account, login="fixture")

    def reserve_search(self, principal):
        self.search_principals.append(principal)
        return True


class FakeDB:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def get(self, cls, ident):
        return self.repo if ident == RID else None

    def scalars(self, statement):
        return [self.repo]

    def execute(self, statement):
        return None

    repo = SimpleNamespace(
        id=RID,
        url="https://github.com/example/browser-fixture",
        name="browser-fixture",
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


def create_staged_app(workdir: Path, fixture: Fixtures):
    sys.path.insert(0, str(ROOT))
    from deploy.vercel.prepare import prepare

    stage = workdir / "stage"
    prepare(stage, defer_model_download=True)
    sys.path.insert(0, str(stage))
    # Prevent environment values from pointing at a real service.
    os.environ.update(
        {
            "ATLAS_AUTH_MODE": "github",
            "ATLAS_AUTH_SESSION_EPOCH": "0123456789abcdef0123456789abcdef",
            "ATLAS_GITHUB_CLIENT_ID": "fixture-client",
            "ATLAS_GITHUB_CLIENT_SECRET": "fixture-secret",
            "ATLAS_GITHUB_CALLBACK_URL": ORIGIN + "/auth/callback",
            "ATLAS_GITHUB_ADMIN_IDS": "42",
            "ATLAS_GITHUB_VIEWER_IDS": "99",
            "ATLAS_AUTH_DATABASE_URL": "postgresql://fixture:fixture@127.0.0.1:1/test",
            "ATLAS_PREVIEW_PASSWORD": "fixture-basic-disabled",
            "DATABASE_URL": "postgresql+psycopg://fixture:fixture@127.0.0.1:1/test",
            "ATLAS_INGEST_DATABASE_URL": "postgresql://fixture:fixture@127.0.0.1:1/test",
            "ATLAS_HOSTED_INDEX_ENABLED": "true",
            "ATLAS_HOSTED_ASK_ENABLED": "true",
            "GROQ_API_KEY": "fixture-only",
            "ATLAS_ONNX_MODEL_DIR": str(workdir / "unused"),
            "LANGFUSE_TRACING_ENABLED": "false",
        }
    )
    mod = importlib.import_module("app")
    api = importlib.import_module("backend.api")
    # Verify the actual hosted stage rather than the local HTML bundle.
    assert Path(mod.__file__).is_relative_to(stage)
    assert Path(api.__file__).is_relative_to(stage)

    session = mod.auth.sessions
    session.store_oauth_state = fixture.store
    session.consume_oauth_state = fixture.consume
    session.create_session = fixture.create
    session.get_session_account = fixture.get
    session.revoke_session = fixture.revoke
    authorization = mod.auth.create_authorization_attempt

    def redirect_to_mock(config):
        attempt = authorization(config)
        url = urlsplit(attempt.authorization_url)
        assert url.netloc == "github.com"
        return SimpleNamespace(
            authorization_url=IDP + url.path + "?" + url.query,
            state=attempt.state,
            code_verifier=attempt.code_verifier,
        )

    mod.auth.create_authorization_attempt = redirect_to_mock
    mod.auth.exchange_verified_code = fixture.exchange
    importlib.import_module(
        "hosted_search_policy"
    ).reserve_search = fixture.reserve_search
    importlib.import_module("hosted_ask").reserve_ask = lambda: False

    def reject_fixture_job(*args):
        raise mod.JobRejected("Fixture queue rejected.")

    mod.enqueue_job = reject_fixture_job
    api.create_database_engine = lambda **kw: SimpleNamespace(dispose=lambda: None)
    api.create_session_factory = lambda engine: FakeDB
    api.CodeEmbedder = lambda: object()
    api.search_repository = lambda *args, **kw: [
        api.SearchHit(
            repository_id=RID,
            chunk_id="src/demo.py:1-2",
            file_path="src/demo.py",
            start_line=1,
            end_line=2,
            name="add_one",
            parent_name=None,
            chunk_type="function",
            content="def add_one(n):\n    return n + 1",
            score=0.9,
            source_url=FakeDB.repo.url + "/blob/main/src/demo.py#L1-L2",
        )
    ]

    async def dispatcher(scope, receive, send):
        host = dict(scope.get("headers", [])).get(b"host", b"").decode()
        if scope["type"] != "http" or host == APP_HOST:
            return await mod.app(scope, receive, send)
        if host != IDP_HOST:
            return await Response(status_code=404)(scope, receive, send)
        request = Request(scope, receive)
        assert not request.cookies  # Host-only OAuth/session cookies stay private.
        if scope["path"] == "/login/oauth/authorize":
            response = fixture.authorize(request)
        elif scope["path"] == "/approve":
            response = fixture.approve(request)
        else:
            response = Response(status_code=404)
        await response(scope, receive, send)

    return dispatcher, mod.auth


async def browser_checks(endpoint, fixture, auth):
    async with websockets.connect(endpoint, max_size=4 * 1024 * 1024) as ws:
        sequence = 0

        async def call(method, params):
            nonlocal sequence
            sequence += 1
            await ws.send(
                json.dumps({"id": sequence, "method": method, "params": params})
            )
            while True:
                response = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
                if response.get("id") == sequence:
                    if "error" in response:
                        raise RuntimeError(f"CDP {method} failed")
                    return response["result"]

        async def evaluate(js, await_promise=False):
            data = await call(
                "Runtime.evaluate",
                {
                    "expression": js,
                    "returnByValue": True,
                    "awaitPromise": await_promise,
                },
            )
            if "exceptionDetails" in data:
                raise RuntimeError("Browser JavaScript evaluation failed")
            return data["result"].get("value")

        async def wait(js, label):
            for _ in range(150):
                try:
                    if await evaluate(js):
                        return
                except RuntimeError:
                    pass
                await asyncio.sleep(0.1)
            location = await evaluate("location.href")
            raise RuntimeError(f"Browser timeout: {label} at {location.split('?')[0]}")

        async def navigate(path):
            await call("Page.navigate", {"url": ORIGIN + path})

        async def signin():
            await wait(
                "location.pathname==='/auth/sign-in' && !!document.querySelector('a')",
                "sign-in page",
            )

        async def cookie(name, required):
            result = await call("Network.getCookies", {"urls": [ORIGIN, IDP]})
            matches = [c for c in result["cookies"] if c["name"] == name]
            if required:
                assert len(matches) == 1
                item = matches[0]
                assert all(item[key] for key in ("secure", "httpOnly"))
                assert item["domain"] == APP_HOST and item["path"] == "/"
                assert item["sameSite"] == "Lax"
                return item["value"]
            assert not matches
            return None

        async def login(role):
            await evaluate("document.querySelector('a').click()")
            await wait(f"!!document.querySelector('#choose-{role}')", "mock provider")
            await cookie(auth.BINDING_COOKIE, True)
            await evaluate(f"document.querySelector('#choose-{role}').click()")
            if role == "uninvited":
                await wait(
                    "document.body.innerText.includes('Sign-in was unsuccessful')",
                    "uninvited denied",
                )
                await cookie(auth.SESSION_COOKIE, False)
                await cookie(auth.BINDING_COOKIE, False)
                return None
            selector = (
                "!document.querySelector('#ask').disabled"
                if role == "admin"
                else "document.querySelector('#ask').disabled"
            )
            await wait(
                "location.pathname==='/' && !!document.querySelector('#repos button')"
                " && !document.querySelector('#logout').hidden && " + selector,
                f"{role} workspace",
            )
            token = await cookie(auth.SESSION_COOKIE, True)
            await cookie(auth.BINDING_COOKIE, False)
            assert not await evaluate("document.cookie.includes('atlas_session')")
            identity = await evaluate("fetch('/auth/me').then(r=>r.json())", True)
            assert identity == {"role": role, "session": True}
            return token

        async def status(path, body=None):
            options = (
                "{method:'POST',headers:{'Content-Type':'application/json'},"
                f"body:JSON.stringify({json.dumps(body)})}}"
                if body is not None
                else "{}"
            )
            return await evaluate(
                f"fetch({json.dumps(path)},{options}).then(r=>r.status)", True
            )

        async def logout():
            await evaluate("document.querySelector('#logout').click()")
            await signin()
            await cookie(auth.SESSION_COOKIE, False)
            assert await status("/auth/me") == 401

        await navigate("/")
        await signin()
        assert await status("/auth/me") == 401
        admin_token = await login("admin")
        assert not await evaluate("document.querySelector('#add').hidden")
        assert await status(f"/repositories/{RID}/ask", {"question": "fixture"}) == 429
        assert (
            await status(
                "/hosted-index/jobs",
                {"repository_url": FakeDB.repo.url, "mode": "refresh"},
            )
            == 409
        )
        await logout()
        assert fixture.get(admin_token) is None

        viewer_token = await login("viewer")
        assert viewer_token != admin_token
        assert await evaluate("document.querySelector('#add').hidden")
        assert await status(f"/repositories/{RID}/ask", {"question": "fixture"}) == 403
        assert (
            await status(
                "/hosted-index/jobs",
                {"repository_url": FakeDB.repo.url, "mode": "refresh"},
            )
            == 403
        )
        assert await status("/docs") == 403
        assert await status(f"/repositories/{RID}/search", {"query": "add_one"}) == 200
        assert fixture.search_principals[-1] == 99

        fixture.expire()
        assert await status("/auth/me") == 401
        await cookie(auth.SESSION_COOKIE, False)
        await navigate("/")
        await signin()
        await login("uninvited")
        assert not fixture.sessions

        await navigate("/auth/sign-in")
        await signin()
        await login("admin")
        await logout()
        assert not fixture.sessions
        print(
            json.dumps(
                {
                    "browser": "passed",
                    "scenarios": [
                        "anonymous redirect",
                        "cross-host mock OAuth and PKCE",
                        "secure host-only HttpOnly SameSite cookies",
                        "admin capability",
                        "actual sign-out and re-login",
                        "viewer role/API denial",
                        "viewer search",
                        "expired session",
                        "uninvited rejection",
                    ],
                }
            )
        )


def main():
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    chrome = chrome or "C:/Program Files/Google/Chrome/Application/chrome.exe"
    openssl = shutil.which("openssl") or "C:/Program Files/Git/usr/bin/openssl.exe"
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name:
        work = Path(name)
        key, cert = work / "key.pem", work / "cert.pem"
        subprocess.run(
            [
                openssl,
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(key),
                "-out",
                str(cert),
                "-days",
                "1",
                "-subj",
                f"/CN={APP_HOST}",
                "-addext",
                f"subjectAltName=DNS:{APP_HOST},DNS:{IDP_HOST}",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        fixture = Fixtures()
        app, auth = create_staged_app(work, fixture)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        config = uvicorn.Config(
            app,
            ssl_keyfile=str(key),
            ssl_certfile=str(cert),
            log_level="error",
            access_log=False,
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        thread.start()

        profile = work / "chrome"
        process = None
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError("Local HTTPS test startup timed out")
            resolver = (
                f"MAP {APP_HOST} 127.0.0.1:{port},"
                f"MAP {IDP_HOST} 127.0.0.1:{port},MAP * ~NOTFOUND"
            )
            process = subprocess.Popen(
                [
                    chrome,
                    "--headless",
                    "--no-first-run",
                    "--disable-background-networking",
                    "--disable-sync",
                    "--no-proxy-server",
                    "--remote-debugging-port=0",
                    "--ignore-certificate-errors",
                    f"--host-resolver-rules={resolver}",
                    f"--user-data-dir={profile}",
                    "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            active = profile / "DevToolsActivePort"
            for _ in range(100):
                if active.exists():
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError("Isolated Chrome startup timed out")
            debug = active.read_text().splitlines()[0]
            request = URLRequest(f"http://127.0.0.1:{debug}/json/new", method="PUT")
            with urlopen(request, timeout=10) as response:
                target = json.load(response)
            asyncio.run(browser_checks(target["webSocketDebuggerUrl"], fixture, auth))
        finally:
            if process is not None:
                process.terminate()
                process.wait(timeout=10)
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()


if __name__ == "__main__":
    main()
