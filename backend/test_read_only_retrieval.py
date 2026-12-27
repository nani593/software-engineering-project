"""Hosted retrieval must not request write-level row-lock permissions."""

from unittest.mock import Mock
from uuid import uuid4

import numpy as np
import pytest
from sqlalchemy.dialects import postgresql

from backend.storage import retrieval


@pytest.mark.parametrize("read_only", [True, False])
def test_parent_lock_depends_on_read_only_snapshot(monkeypatch, read_only):
    session = Mock()
    session.info = {"atlas_read_only_snapshot": read_only}
    session.scalar.return_value = uuid4()
    monkeypatch.setattr(retrieval, "search_code_chunks", lambda *args, **kw: [])
    monkeypatch.setattr(
        retrieval, "search_code_chunks_by_keyword", lambda *args, **kw: []
    )
    query = np.zeros(384, dtype=np.float32)
    query[0] = 1
    assert (
        retrieval.search_hybrid_code_chunks(
            session,
            "add_one",
            query,
            repository_url="https://github.com/pypa/sampleproject",
        )
        == []
    )
    stmt = session.scalar.call_args.args[0]
    sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert ("FOR SHARE" in sql) is not read_only
