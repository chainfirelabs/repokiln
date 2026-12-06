"""Track Helm ownership of bootstrapped credentials."""

from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "credentials",
        sa.Column("managed_by", sa.String(20), nullable=False, server_default="api"),
    )
    op.add_column("credentials", sa.Column("bootstrap_owner", sa.String(36)))


def downgrade():
    # Older APIs cannot enforce Helm ownership. Revoke instead of exposing editable tokens.
    op.execute(
        "UPDATE credentials SET revoked_at = CURRENT_TIMESTAMP WHERE managed_by = 'helm' AND revoked_at IS NULL"
    )
    op.drop_column("credentials", "bootstrap_owner")
    op.drop_column("credentials", "managed_by")
