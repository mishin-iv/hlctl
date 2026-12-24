"""Alembic environment. `hlctl.api.db.migrate` passes an open connection."""

from alembic import context

from hlctl.api.db import Base

context.configure(
    connection=context.config.attributes["connection"],
    target_metadata=Base.metadata,
    render_as_batch=True,
)
with context.begin_transaction():
    context.run_migrations()
