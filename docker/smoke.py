"""Verify a running local Code Atlas stack without changing existing indexes."""

import argparse
import json
from urllib.request import Request, urlopen

SAMPLE = "https://github.com/pypa/sampleproject"


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def verify(port: int, *, sample: bool, ask: bool):
    def request(path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            headers={"Content-Type": "application/json"} if data else {},
        )
        with urlopen(req, timeout=900) as response:
            if response.headers.get_content_type() == "application/json":
                return json.load(response)
            return response.read().decode()

    check(request("/health") == {"status": "ok"}, "Database health check failed")
    page = request("/")
    for asset in ("client.js", "app.js", "style.css", "atlas.svg"):
        path = f"/ui/{asset}"
        check(path in page and request(path), f"Missing workspace asset {path}")
    page = request("/repositories?limit=100")
    check(isinstance(page, list), "Invalid repository list")
    print("Workspace, API and repository table are available.")
    if not sample:
        return

    offset = 0
    while True:
        match = next((row for row in page if row["url"] == SAMPLE), None)
        if match:
            repo_id = match["id"]
            break
        if len(page) < 100:
            result = request("/repositories", {"repository_url": SAMPLE})
            repo_id = result["repository_id"]
            break
        offset += len(page)
        page = request(f"/repositories?limit=100&offset={offset}")

    base = f"/repositories/{repo_id}"
    hits = request(base + "/search", {"query": "add_one"})
    check(
        any(hit["name"] == "add_one" for hit in hits)
        and all(hit["repository_id"] == repo_id for hit in hits),
        "Expected the sample's add_one function in scoped search results",
    )
    print("Sample repository and hybrid search verified.")
    if ask:
        answer = request(base + "/ask", {"question": "What does add_one return?"})
        check(
            "[1]" in answer["text"]
            and any(hit["name"] == "add_one" for hit in answer["sources"])
            and all(hit["repository_id"] == repo_id for hit in answer["sources"]),
            "Expected a cited answer from the sample repository",
        )
        print("Cited answer:", answer["text"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--sample", action="store_true", help="Index or reuse PyPA sample"
    )
    parser.add_argument(
        "--ask", action="store_true", help="Also call Groq on sample code"
    )
    args = parser.parse_args()
    verify(args.port, sample=args.sample or args.ask, ask=args.ask)
