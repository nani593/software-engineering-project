from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from backend import api

URL = "https://github.com/example/demo"


def test_workspace_serves_only_public_assets(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    factory = Mock()
    with TestClient(api.create_app(factory)) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "Code Atlas" in page.text
        assert "default-src 'self'" in page.headers["content-security-policy"]
        for asset in ("style.css", "client.js", "app.js", "atlas.svg"):
            assert f"/ui/{asset}" in page.text
            assert client.get(f"/ui/{asset}").status_code == 200
        for path in (
            "/ui/index.html",
            "/ui/.env",
            "/ui/%2e%2e/backend/api.py",
            "/backend/api.py",
        ):
            assert client.get(path).status_code == 404
    factory.assert_not_called()


def test_health_docs_and_engine_lifecycle(monkeypatch):
    engine = Mock()
    factory = MagicMock()
    monkeypatch.setattr(api, "create_database_engine", lambda: engine)
    monkeypatch.setattr(api, "create_session_factory", lambda _: factory)
    loader = Mock()
    monkeypatch.setattr(api, "CodeEmbedder", loader)
    with TestClient(api.create_app()) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert len(client.get("/openapi.json").json()["paths"]) == 6
        assert client.get("/docs").status_code == 200
        loader.assert_not_called()
        factory.side_effect = SQLAlchemyError("private database info")
        response = client.get("/health")
        assert response.status_code == 503
        assert "private" not in response.text
    engine.dispose.assert_called_once()


@pytest.mark.parametrize("route,field", [("ask", "question"), ("search", "query")])
def test_ids_reach_trace_before_retrieval(monkeypatch, route, field):
    trace = MagicMock()
    monkeypatch.setattr(api, "trace_span", trace)
    monkeypatch.setattr(api, "_indexed_url", Mock(side_effect=api.HTTPException(404)))
    session_id = uuid4()
    user_id = uuid4()
    with TestClient(api.create_app(Mock())) as client:
        response = client.post(
            f"/repositories/{uuid4()}/{route}",
            json={
                field: "hello",
                "session_id": str(session_id),
                "user_id": str(user_id),
            },
        )
    assert response.status_code == 404
    assert trace.call_args.kwargs["session_id"] == session_id
    assert trace.call_args.kwargs["user_id"] == user_id


def test_invalid_inputs_do_not_access_database():
    factory = Mock()
    with TestClient(api.create_app(factory)) as client:
        base = f"/repositories/{uuid4()}"
        for endpoint, data in [
            ("/repositories", {"repository_url": "file:///tmp/repo"}),
            ("/repositories", {"repository_url": URL + ".git.git"}),
            (base + "/search", {"query": "bad\x00query"}),
            (base + "/search", {"query": "   "}),
            (base + "/search", {"query": "hello", "top_k": True}),
            (base + "/ask", {"question": "hello", "top_k": 51}),
            (base + "/ask", {"question": "hello", "session_id": "private text"}),
            (base + "/search", {"query": "hello", "user_id": "private text"}),
            (base + "/ask", {"question": "hello", "prompt_budget": -1}),
            (base + "/ask", {"question": "hello", "repository_url": URL}),
        ]:
            assert client.post(endpoint, json=data).status_code == 422
        assert client.get("/repositories/no-uuid").status_code == 422
        assert client.get("/repositories?limit=101").status_code == 422
        assert client.get(f"/repositories?offset={2**63}").status_code == 422
    factory.assert_not_called()


def test_clone_error_releases_write_slot_and_reuses_model(monkeypatch):
    factory = MagicMock()
    factory.return_value.__enter__.return_value.scalar.return_value = None
    loader = Mock()
    monkeypatch.setattr(api, "CodeEmbedder", loader)
    result = api.IndexResult(uuid4(), URL, 1, 1)
    index = Mock(side_effect=[api.CloneError("private git details"), result])
    monkeypatch.setattr(api, "index_repository", index)
    with TestClient(api.create_app(factory)) as client:
        data = {"repository_url": URL}
        response = client.post("/repositories", json=data)
        assert response.status_code == 502 and "private" not in response.text
        assert client.post("/repositories", json=data).status_code == 201
    loader.assert_called_once()


def test_overlapping_mutations_fail_fast_while_health_remains_available(monkeypatch):
    factory = MagicMock()
    factory.return_value.__enter__.return_value.scalar.return_value = None
    started, release = Event(), Event()

    def index(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return api.IndexResult(uuid4(), URL, 1, 1)

    monkeypatch.setattr(api, "index_repository", index)
    with TestClient(api.create_app(factory, embedder=Mock())) as client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                client.post, "/repositories", json={"repository_url": URL}
            )
            try:
                assert started.wait(5)
                assert client.delete(f"/repositories/{uuid4()}").status_code == 409
                assert client.get("/health").status_code == 200
            finally:
                release.set()
            assert future.result().status_code == 201


def test_model_load_can_retry_and_wrong_repository_never_reaches_chat(monkeypatch):
    monkeypatch.setattr(api, "_indexed_url", Mock(return_value=URL))
    loader = Mock(side_effect=[OSError("private path"), Mock()])
    monkeypatch.setattr(api, "CodeEmbedder", loader)
    search = Mock(return_value=[Mock(repository_id=uuid4())])
    monkeypatch.setattr(api, "search_repository", search)
    answer = Mock()
    monkeypatch.setattr(api, "generate_answer", answer)
    with TestClient(api.create_app(Mock())) as client:
        endpoint = f"/repositories/{uuid4()}/ask"
        body = {"question": "why?"}
        response = client.post(endpoint, json=body)
        assert response.status_code == 503 and "private" not in response.text
        assert client.post(endpoint, json=body).status_code == 409
    search.assert_called_once()
    answer.assert_not_called()


@pytest.mark.parametrize(
    "error,status",
    [
        (api.InvalidModelResponseError, 502),
        (api.MissingLLMConfiguration, 503),
        (api.ContextBudgetError, 422),
        (TimeoutError, 504),
    ],
)
def test_ask_maps_failures_without_leaking_details(monkeypatch, error, status):
    monkeypatch.setattr(api, "_indexed_url", Mock(return_value=URL))
    monkeypatch.setattr(api, "search_repository", Mock(return_value=[]))
    monkeypatch.setattr(api, "generate_answer", Mock(side_effect=error("private")))
    with TestClient(api.create_app(Mock(), embedder=Mock())) as client:
        response = client.post(
            f"/repositories/{uuid4()}/ask", json={"question": "what?"}
        )
        assert response.status_code == status
        assert "private" not in response.text
