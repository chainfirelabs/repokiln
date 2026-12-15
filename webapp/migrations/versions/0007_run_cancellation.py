"""Operator cancellation requests for active sync runs."""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    # Nullable columns without defaults: metadata-only on PostgreSQL, no rewrite.
    op.add_column("runs", sa.Column("cancel_requested_at", sa.DateTime(timezone=True)))
    op.add_column("runs", sa.Column("cancel_requested_by", sa.String(500)))


def downgrade():
    op.drop_column("runs", "cancel_requested_by")
    op.drop_column("runs", "cancel_requested_at")
