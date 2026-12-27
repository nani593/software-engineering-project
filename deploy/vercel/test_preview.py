from fastapi.testclient import TestClient


def test_preview_auth_and_mutation_guards(monkeypatch):
    monkeypatch.setenv("ATLAS_ONNX_MODEL_DIR", "unused")
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "false")
    from deploy.vercel.app import app

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://unused")
    monkeypatch.setenv("ATLAS_AUTH_MODE", "basic")
    monkeypatch.setenv("ATLAS_PREVIEW_PASSWORD", "test-only")
    monkeypatch.delenv("ATLAS_HOSTED_ASK_ENABLED", raising=False)
    with TestClient(app) as client:
        assert client.get("/").status_code == 401
        assert client.get("/", auth=("atlas", "wrong")).status_code == 401
        auth = ("atlas", "test-only")
        assert client.get("/", auth=auth).status_code == 200
        assert client.get("/health").status_code == 401
        assert client.get("/capabilities", auth=auth).json()["ask_enabled"] is False
        base = "/repositories/00000000-0000-0000-0000-000000000000"
        assert client.post("/repositories", json={}, auth=auth).status_code == 403
        assert client.post(base + "/refresh", auth=auth).status_code == 403
        assert client.delete(base, auth=auth).status_code == 403
        assert client.post(base + "/ask", json={}, auth=auth).status_code == 403
        assert (
            client.post(base + "/search", content=b"x" * 20001, auth=auth).status_code
            == 413
        )


def test_hosted_ask_routes_are_protected_and_quota_denied(monkeypatch):
    monkeypatch.setenv("ATLAS_ONNX_MODEL_DIR", "unused")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://unused")
    monkeypatch.setenv("ATLAS_AUTH_MODE", "basic")
    monkeypatch.setenv("ATLAS_PREVIEW_PASSWORD", "test-only")
    monkeypatch.setenv("ATLAS_HOSTED_ASK_ENABLED", "true")
    monkeypatch.setenv("GROQ_API_KEY", "test-only")
    from deploy.vercel import hosted_ask
    from deploy.vercel.app import app

    monkeypatch.setattr(hosted_ask, "reserve_ask", lambda: False)
    with TestClient(app) as client:
        auth = ("atlas", "test-only")
        base = "/repositories/00000000-0000-0000-0000-000000000000"
        assert client.get("/capabilities", auth=auth).json()["ask_enabled"] is True
        assert client.post(base + "/ask", json={"question": "how?"}).status_code == 401
        assert (
            client.post(base + "/ask", json={"question": "how?"}, auth=auth).status_code
            == 429
        )
        assert client.post(base + "/refresh", json={}, auth=auth).status_code == 403
        assert client.delete(base, auth=auth).status_code == 403
