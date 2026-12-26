import os

import pytest
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


def _test_database_url() -> str:
    load_dotenv()
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.fail(
            "TEST_DATABASE_URL is required; configure a dedicated PostgreSQL "
            "test database before running integration tests."
        )

    parsed = make_url(url)
    database_name = (parsed.database or "").lower()
    development_url = os.getenv("DATABASE_URL")
    if "test" not in database_name:
        pytest.fail(
            "TEST_DATABASE_URL must target a database whose name contains 'test'."
        )
    if development_url and url == development_url:
        pytest.fail("TEST_DATABASE_URL must differ from DATABASE_URL.")
    return url


@pytest.fixture(scope="session")
def test_engine():
    url = _test_database_url()
    engine = create_engine(url, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        yield engine
    except Exception as exc:
        pytest.fail(
            f"PostgreSQL test database is unavailable: {exc}",
            pytrace=False,
        )
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def disable_langfuse_tracing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "false")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-retrieval",
        action="store_true",
        help="Run pinned GitHub benchmarks with --run-integration and real embeddings.",
    )
    parser.addoption(
        "--run-integration",
        action="store_true",
        default=False,
        help="Run PostgreSQL integration tests.",
    )


def pytest_collection_modifyitems(
    config: pytest.Config,
    items: list[pytest.Item],
) -> None:
    if config.getoption("--run-retrieval") and not config.getoption(
        "--run-integration"
    ):
        raise pytest.UsageError("--run-retrieval also requires --run-integration")
    if not config.getoption("--run-retrieval"):
        for item in items:
            if "retrieval_benchmark" in item.keywords:
                item.add_marker(pytest.mark.skip(reason="Pass --run-retrieval"))
    if config.getoption("--run-integration"):
        return

    skip_integration = pytest.mark.skip(
        reason="PostgreSQL integration test; pass --run-integration to execute",
    )
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip_integration)
