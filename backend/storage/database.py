"""Database engine and session configuration."""

import os
from typing import Optional

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

load_dotenv()


def get_database_url() -> str:
    url = os.getenv("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not configured.")
    return url


def create_database_engine(
    database_url: Optional[str] = None, *, read_only_snapshot: bool = False
) -> Engine:
    """Create an engine; callers own its lifecycle and disposal."""
    url = database_url or get_database_url()
    if read_only_snapshot:
        return create_engine(
            url,
            pool_pre_ping=True,
            isolation_level="REPEATABLE READ",
            execution_options={
                "postgresql_readonly": True,
                "atlas_read_only_snapshot": True,
            },
        )
    return create_engine(url, pool_pre_ping=True)


def create_session_factory(engine: Engine) -> sessionmaker:
    return sessionmaker(
        bind=engine,
        autoflush=False,
        expire_on_commit=False,
        info={
            "atlas_read_only_snapshot": engine.get_execution_options().get(
                "atlas_read_only_snapshot"
            )
            is True
        },
    )
