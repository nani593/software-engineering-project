"""Add generated full-text search vectors and a GIN index."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0002_hybrid_search"
down_revision = "0001_initial"
branch_labels = None
depends_on = None

SEARCH_VECTOR_EXPRESSION = (
    "to_tsvector('simple'::regconfig, "
    "coalesce(replace(file_path, '_', ' '), '') || ' ' || "
    "coalesce(replace(name, '_', ' '), '') || ' ' || "
    "coalesce(replace(parent_name, '_', ' '), '') || ' ' || "
    "coalesce(replace(chunk_type, '_', ' '), '') || ' ' || "
    "replace(content, '_', ' '))"
)


def upgrade() -> None:
    op.add_column(
        "code_chunks",
        sa.Column(
            "search_vector",
            postgresql.TSVECTOR(),
            sa.Computed(SEARCH_VECTOR_EXPRESSION, persisted=True),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_code_chunks_search_vector",
        "code_chunks",
        ["search_vector"],
        postgresql_using="gin",
    )


def downgrade() -> None:
    op.drop_index("ix_code_chunks_search_vector", table_name="code_chunks")
    op.drop_column("code_chunks", "search_vector")
