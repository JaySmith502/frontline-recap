"""The Postgres-backed job queue (docs/ARCHITECTURE.md section 3).

Each Task derives a permanent `dedupe_key`, unique per tenant, so enqueueing the same work
twice is a no-op: one extraction per call and version, one alert per call, one reconcile and
one summary per tenant-local date. `run_after` doubles as the lease: `claim` pushes it 10
minutes out, so a dead worker's job comes back on its own.

One of only two modules allowed to use `system_scope` (claim crosses tenants).
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert

from recap.db import TenantDb, system_scope, tenant_scope
from recap.models import QueueJob

MAX_ATTEMPTS = 5


class _Task(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Extract(_Task):
    kind: Literal["extract"] = "extract"
    call_id: UUID  # calls.id
    version: int = Field(default=1, ge=1)  # per-call counter (decision 4)

    @property
    def dedupe_key(self) -> str:
        return f"extract:{self.call_id}:v{self.version}"


class Alert(_Task):
    kind: Literal["alert"] = "alert"
    call_id: UUID

    @property
    def dedupe_key(self) -> str:
        return f"alert:{self.call_id}"


class Reconcile(_Task):
    kind: Literal["reconcile"] = "reconcile"
    for_date: date

    @property
    def dedupe_key(self) -> str:
        return f"reconcile:{self.for_date}"


class Summary(_Task):
    kind: Literal["summary"] = "summary"
    for_date: date  # the tenant-local day being summarized

    @property
    def dedupe_key(self) -> str:
        return f"summary:{self.for_date}"


Task = Extract | Alert | Reconcile | Summary
_TASK: TypeAdapter[Task] = TypeAdapter(Annotated[Task, Field(discriminator="kind")])


@dataclass(frozen=True)
class Claimed:
    id: UUID
    tenant_id: UUID
    task: Task
    attempts: int


def enqueue(db: TenantDb, task: Task) -> bool:
    """False if a job with this dedupe key already exists for the tenant, in any state."""
    stmt = (
        insert(QueueJob)
        .values(kind=task.kind, payload=task.model_dump(mode="json"), dedupe_key=task.dedupe_key)
        .on_conflict_do_nothing(index_elements=[QueueJob.tenant_id, QueueJob.dedupe_key])
        .returning(QueueJob.id)
    )
    return db.execute(stmt).first() is not None


# Alerts first, then oldest due. A `running` job whose lease ran out is due again.
_CLAIM = text("""
    UPDATE queue_jobs SET status = 'running', attempts = attempts + 1,
                          run_after = now() + interval '10 minutes'
    WHERE id = (
        SELECT id FROM queue_jobs
        WHERE status IN ('pending', 'running') AND run_after <= now() AND attempts < :max
        ORDER BY kind = 'alert' DESC, run_after
        LIMIT 1
        FOR UPDATE SKIP LOCKED
    )
    RETURNING id, tenant_id, payload, attempts
""")


def claim() -> Claimed | None:
    with system_scope() as db:
        row = db.execute(_CLAIM, {"max": MAX_ATTEMPTS}).first()
    if row is None:
        return None
    return Claimed(row.id, row.tenant_id, _TASK.validate_python(row.payload), row.attempts)


def complete(job: Claimed) -> None:
    with tenant_scope(job.tenant_id) as db:
        db.execute(text("UPDATE queue_jobs SET status = 'done' WHERE id = :id"), {"id": job.id})


def fail(job: Claimed, exc: BaseException) -> None:
    """Back off 1, 2, 4, 8 minutes; after MAX_ATTEMPTS the job stays `failed`.

    Stores the exception type only: messages can carry row values (names, phone numbers).
    """
    with tenant_scope(job.tenant_id) as db:
        db.execute(
            text("""
                UPDATE queue_jobs
                SET status = CASE WHEN attempts >= :max THEN 'failed' ELSE 'pending' END,
                    run_after = now() + interval '1 minute' * power(2, attempts - 1),
                    last_error = :error
                WHERE id = :id
            """),
            {"id": job.id, "max": MAX_ATTEMPTS, "error": type(exc).__name__},
        )


@dataclass(frozen=True)
class Failed:
    id: UUID
    tenant_key: str
    kind: str
    dedupe_key: str
    attempts: int
    last_error: str | None
    created_at: datetime


def failed(tenant_key: str | None = None) -> list[Failed]:
    """Jobs that used up MAX_ATTEMPTS, oldest first; every tenant's unless one is named."""
    with system_scope() as db:
        rows = db.execute(
            text("""
                SELECT j.id, t.key AS tenant_key, j.kind, j.dedupe_key, j.attempts,
                       j.last_error, j.created_at
                FROM queue_jobs j JOIN tenants t ON t.id = j.tenant_id
                WHERE j.status = 'failed' AND (CAST(:key AS text) IS NULL OR t.key = :key)
                ORDER BY j.created_at
            """),
            {"key": tenant_key},
        ).all()
    return [Failed(*r) for r in rows]
