"""Alembic environment. Migrations run as the app role, which owns the tables.

Every create_table must also apply db.tenant_rls_ddl() (docs/ARCHITECTURE.md section 1).
"""

from alembic import context

from recap.db import engine
from recap.models import Base

target_metadata = Base.metadata


def run_migrations_online() -> None:
    with engine().connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    raise SystemExit("offline migrations are not supported")
run_migrations_online()
