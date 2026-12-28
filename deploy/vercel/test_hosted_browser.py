"""Hosted Ask/Search UI contract using local Chromium and simulated API only."""

import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from backend.test_frontend import browser_path

ROOT = Path(__file__).resolve().parents[2]


def test_hosted_ask_default_and_conversation_boundaries(tmp_path):
    browser = browser_path()
    config = ROOT / "deploy" / "vercel"
    shared = ROOT / "frontend" / "public"
    before, after = (
        (config / "hosted_browser_fixture.js").read_bytes().split(b"// APP UNDER TEST")
    )
    pages = {
        "/": ("text/html; charset=utf-8", (config / "index.html").read_bytes()),
        "/ui/app.js": (
            "application/javascript; charset=utf-8",
            b'"use strict";\n' + before + (config / "app.js").read_bytes() + after,
        ),
        "/ui/client.js": (
            "application/javascript; charset=utf-8",
            (shared / "client.js").read_bytes(),
        ),
        "/ui/style.css": (
            "text/css; charset=utf-8",
            (shared / "style.css").read_bytes(),
        ),
        "/ui/atlas.svg": ("image/svg+xml", (shared / "atlas.svg").read_bytes()),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            page = pages.get(self.path)
            if page is None:
                self.send_error(404)
                return
            content_type, data = page
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            args = [
                browser,
                "--headless",
                "--no-first-run",
                "--disable-background-networking",
                "--disable-extensions",
                f"--user-data-dir={tmp_path}",
                "--window-size=1280,844",
                "--virtual-time-budget=10000",
                "--dump-dom",
                f"http://127.0.0.1:{server.server_port}/",
            ]
            if sys.platform.startswith("linux"):
                args[1:1] = ["--no-sandbox", "--disable-dev-shm-usage"]
            result = subprocess.run(
                args,
                capture_output=True,
                # Browser startup can be slow on shared runners. Keep a finite
                # deadline without mistaking startup overhead for a UI failure.
                timeout=120,
                check=True,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        finally:
            server.shutdown()
            thread.join()
    assert b'data-result="PASS"' in result.stdout, result.stdout[-7000:]
