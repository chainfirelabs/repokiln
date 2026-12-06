"""Private credentials, hosted artifacts, revisions and operational state."""

from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "endpoint_observations",
        sa.Column(
            "repository_id",
            sa.String(36),
            sa.ForeignKey("repositories.id"),
            primary_key=True,
        ),
        sa.Column("status", sa.String(50), nullable=False),
        sa.Column("http_status", sa.Integer),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "installations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("config", sa.JSON, nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "users",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("issuer", sa.String(500), nullable=False),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("last_login", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("issuer", "subject"),
    )
    op.create_table(
        "storage_targets",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("identity", sa.JSON, nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.add_column(
        "storage_samples",
        sa.Column("target_id", sa.String(32), sa.ForeignKey("storage_targets.id")),
    )
    op.add_column(
        "audit_events",
        sa.Column("request_id", sa.String(36), nullable=False, server_default="legacy"),
    )
    op.add_column(
        "controller_state",
        sa.Column("details", sa.JSON, nullable=False, server_default="{}"),
    )
    op.add_column(
        "attempts",
        sa.Column("spool_cursor", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column(
        "attempts",
        sa.Column("spool_receipts", sa.JSON, nullable=False, server_default="{}"),
    )
    op.add_column(
        "runs",
        sa.Column("operation", sa.String(20), nullable=False, server_default="sync"),
    )
    op.add_column(
        "runs", sa.Column("payload", sa.JSON, nullable=False, server_default="{}")
    )
    op.add_column(
        "runs", sa.Column("snapshot", sa.JSON, nullable=False, server_default="{}")
    )
    op.add_column("log_chunks", sa.Column("compressed", sa.LargeBinary))
    op.add_column("log_chunks", sa.Column("checksum", sa.String(64)))
    op.create_table(
        "credentials",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("verifier", sa.String(64), nullable=False),
        sa.Column("purpose", sa.String(20), nullable=False),
        sa.Column("repositories", sa.JSON, nullable=False),
        sa.Column("actor", sa.String(500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "artifacts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "repository_id",
            sa.String(36),
            sa.ForeignKey("repositories.id"),
            nullable=False,
        ),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("version", sa.String(200), nullable=False),
        sa.Column("architecture", sa.String(40), nullable=False),
        sa.Column("size", sa.BigInteger, nullable=False),
        sa.Column("actor", sa.String(500), nullable=False),
        sa.Column("state", sa.String(30), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("retired_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("repository_id", "name", "version", "architecture"),
        sa.UniqueConstraint("repository_id", "sha256"),
    )
    op.create_index("ix_artifacts_repository_id", "artifacts", ["repository_id"])
    op.create_table(
        "repository_snapshots",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "repository_id",
            sa.String(36),
            sa.ForeignKey("repositories.id"),
            nullable=False,
        ),
        sa.Column("config_hash", sa.String(64), nullable=False),
        sa.Column("config", sa.JSON, nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("repository_id", "config_hash"),
    )
    op.create_index(
        "ix_repository_snapshots_repository_id",
        "repository_snapshots",
        ["repository_id"],
    )
    op.create_table(
        "watch_checkpoints",
        sa.Column("id", sa.String(100), primary_key=True),
        sa.Column("resource_version", sa.String(100), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "incidents",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "repository_id",
            sa.String(36),
            sa.ForeignKey("repositories.id"),
            nullable=False,
        ),
        sa.Column("category", sa.String(50), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("detail", sa.Text, nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("delivered_state", sa.String(20)),
        sa.Column("delivery_attempts", sa.Integer, nullable=False),
        sa.Column("retry_after", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_incidents_repository_id", "incidents", ["repository_id"])


def downgrade():
    op.drop_table("endpoint_observations")
    op.drop_column("storage_samples", "target_id")
    for name in ("storage_targets", "users", "installations"):
        op.drop_table(name)
    op.drop_column("controller_state", "details")
    op.drop_column("audit_events", "request_id")
    for table in (
        "incidents",
        "watch_checkpoints",
        "repository_snapshots",
        "artifacts",
        "credentials",
    ):
        op.drop_table(table)
    for column in ("checksum", "compressed"):
        op.drop_column("log_chunks", column)
    for column in ("spool_cursor", "spool_receipts"):
        op.drop_column("attempts", column)
    for column in ("snapshot", "payload", "operation"):
        op.drop_column("runs", column)
