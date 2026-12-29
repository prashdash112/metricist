"""Alembic environment. The caller passes an open connection; see store.db."""

from alembic import context

from metricist.store.tables import metadata

connection = context.config.attributes["connection"]
context.configure(
    connection=connection,
    target_metadata=metadata,
    # SQLite can't alter tables in place; batch mode copies them instead.
    render_as_batch=True,
)
with context.begin_transaction():
    context.run_migrations()
