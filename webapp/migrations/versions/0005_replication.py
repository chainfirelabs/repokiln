"""Scoped replica enrollment, assignments and durable delivery state."""

from alembic import op
import sqlalchemy as sa

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "audit_events",
        sa.Column("details", sa.JSON(), nullable=False, server_default="{}"),
    )
    op.create_table(
        "replication_peers",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("verifier", sa.String(64), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen", sa.DateTime(timezone=True)),
        sa.Column("slots", sa.JSON(), nullable=False),
        sa.Column("reports", sa.JSON(), nullable=False),
        sa.Column("public_url", sa.String(500), nullable=False),
        sa.Column("assignments", sa.JSON(), nullable=False),
    )
    op.create_table(
        "replication_state",
        sa.Column(
            "repository_id",
            sa.String(36),
            sa.ForeignKey("repositories.id"),
            primary_key=True,
        ),
        sa.Column("desired", sa.JSON(), nullable=False),
        sa.Column("applied", sa.String(36)),
        sa.Column("last_error", sa.Text()),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_column("audit_events", "details")
    op.drop_table("replication_state")
    op.drop_table("replication_peers")
