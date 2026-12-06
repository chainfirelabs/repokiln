"""Initial management database; immutable schema snapshot."""

from alembic import op
import sqlalchemy as sa

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "repositories",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("key", sa.String(200), unique=True, nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("config", sa.JSON, nullable=False),
        sa.Column("config_hash", sa.String(64), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_success", sa.DateTime(timezone=True)),
        sa.Column("archived", sa.Boolean, nullable=False),
        sa.Column("live_busy", sa.Boolean, nullable=False),
        sa.Column("conflict", sa.Text),
    )
    op.create_table(
        "runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "repository_id",
            sa.String(36),
            sa.ForeignKey("repositories.id"),
            nullable=False,
        ),
        sa.Column("job_uid", sa.String(100), unique=True),
        sa.Column("job_name", sa.String(100)),
        sa.Column("origin", sa.String(20), nullable=False),
        sa.Column("actor", sa.String(500)),
        sa.Column("idempotency_key", sa.String(128)),
        sa.Column("state", sa.String(30), nullable=False),
        sa.Column("reason", sa.Text),
        sa.Column("config_hash", sa.String(64), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("progress", sa.JSON, nullable=False),
        sa.UniqueConstraint("repository_id", "actor", "idempotency_key"),
    )
    for column in ("repository_id", "state", "requested_at"):
        op.create_index("ix_runs_" + column, "runs", [column])
    op.create_table(
        "attempts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "run_id",
            sa.String(36),
            sa.ForeignKey("runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("pod_uid", sa.String(100), unique=True, nullable=False),
        sa.Column("pod_name", sa.String(100), nullable=False),
        sa.Column("state", sa.String(30), nullable=False),
        sa.Column("reason", sa.Text),
        sa.Column("exit_code", sa.Integer),
        sa.Column("image", sa.String(500)),
        sa.Column("log_status", sa.String(30), nullable=False),
        sa.Column("log_cursor", sa.String(100)),
        sa.Column("cursor_count", sa.Integer, nullable=False),
    )
    op.create_index("ix_attempts_run_id", "attempts", ["run_id"])
    op.create_table(
        "log_chunks",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column(
            "attempt_id",
            sa.String(36),
            sa.ForeignKey("attempts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_log_chunks_attempt_id", "log_chunks", ["attempt_id"])
    op.create_index("ix_log_chunks_created_at", "log_chunks", ["created_at"])
    op.create_table(
        "run_events",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column(
            "run_id",
            sa.String(36),
            sa.ForeignKey("runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("state", sa.String(30), nullable=False),
        sa.Column("detail", sa.Text),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_run_events_run_id", "run_events", ["run_id"])
    op.create_table(
        "browser_sessions",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("subject", sa.String(500), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("groups", sa.JSON, nullable=False),
        sa.Column("csrf", sa.String(100), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_browser_sessions_expires_at", "browser_sessions", ["expires_at"]
    )
    op.create_table(
        "audit_events",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("actor", sa.String(500), nullable=False),
        sa.Column("action", sa.String(50), nullable=False),
        sa.Column("repository_id", sa.String(36)),
        sa.Column("result", sa.String(100), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_audit_events_created_at", "audit_events", ["created_at"])
    op.create_table(
        "controller_state",
        sa.Column("id", sa.String(100), primary_key=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("coverage_start", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "storage_samples",
        sa.Column("id", sa.String(100), primary_key=True),
        sa.Column(
            "repository_id",
            sa.String(36),
            sa.ForeignKey("repositories.id"),
            nullable=False,
        ),
        sa.Column("mode", sa.String(20), nullable=False),
        sa.Column("data", sa.JSON, nullable=False),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_storage_samples_repository_id", "storage_samples", ["repository_id"]
    )
    op.create_index(
        "ix_storage_samples_measured_at", "storage_samples", ["measured_at"]
    )


def downgrade():
    for table in (
        "storage_samples",
        "controller_state",
        "audit_events",
        "browser_sessions",
        "run_events",
        "log_chunks",
        "attempts",
        "runs",
        "repositories",
    ):
        op.drop_table(table)
