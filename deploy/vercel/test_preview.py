from fastapi.testclient import TestClient


def test_preview_auth_and_mutation_guards(monkeypatch):
    monkeypatch.setenv("ATLAS_ONNX_MODEL_DIR", "unused")
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "false")
    from deploy.vercel.app import app

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://unused")
    monkeypatch.setenv("ATLAS_PREVIEW_PASSWORD", "test-only")
    with TestClient(app) as client:
        assert client.get("/").status_code == 401
        assert client.get("/", auth=("atlas", "wrong")).status_code == 401
        auth = ("atlas", "test-only")
        assert client.get("/", auth=auth).status_code == 200
        assert client.get("/health").status_code == 401
        base = "/repositories/00000000-0000-0000-0000-000000000000"
        assert client.post("/repositories", json={}, auth=auth).status_code == 403
        assert client.post(base + "/refresh", auth=auth).status_code == 403
        assert client.delete(base, auth=auth).status_code == 403
        assert client.post(base + "/ask", json={}, auth=auth).status_code == 403
        assert (
            client.post(base + "/search", content=b"x" * 20001, auth=auth).status_code
            == 413
        )
