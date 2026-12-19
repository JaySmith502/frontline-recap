"""The queue: dedupe, lease, backoff, and HANDLERS covering every Task member.

`make test` stops the worker container while tests run, so claim() here does not race it.
"""

from datetime import UTC, date, datetime, timedelta
from typing import get_args
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from recap import queue, worker
from recap.db import tenant_scope
from recap.models import QueueJob


def test_each_task_derives_its_dedupe_key() -> None:
    cid = uuid4()
    day = date(2026, 12, 17)
    assert queue.Extract(call_id=cid, version=2).dedupe_key == f"extract:{cid}:v2"
    assert queue.Alert(call_id=cid).dedupe_key == f"alert:{cid}"
    assert queue.Reconcile(for_date=day).dedupe_key == "reconcile:2026-12-17"
    assert queue.Summary(for_date=day).dedupe_key == "summary:2026-12-17"


def test_enqueue_is_idempotent_per_tenant(two_tenants: tuple[UUID, UUID]) -> None:
    a, b = two_tenants
    task = queue.Reconcile(for_date=date(2026, 12, 17))
    with tenant_scope(a) as db:
        assert queue.enqueue(db, task)
        assert not queue.enqueue(db, task)
    with tenant_scope(b) as db:
        assert queue.enqueue(db, task)  # the key is unique per tenant, not globally


def _claim_ours(tid: UUID) -> queue.Claimed:
    """An alert due since forever sorts ahead of anything else that is due."""
    task = queue.Alert(call_id=uuid4())
    with tenant_scope(tid) as db:
        queue.enqueue(db, task)
        db.execute(text("UPDATE queue_jobs SET run_after = '-infinity'"))
    job = queue.claim()
    assert job is not None
    assert (job.tenant_id, job.task) == (tid, task)
    return job


def _row(tid: UUID, job: queue.Claimed) -> QueueJob:
    with tenant_scope(tid) as db:
        row = db.execute(select(QueueJob).where(QueueJob.id == job.id)).scalar_one()
        db.expunge(row)
        return row


def test_claim_leases_and_complete_finishes(two_tenants: tuple[UUID, UUID]) -> None:
    a, _ = two_tenants
    job = _claim_ours(a)
    row = _row(a, job)
    assert (row.status, row.attempts) == ("running", 1)
    lease = row.run_after - datetime.now(UTC)
    assert timedelta(minutes=9) < lease <= timedelta(minutes=10)
    queue.complete(job)
    assert _row(a, job).status == "done"


def test_fail_backs_off_stores_type_only_and_gives_up(two_tenants: tuple[UUID, UUID]) -> None:
    a, _ = two_tenants
    job = _claim_ours(a)
    queue.fail(job, ValueError("Dana Whitfield +15025550101"))
    row = _row(a, job)
    assert (row.status, row.last_error) == ("pending", "ValueError")
    assert timedelta(seconds=50) < row.run_after - datetime.now(UTC) <= timedelta(minutes=1)

    with tenant_scope(a) as db:
        db.execute(text("UPDATE queue_jobs SET attempts = :n"), {"n": queue.MAX_ATTEMPTS})
    queue.fail(job, RuntimeError())
    assert _row(a, job).status == "failed"


def test_every_task_has_a_handler() -> None:
    assert set(worker.HANDLERS) == set(get_args(queue.Task))
    worker.check_handlers()


def test_worker_refuses_to_start_without_a_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(worker.HANDLERS, queue.Alert)
    with pytest.raises(worker.MissingHandler, match="Alert"):
        worker.check_handlers()
