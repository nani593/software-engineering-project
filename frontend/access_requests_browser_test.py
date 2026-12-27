"""Opt-in real staged browser access-request smoke using synthetic OAuth/DB.

Run: python -m frontend.access_requests_browser_test
No production credentials, provider calls, models or database writes.
"""

import asyncio
import json
import os
import secrets
from datetime import datetime, timezone

import websockets

from docker import auth_browser_smoke as smoke


class AccessFixtures(smoke.Fixtures):
    def __init__(self):
        super().__init__()
        self.requests = {}
        self.revision = 2**53 + 20

    def store(self, state, binding, verifier, *, purpose=None):
        with self.lock:
            self.states[state] = (binding, verifier, purpose or "signin")

    def consume_attempt(self, state, binding):
        with self.lock:
            value = self.states.get(state)
            if value is None or value[0] != binding:
                return None
            return self.states.pop(state)[1:]

    def create(self, account, *, dynamic_viewer=False):
        token = secrets.token_urlsafe(32)
        with self.lock:
            generation = None
            if dynamic_viewer:
                row = self.requests.get(account)
                if row is None or row["status"] != "approved":
                    raise self.denied("fixture not approved")
                generation = row["generation"]
            self.sessions[token] = (account, dynamic_viewer, generation)
        return token

    def identity(self, token):
        with self.lock:
            value = self.sessions.get(token)
            if value is None:
                return None
            account, dynamic, generation = value
            if dynamic:
                row = self.requests.get(account)
                if (
                    row is None
                    or row["status"] != "approved"
                    or row["generation"] != generation
                ):
                    return None
            return account, dynamic

    def request_access(self, account, login):
        with self.lock:
            if account not in self.requests:
                self.revision += 1
                now = datetime.now(timezone.utc).isoformat()
                self.requests[account] = {
                    "account_id": account,
                    "github_login": login,
                    "status": "pending",
                    "revision": str(self.revision),
                    "requested_at": now,
                    "updated_at": now,
                    "expires_at": None,
                    "generation": None,
                }
            return dict(self.requests[account])

    def list_requests(self):
        with self.lock:
            return [dict(row) for row in self.requests.values()]

    def bump(self, account):
        with self.lock:
            self.revision += 1
            self.requests[account]["revision"] = str(self.revision)

    def decide(self, account, action, *, expected_revision, admin_id):
        assert admin_id == 42
        with self.lock:
            row = self.requests.get(account)
            if row is None or int(row["revision"]) != expected_revision:
                raise self.conflict("fixture stale")
            if action == "reject" and row["status"] != "pending":
                raise self.conflict("invalid decision")
            if action == "revoke" and row["status"] != "approved":
                raise self.conflict("invalid decision")
            self.revision += 1
            row["revision"] = str(self.revision)
            row["status"] = {
                "approve": "approved",
                "reject": "rejected",
                "revoke": "revoked",
            }[action]
            row["generation"] = (
                secrets.token_urlsafe(16) if action == "approve" else None
            )
            return dict(row)


_ORIGINAL_STAGE = smoke.create_staged_app


def stage_with_access(workdir, fixture):
    os.environ["ATLAS_HOSTED_ACCESS_REQUESTS_ENABLED"] = "true"
    app, auth = _ORIGINAL_STAGE(workdir, fixture)
    fixture.denied = auth.sessions.DynamicViewerDenied
    fixture.conflict = auth.access.AccessRequestConflict
    auth.sessions.consume_oauth_attempt = fixture.consume_attempt
    auth.sessions.get_session_identity = fixture.identity
    auth.access.request_access = fixture.request_access
    auth.access.list_access_requests = fixture.list_requests
    auth.access.decide_access_request = fixture.decide
    return app, auth


async def browser_checks(endpoint, fixture, auth):
    async with websockets.connect(endpoint, max_size=4 * 1024 * 1024) as ws:
        seq = 0
        responses = {}

        async def call(method, params):
            nonlocal seq
            seq += 1
            await ws.send(json.dumps({"id": seq, "method": method, "params": params}))
            while True:
                data = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
                if data.get("method") == "Network.responseReceived":
                    response = data["params"]["response"]
                    responses[response["url"]] = response["status"]
                if data.get("id") == seq:
                    if "error" in data:
                        raise RuntimeError(f"CDP {method} failed")
                    return data["result"]

        async def evaluate(js, await_promise=False):
            result = await call(
                "Runtime.evaluate",
                {
                    "expression": js,
                    "returnByValue": True,
                    "awaitPromise": await_promise,
                },
            )
            if "exceptionDetails" in result:
                raise RuntimeError("Browser JavaScript evaluation failed")
            return result["result"].get("value")

        async def wait(js, label):
            for _ in range(150):
                try:
                    if await evaluate(js):
                        return
                except RuntimeError:
                    pass
                await asyncio.sleep(0.1)
            raise RuntimeError(f"Browser timed out: {label}")

        async def navigate(path):
            await call("Page.navigate", {"url": smoke.ORIGIN + path})

        async def sign_in():
            await wait(
                "location.pathname==='/auth/sign-in'"
                " && !!document.querySelector('a.request-link')",
                "sign-in page request button",
            )

        async def assert_denied():
            # The self-contained sign-in page intentionally blocks fetch via
            # CSP. Navigate the real browser instead, then inspect HTTP status.
            url = smoke.ORIGIN + "/auth/me"
            responses.pop(url, None)
            await navigate("/auth/me")
            await wait(
                "location.pathname==='/auth/me'"
                " && document.body.textContent.includes('Sign-in required')",
                "unauthenticated API denial",
            )
            assert responses.get(url) == 401
            await navigate("/auth/sign-in")
            await sign_in()

        async def cookie(required):
            cookies = (await call("Network.getCookies", {"urls": [smoke.ORIGIN]}))[
                "cookies"
            ]
            found = [c for c in cookies if c["name"] == auth.SESSION_COOKIE]
            assert len(found) == int(required)
            return found[0]["value"] if required else None

        async def fetch(path, body=None):
            options = (
                "{method:'POST',headers:{'Content-Type':'application/json'},"
                f"body:JSON.stringify({json.dumps(body)})}}"
                if body is not None
                else "{}"
            )
            return await evaluate(
                f"fetch({json.dumps(path)},{options}).then(async r=>"
                "({status:r.status,data:await r.json()}))",
                True,
            )

        async def choose_provider(role, *, request=False):
            link = ".request-link" if request else ".sign-in-link"
            await evaluate(f"document.querySelector('{link}').click()")
            await wait(
                f"!!document.querySelector('#choose-{role}')", "mock OAuth provider"
            )
            await evaluate(f"document.querySelector('#choose-{role}').click()")

        async def login(role, expected):
            await choose_provider(role)
            await wait(
                "location.pathname==='/' && !!document.querySelector('#repos button')"
                " && !document.querySelector('#reload').disabled",
                f"{role} workspace",
            )
            result = await fetch("/auth/me")
            assert result["status"] == 200 and result["data"]["role"] == expected
            return await cookie(True)

        async def logout():
            await evaluate("document.querySelector('#logout').click()")
            await sign_in()
            await cookie(False)
            await assert_denied()

        async def open_admin_panel():
            await wait(
                "!document.querySelector('#manage-access').hidden", "admin action"
            )
            await evaluate("document.querySelector('#manage-access').click()")
            await wait(
                "document.querySelector('#access-dialog').open && "
                "!!document.querySelector('#access-list .access-request') && "
                "!document.querySelector('#access-refresh').disabled",
                "admin access list",
            )

        async def click_decision(decision):
            button = f'[data-account-id="123"][data-decision="{decision}"]'
            await wait(
                f"!!document.querySelector({json.dumps(button)}) && "
                f"!document.querySelector({json.dumps(button)}).disabled",
                f"{decision} control",
            )
            await evaluate(f"document.querySelector({json.dumps(button)}).click()")
            await wait(
                "!document.querySelector('#access-refresh').disabled",
                "decision completed",
            )

        await call("Network.enable", {})
        await call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1280, "height": 844, "deviceScaleFactor": 1, "mobile": False},
        )
        await navigate("/")
        await sign_in()
        await choose_provider("uninvited", request=True)
        await wait(
            "document.querySelector('.auth-requested')?.textContent"
            ".includes('Request received')",
            "verified request received",
        )
        assert fixture.requests[123]["status"] == "pending"
        await cookie(False)
        assert not await evaluate("!!document.querySelector('.request-link')")
        await assert_denied()

        # Retrying ordinary sign-in while pending cannot mint a session.
        await choose_provider("uninvited")
        await wait("!!document.querySelector('[role=alert]')", "pending viewer denied")
        await cookie(False)
        await navigate("/auth/sign-in")
        await sign_in()
        await login("admin", "admin")
        await open_admin_panel()
        # Simulate a concurrently changed row while the dashboard is stale.
        fixture.bump(123)
        await click_decision("approve")
        assert fixture.requests[123]["status"] == "pending"
        assert await evaluate(
            "document.querySelector('#access-status').textContent"
            ".includes('List refreshed')"
        )
        await click_decision("approve")
        assert fixture.requests[123]["status"] == "approved"
        await evaluate("document.querySelector('#access-close').click()")
        await logout()

        viewer_token = await login("uninvited", "viewer")
        assert await evaluate("document.querySelector('#manage-access').hidden")
        assert await evaluate("document.querySelector('#ask').disabled")
        assert (await fetch("/auth/access-requests"))["status"] == 403
        assert (await fetch(f"/repositories/{smoke.RID}/ask", {"question": "fixture"}))[
            "status"
        ] == 403
        assert (
            await fetch(
                "/hosted-index/jobs",
                {"repository_url": smoke.FakeDB.repo.url, "mode": "refresh"},
            )
        )["status"] == 403
        assert (await fetch(f"/repositories/{smoke.RID}/search", {"query": "add_one"}))[
            "status"
        ] == 200
        assert fixture.search_principals[-1] == 123

        # Simulate a separate browser tab/profile while leaving the viewer's
        # original server session alive; owner must revoke it at the database.
        await call(
            "Network.deleteCookies",
            {"name": auth.SESSION_COOKIE, "url": smoke.ORIGIN + "/"},
        )
        assert fixture.identity(viewer_token) == (123, True)
        await navigate("/")
        await sign_in()
        await login("admin", "admin")
        await open_admin_panel()
        await click_decision("revoke")
        assert fixture.requests[123]["status"] == "revoked"
        assert fixture.identity(viewer_token) is None

        # Backend may explicitly reapprove terminal requests; stale generations
        # remain invalid. UI conservatively shows terminal states as read-only.
        revision = fixture.requests[123]["revision"]
        result = await fetch(
            "/auth/access-requests/decision",
            {"account_id": "123", "decision": "approve", "expected_revision": revision},
        )
        assert result["status"] == 200 and result["data"]["status"] == "approved"
        assert fixture.identity(viewer_token) is None
        await evaluate("document.querySelector('#access-close').click()")
        await logout()

        result = await call(
            "Network.setCookie",
            {
                "name": auth.SESSION_COOKIE,
                "value": viewer_token,
                "url": smoke.ORIGIN + "/",
                "secure": True,
                "httpOnly": True,
                "sameSite": "Lax",
            },
        )
        assert result["success"]
        await navigate("/")
        await sign_in()
        await cookie(False)
        await assert_denied()
        new_token = await login("uninvited", "viewer")
        assert new_token != viewer_token and fixture.identity(new_token) == (123, True)
        await logout()
        assert fixture.identity(new_token) is None
        print(
            json.dumps(
                {
                    "access_requests_browser": "passed",
                    "request_without_session": True,
                    "pending_denied": True,
                    "admin_stale_refresh_and_approve": True,
                    "viewer_search_only": True,
                    "revocation_reapproval_old_token_denied": True,
                }
            )
        )


if __name__ == "__main__":
    smoke.Fixtures = AccessFixtures
    smoke.create_staged_app = stage_with_access
    smoke.browser_checks = browser_checks
    smoke.main()
