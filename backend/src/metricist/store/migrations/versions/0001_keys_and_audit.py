"""API keys and audit records.

Revision ID: 0001
Revises:
"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "api_keys",
        sa.Column("id", sa.String(32), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column("prefix", sa.String(16), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("principal_id", sa.String(128), nullable=False),
        sa.Column("on_behalf_of", sa.String(128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("kind IN ('human', 'agent')", name="ck_api_keys_kind"),
        sa.CheckConstraint(
            "(kind = 'agent' AND on_behalf_of IS NOT NULL)"
            " OR (kind = 'human' AND on_behalf_of IS NULL)",
            name="ck_api_keys_delegation",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_api_keys"),
        sa.UniqueConstraint("key_hash", name="uq_api_keys_key_hash"),
    )
    op.create_table(
        "audit_records",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("principal_id", sa.String(128), nullable=False),
        sa.Column("principal_kind", sa.String(10), nullable=False),
        sa.Column("on_behalf_of", sa.String(128), nullable=True),
        sa.Column("entry_point", sa.String(20), nullable=False),
        sa.Column("plan", sa.Text(), nullable=True),
        sa.Column("definitions", sa.Text(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("duration_ms", sa.Float(), nullable=False),
        sa.CheckConstraint(
            "status IN ('ok', 'rejected', 'error')", name="ck_audit_records_status"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_audit_records"),
    )
    op.create_index("ix_audit_records_at", "audit_records", ["at"])
    op.create_index("ix_audit_records_principal_id", "audit_records", ["principal_id"])


def downgrade() -> None:
    op.drop_table("audit_records")
    op.drop_table("api_keys")
