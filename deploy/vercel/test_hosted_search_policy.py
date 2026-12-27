"""Unit and optional isolated-Postgres tests of hosted search admission."""

import os
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from backend.api import SearchRequest
from deploy.vercel import hosted_search_policy as policy


@pytest.mark.parametrize("principal_id", [None, True, False, 0, -1, "123", 2**63])
def test_invalid_identity_precedes_quota(monkeypatch, principal_id):
    reserve = Mock()
    monkeypatch.setattr(policy, "reserve_search", reserve)
    with pytest.raises(HTTPException) as error:
        policy.hosted_search_policy(
            SearchRequest(query="hello"), principal_id=principal_id
        )
    assert error.value.status_code == 401
    reserve.assert_not_called()


def test_utf8_query_limit_precedes_reservation(monkeypatch):
    reserve = Mock()
    monkeypatch.setattr(policy, "reserve_search", reserve)
    with pytest.raises(HTTPException) as error:
        policy.hosted_search_policy(SearchRequest(query="é" * 513), principal_id=123)
    assert error.value.status_code == 422
    reserve.assert_not_called()


def test_admitted_request_caps_top_k_and_discards_client_identity(monkeypatch):
    reserve = Mock(return_value=True)
    monkeypatch.setattr(policy, "reserve_search", reserve)
    body = SearchRequest(query="é" * 512, top_k=50, session_id=uuid4(), user_id=uuid4())
    result = policy.hosted_search_policy(body, principal_id=123)
    reserve.assert_called_once_with(123)
    assert result.top_k == policy.MAX_TOP_K
    assert result.query == body.query
    assert result.user_id is None and result.session_id is None
    assert body.top_k == 50 and body.user_id is not None


def test_denied_quota_prevents_search(monkeypatch):
    reserve = Mock(return_value=False)
    monkeypatch.setattr(policy, "reserve_search", reserve)
    with pytest.raises(HTTPException) as error:
        policy.hosted_search_policy(SearchRequest(query="hello"), principal_id=123)
    assert error.value.status_code == 429
    reserve.assert_called_once_with(123)


def test_reservation_is_bound_and_transaction_exits(monkeypatch):
    engine = MagicMock()
    transaction = engine.begin.return_value
    connection = transaction.__enter__.return_value
    connection.scalar.return_value = True
    monkeypatch.setattr(policy, "quota_engine", lambda: engine)
    assert policy.reserve_search(123) is True
    statement, params = connection.scalar.call_args.args
    assert str(statement) == "SELECT atlas_hosted.reserve_search(:principal_id)"
    assert params == {"principal_id": 123}
    transaction.__exit__.assert_called_once_with(None, None, None)
    assert connection.execute.call_count == 2


@pytest.mark.parametrize("result", [False, None])
def test_non_true_database_result_denies(monkeypatch, result):
    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value.scalar.return_value = result
    monkeypatch.setattr(policy, "quota_engine", lambda: engine)
    assert policy.reserve_search(123) is False


def test_database_and_commit_failures_fail_closed(monkeypatch):
    engine = MagicMock()
    engine.begin.side_effect = OperationalError("test", {}, Exception("test"))
    monkeypatch.setattr(policy, "quota_engine", lambda: engine)
    with pytest.raises(HTTPException) as error:
        policy.reserve_search(123)
    assert error.value.status_code == 503

    engine.begin.side_effect = None
    engine.begin.return_value.__enter__.return_value.scalar.return_value = True
    engine.begin.return_value.__exit__.side_effect = OperationalError(
        "commit", {}, Exception("test")
    )
    with pytest.raises(HTTPException) as error:
        policy.reserve_search(123)
    assert error.value.status_code == 503


def _isolated_engine(env: str, *, role: str):
    url = os.environ.get(env)
    if not url:
        pytest.skip(f"{env} is not configured for isolated hosted integration tests")
    parsed = make_url(url)
    assert parsed.host in {"localhost", "127.0.0.1", "::1"}
    assert parsed.database == "atlas_index_test"
    assert parsed.username == role
    return create_engine(parsed, hide_parameters=True)


@pytest.fixture
def isolated_quota(monkeypatch):
    # This fixture never touches a remote or user-supplied production database.
    owner = _isolated_engine("ATLAS_TEST_OWNER_URL", role="postgres")
    reader = _isolated_engine("ATLAS_TEST_PREVIEW_URL", role="atlas_preview")
    monkeypatch.setattr(policy, "quota_engine", lambda: reader)

    def reset():
        with owner.begin() as conn:
            conn.execute(text("DELETE FROM atlas_hosted.search_quota_principal"))
            conn.execute(
                text(
                    """
                    UPDATE atlas_hosted.search_quota_global
                    SET day_bucket = timezone('UTC', clock_timestamp())::date,
                        minute_bucket = date_trunc(
                            'minute', timezone('UTC', clock_timestamp())
                        ),
                        day_count = 0, minute_count = 0
                    WHERE singleton
                    """
                )
            )

    try:
        reset()
        yield owner
    finally:
        reset()
        reader.dispose()
        owner.dispose()


def test_real_least_privilege_and_daily_global_atomicity(isolated_quota):
    # Seed to one daily admission remaining: the daily bucket is stable even
    # if the parallel test happens to cross a UTC minute boundary.
    owner = isolated_quota
    with owner.begin() as conn:
        for table in ("search_quota_global", "search_quota_principal"):
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                assert (
                    conn.scalar(
                        text("SELECT has_table_privilege('atlas_preview', :t, :p)"),
                        {"t": f"atlas_hosted.{table}", "p": privilege},
                    )
                    is False
                )
        assert (
            conn.scalar(
                text(
                    "SELECT has_function_privilege("
                    "'atlas_indexer', 'atlas_hosted.reserve_search(bigint)', 'EXECUTE')"
                )
            )
            is False
        )
        conn.execute(text("UPDATE atlas_hosted.search_quota_global SET day_count = 59"))
    with ThreadPoolExecutor(max_workers=8) as pool:
        admitted = list(pool.map(policy.reserve_search, range(100, 108)))
    assert admitted.count(True) == 1
    with owner.begin() as conn:
        assert (
            conn.scalar(text("SELECT day_count FROM atlas_hosted.search_quota_global"))
            == 60
        )
        assert (
            conn.scalar(
                text("SELECT count(*) FROM atlas_hosted.search_quota_principal")
            )
            == 1
        )


def test_real_principal_limit_does_not_consume_global_quota(isolated_quota):
    owner = isolated_quota
    assert policy.reserve_search(123) is True
    with owner.begin() as conn:
        conn.execute(
            text("UPDATE atlas_hosted.search_quota_principal SET day_count = 19")
        )
    with ThreadPoolExecutor(max_workers=8) as pool:
        admitted = list(pool.map(policy.reserve_search, [123] * 8))
    assert admitted.count(True) == 1
    assert policy.reserve_search(456) is True
    with owner.begin() as conn:
        assert (
            conn.scalar(
                text(
                    "SELECT day_count FROM atlas_hosted.search_quota_principal "
                    "WHERE principal_id = 123"
                )
            )
            == 20
        )
        assert (
            conn.scalar(text("SELECT day_count FROM atlas_hosted.search_quota_global"))
            == 3
        )


def test_real_utc_rollover_and_bounded_principal_retention(isolated_quota):
    owner = isolated_quota
    assert policy.reserve_search(123) is True
    with owner.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE atlas_hosted.search_quota_global
                SET day_bucket=day_bucket-1,
                    minute_bucket=minute_bucket-interval '1 day',
                    day_count=60, minute_count=6
                """
            )
        )
        conn.execute(
            text(
                """
                UPDATE atlas_hosted.search_quota_principal
                SET day_bucket=day_bucket-1,
                    minute_bucket=minute_bucket-interval '1 day',
                    day_count=20, minute_count=3
                """
            )
        )
    assert policy.reserve_search(456) is True
    with owner.begin() as conn:
        assert (
            conn.scalar(text("SELECT day_count FROM atlas_hosted.search_quota_global"))
            == 1
        )
        assert list(
            conn.scalars(
                text("SELECT principal_id FROM atlas_hosted.search_quota_principal")
            )
        ) == [456]
        conn.execute(
            text(
                """
                UPDATE atlas_hosted.search_quota_global
                SET minute_bucket=minute_bucket+interval '1 hour'
                """
            )
        )
    assert policy.reserve_search(456) is False


def test_real_minute_limits_reset_without_erasing_daily_counts(isolated_quota):
    owner = isolated_quota

    def set_global_minute(count, *, advance=False):
        with owner.begin() as conn:
            conn.execute(
                text(
                    """
                    UPDATE atlas_hosted.search_quota_global
                    SET minute_bucket = date_trunc(
                        'minute', timezone('UTC', clock_timestamp())
                    ) - CASE WHEN :advance THEN interval '1 minute'
                             ELSE interval '0 minute' END,
                        minute_count = :count
                    """
                ),
                {"count": count, "advance": advance},
            )

    # Deliberately seed the current minute bucket of the global quota.
    # If we straddle a real minute boundary, repeat against the new bucket.
    for _ in range(3):
        set_global_minute(6)
        if not policy.reserve_search(123):
            break
    else:
        pytest.fail("Global per-minute quota did not deny the request")

    set_global_minute(6, advance=True)
    assert policy.reserve_search(456) is True

    def set_principal_minute(count, *, advance=False):
        with owner.begin() as conn:
            conn.execute(
                text(
                    """
                    UPDATE atlas_hosted.search_quota_principal
                    SET minute_bucket = date_trunc(
                        'minute', timezone('UTC', clock_timestamp())
                    ) - CASE WHEN :advance THEN interval '1 minute'
                             ELSE interval '0 minute' END,
                        minute_count = :count
                    WHERE principal_id = 456
                    """
                ),
                {"count": count, "advance": advance},
            )

    for _ in range(3):
        set_global_minute(0)
        set_principal_minute(3)
        if not policy.reserve_search(456):
            break
    else:
        pytest.fail("Per-principal minute quota did not deny the request")

    with owner.begin() as conn:
        previous_daily = conn.scalar(
            text(
                "SELECT day_count FROM atlas_hosted.search_quota_principal "
                "WHERE principal_id = 456"
            )
        )
    set_principal_minute(3, advance=True)
    assert policy.reserve_search(456) is True
    with owner.begin() as conn:
        state = conn.execute(
            text(
                "SELECT day_count, minute_count "
                "FROM atlas_hosted.search_quota_principal WHERE principal_id = 456"
            )
        ).one()
        assert tuple(state) == (previous_daily + 1, 1)
