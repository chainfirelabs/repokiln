"""Personal API keys for bearer access without a browser session."""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "api_keys",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("verifier", sa.String(64), nullable=False),
        sa.Column("owner", sa.String(500), nullable=False),
        sa.Column("owner_name", sa.String(200), nullable=False),
        sa.Column("role", sa.String(20), nullable=False),
        sa.Column("repositories", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        # NULL means the key never expires.
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_api_keys_owner", "api_keys", ["owner"])


def downgrade():
    op.drop_index("ix_api_keys_owner", table_name="api_keys")
    op.drop_table("api_keys")
