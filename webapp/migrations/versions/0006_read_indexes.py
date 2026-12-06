"""Indexes for bounded dashboard, throttle and retention queries."""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

INDEXES = [
    (
        "ix_storage_repository_mode_measured",
        "storage_samples",
        ["repository_id", "mode", "measured_at"],
    ),
    (
        "ix_runs_repository_operation_requested",
        "runs",
        ["repository_id", "operation", "requested_at"],
    ),
    (
        "ix_runs_repository_state_finished",
        "runs",
        ["repository_id", "state", "finished_at"],
    ),
    ("ix_runs_finished_at", "runs", ["finished_at"]),
    ("ix_audit_actor_created", "audit_events", ["actor", "created_at"]),
]


def upgrade():
    for name, table, columns in INDEXES:
        op.create_index(name, table, columns)


def downgrade():
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)
