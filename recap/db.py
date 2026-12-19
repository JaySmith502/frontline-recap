"""The database boundary (docs/ARCHITECTURE.md section 1).

Tenant isolation is Postgres row-level security keyed on the transaction-local setting
`app.tenant_id`. `tenant_scope` is the only way domain code gets a session. A session opened
any other way sees zero rows and cannot insert. `system_scope` crosses tenants and is allowed
only in tenancy.py and queue.py (tests/test_architecture.py).

RLS is silently skipped for superusers and BYPASSRLS roles, so api and worker refuse to start
as either.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import NewType
from uuid import UUID

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session

from recap import log
from recap.settings import get_settings

TenantDb = NewType("TenantDb", Session)
SystemDb = NewType("SystemDb", Session)

_POLICY = "tenant_id = app_tenant_id() OR current_setting('app.scope', true) = 'system'"


@lru_cache
def engine() -> Engine:
    return create_engine(get_settings().database_url, pool_pre_ping=True)


def ping() -> bool:
    try:
        with engine().connect() as conn:
            conn.execute(text("select 1"))
        return True
    except Exception:
        return False


class UnsafeDatabaseRole(RuntimeError):
    pass


def assert_rls_effective() -> None:
    with engine().connect() as conn:
        row = conn.execute(
            text("select rolsuper, rolbypassrls from pg_roles where rolname = current_user")
        ).one()
    if row.rolsuper or row.rolbypassrls:
        raise UnsafeDatabaseRole(
            "DATABASE_URL connects as a superuser or BYPASSRLS role; row-level security "
            "would not apply. Connect as the plain app role (see docker/initdb.sh)."
        )


@contextmanager
def tenant_scope(tid: UUID, read_only: bool = False) -> Iterator[TenantDb]:
    """One transaction that sees and writes only tenant `tid`. Commits on clean exit."""
    with Session(engine()) as session, session.begin(), log.bound(tenant_id=tid):
        if read_only:
            session.execute(text("SET TRANSACTION READ ONLY"))
        session.execute(text("select set_config('app.tenant_id', :t, true)"), {"t": str(tid)})
        yield TenantDb(session)


@contextmanager
def system_scope() -> Iterator[SystemDb]:
    """One transaction that sees every tenant. Only tenancy.py and queue.py may use it."""
    with Session(engine()) as session, session.begin():
        session.execute(text("select set_config('app.scope', 'system', true)"))
        yield SystemDb(session)


def tenant_rls_ddl(table: str) -> tuple[str, ...]:
    """The statements every migration runs after creating a table. FORCE covers the owner."""
    return (
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
        f"CREATE POLICY tenant_isolation ON {table} USING ({_POLICY}) WITH CHECK ({_POLICY})",
    )
