"""Table definitions. Migrations create them; nothing else does."""

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    Float,
    Index,
    MetaData,
    String,
    Table,
    Text,
)

metadata = MetaData(
    naming_convention={
        "ix": "ix_%(table_name)s_%(column_0_name)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "pk": "pk_%(table_name)s",
    }
)

api_keys = Table(
    "api_keys",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("name", String(100), nullable=False),
    # SHA-256 of the whole key. Keys are long random strings, so a fast hash
    # is enough; the key itself is never stored.
    Column("key_hash", String(64), nullable=False, unique=True),
    # The first characters of the key, so people can tell keys apart.
    Column("prefix", String(16), nullable=False),
    Column("kind", String(10), nullable=False),
    Column("principal_id", String(128), nullable=False),
    Column("on_behalf_of", String(128)),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("revoked_at", DateTime(timezone=True)),
    CheckConstraint("kind IN ('human', 'agent')", name="kind"),
    CheckConstraint(
        "(kind = 'agent' AND on_behalf_of IS NOT NULL)"
        " OR (kind = 'human' AND on_behalf_of IS NULL)",
        name="delegation",
    ),
)

audit_records = Table(
    "audit_records",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("principal_id", String(128), nullable=False),
    Column("principal_kind", String(10), nullable=False),
    Column("on_behalf_of", String(128)),
    Column("entry_point", String(20), nullable=False),
    # JSON text: the plan and definition refs as validated models dump them.
    Column("plan", Text),
    Column("definitions", Text, nullable=False),
    Column("status", String(10), nullable=False),
    Column("reason", String(500)),
    Column("duration_ms", Float, nullable=False),
    CheckConstraint("status IN ('ok', 'rejected', 'error')", name="status"),
    Index(None, "at"),
    Index(None, "principal_id"),
)
