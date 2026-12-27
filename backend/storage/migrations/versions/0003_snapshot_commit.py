"""Record the immutable Git commit for indexed repository snapshots."""

import sqlalchemy as sa
from alembic import op

revision = "0003_snapshot_commit"
down_revision = "0002_hybrid_search"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("repositories", sa.Column("commit_sha", sa.String(40), nullable=True))


def downgrade():
    op.drop_column("repositories", "commit_sha")
