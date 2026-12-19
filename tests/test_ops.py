"""M7 operations: `recap queue failed`, the daily summary line, offboarding a tenant, and the
pinned profile export."""

import json
from datetime import date
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update
from typer.testing import CliRunner

from recap import log, queue, tenancy, worker
from recap.cli import app
from recap.db import system_scope, tenant_scope
from recap.models import Base, Capture, Tenant
from tests.test_export import extracted
from tests.test_webhooks import Wired, client, tenant  # noqa: F401


def key_of(tid: UUID) -> str:
    with tenant_scope(tid) as db:
        return db.scalars(select(Tenant.key)).one()


def test_a_failed_job_shows_in_queue_failed(two_tenants: tuple[UUID, UUID]) -> None:
    a, b = two_tenants
    with tenant_scope(a) as db:
        queue.enqueue(db, queue.Reconcile(for_date=date(2026, 12, 17)))
        db.execute(text("UPDATE queue_jobs SET run_after = '-infinity'"))
    job = queue.claim()
    assert job is not None and job.tenant_id == a
    with tenant_scope(a) as db:
        db.execute(text("UPDATE queue_jobs SET attempts = :n"), {"n": queue.MAX_ATTEMPTS})
    queue.fail(job, RuntimeError("Dana Whitfield +15025550101"))

    (failed,) = queue.failed(key_of(a))
    assert (failed.id, failed.dedupe_key, failed.last_error) == (
        job.id,
        "reconcile:2026-12-17",
        "RuntimeError",
    )
    assert queue.failed(key_of(b)) == []
    assert job.id in {f.id for f in queue.failed()}  # every tenant's, by default
    result = CliRunner().invoke(app, ["queue", "failed", "--tenant", key_of(a)])
    assert result.exit_code == 0, result.output
    assert "reconcile:2026-12-17" in result.stdout and "RuntimeError" in result.stdout
    assert "Dana" not in result.output


def test_daily_summary_logs_counts_only(
    client: TestClient,  # noqa: F811
    tenant: Wired,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extracted(client, tenant, monkeypatch)
    with tenant_scope(tenant.tid) as db:
        day = db.scalars(select(Capture.report_date)).one()
    logged: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(log, "info", lambda event, **fields: logged.append((event, fields)))
    counts = worker.summarize(tenant.tid, queue.Summary(for_date=day))
    assert counts == {
        "calls": 1,
        "captures": 1,
        "events": 6,  # the off-the-record event is dropped
        "alerts": 0,
        "open_items": 1,
        "failed_jobs": 0,
    }
    assert logged == [("tenant.daily_summary", {"for_date": day, **counts})]


def test_offboard_deletes_every_row_the_tenant_owns_and_nothing_else(
    client: TestClient,  # noqa: F811
    tenant: Wired,  # noqa: F811
    two_tenants: tuple[UUID, UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extracted(client, tenant, monkeypatch)
    other = Wired(two_tenants[1])
    with tenant_scope(other.tid) as db:
        db.execute(
            update(Tenant).values(retell_agent_id=other.agent_id, phone_numbers=[other.number])
        )
    extracted(client, other, monkeypatch)
    key = key_of(tenant.tid)
    refused = CliRunner().invoke(app, ["tenant", "offboard", "--tenant", key, "--confirm", "x"])
    assert refused.exit_code != 0
    result = CliRunner().invoke(app, ["tenant", "offboard", "--tenant", key, "--confirm", key])
    assert result.exit_code == 0, result.output
    assert tenancy.by_key(key) is None

    def rows(tid: UUID) -> int:
        with system_scope() as db:
            return sum(
                db.scalar(select(func.count()).where(t.c.tenant_id == tid)) or 0
                for t in Base.metadata.sorted_tables
            )

    assert rows(tenant.tid) == 0
    assert rows(other.tid) > 0
    with system_scope() as db:  # the raw tables are immutable again
        triggers = db.execute(
            text("""
                SELECT count(*) FROM pg_trigger
                WHERE NOT tgisinternal AND tgenabled = 'D'
                  AND tgrelid::regclass::text IN ('calls', 'webhook_events')
            """)
        ).scalar()
    assert triggers == 0


def test_export_profile_prints_the_pinned_snapshot(tenant: Wired) -> None:  # noqa: F811
    result = CliRunner().invoke(app, ["export", "--tenant", key_of(tenant.tid), "--profile"])
    assert result.exit_code == 0, result.output
    (line,) = result.stdout.splitlines()
    pinned = json.loads(line)
    assert pinned["key"] == "limo_tours" and "demo_seed" not in pinned
    assert pinned["digest"]["sections"][0] == "needs_decision"
