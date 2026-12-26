"""Run the workspace in isolated Chromium profiles with a simulated API."""

import os
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from fastapi.testclient import TestClient

from backend.api import app

TEST_SCRIPT = Path(__file__).parents[1] / "frontend" / "browser_test.js"


def browser_path():
    for name in ("chrome", "chromium", "google-chrome", "msedge"):
        if path := shutil.which(name):
            return path
    for path in (
        "C:/Program Files/Google/Chrome/Application/chrome.exe",
        "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ):
        if Path(path).is_file():
            return path
    pytest.skip("Chrome, Chromium or Edge required for browser tests")


@pytest.mark.parametrize("width", [390, 1280])
def test_workspace_in_browser(tmp_path, width):
    browser = browser_path()
    # Fetch only the real static responses. No database or live provider is used.
    client = TestClient(app)
    pages = {
        path: client.get(path)
        for path in (
            "/",
            "/ui/app.js",
            "/ui/client.js",
            "/ui/style.css",
            "/ui/atlas.svg",
        )
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            page = pages.get(self.path)
            if page is None:
                self.send_error(404)
                return
            data = page.content
            if self.path == "/ui/app.js":
                before, after = TEST_SCRIPT.read_bytes().split(b"// APP UNDER TEST")
                data = b'"use strict";\n' + before + data + after
            elif self.path == "/ui/style.css" and width == 390:
                # Desktop headless Chrome enforces a minimum window width.
                data += b"\nbody,aside.open {width:390px}"
            self.send_response(200)
            self.send_header("Content-Type", page.headers["content-type"])
            if self.path == "/":
                self.send_header(
                    "Content-Security-Policy", page.headers["content-security-policy"]
                )
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            browser_args = [
                browser,
                "--headless",
                "--no-first-run",
                "--disable-background-networking",
                "--disable-extensions",
                f"--user-data-dir={tmp_path}",
                f"--window-size={width},844",
                "--virtual-time-budget=10000",
                "--dump-dom",
                f"http://127.0.0.1:{server.server_port}/",
            ]
            if sys.platform.startswith("linux"):
                browser_args[1:1] = [
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ]
            result = subprocess.run(
                browser_args,
                capture_output=True,
                timeout=60,
                check=True,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        finally:
            server.shutdown()
            thread.join()
    assert b'data-result="PASS"' in result.stdout, result.stdout[:1200]
