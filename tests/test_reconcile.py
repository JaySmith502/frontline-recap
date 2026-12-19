"""Nightly reconcile (M5): the pure scheduler, and reconcile against a fake Retell client."""

import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from recap import queue, retell, tenancy, worker
from recap.db import tenant_scope
from recap.models import Call, QueueJob, WebhookEvent
from tests.test_webhooks import Wired, client, fixture, post, tenant  # noqa: F401

LOUISVILLE = "America/Kentucky/Louisville"


def keys_by_minute(tz: str, start: datetime, hours: int) -> dict[str, datetime]:
    """Every minute in the span, run through `due`; the first offer time per dedupe key."""
    t = tenancy.Active(id=uuid4(), timezone=tz, agent_id="agent_x")
    first: dict[str, datetime] = {}
    for m in range(hours * 60):
        now = start + timedelta(minutes=m)
        for task in worker.due(now, t):
            if isinstance(task, queue.Reconcile):
                first.setdefault(task.dedupe_key, now)
    return first


@pytest.mark.parametrize(
    ("label", "day"),
    [("fall back", date(2026, 11, 1)), ("spring forward", date(2027, 3, 14))],
)
def test_due_offers_one_reconcile_per_local_date_across_dst(label: str, day: date) -> None:
    zone = ZoneInfo(LOUISVILLE)
    start = datetime(day.year, day.month, day.day, tzinfo=zone) - timedelta(days=1)
    first = keys_by_minute(LOUISVILLE, start.astimezone(UTC), 72)
    days = [day - timedelta(days=1), day, day + timedelta(days=1)]
    assert sorted(first) == [f"reconcile:{d}" for d in days], label
    for key, when in first.items():  # first offered at 03:00 local, on that local date
        local = when.astimezone(zone)
        assert (local.hour, local.minute) == (3, 0), (label, key)
        assert key == f"reconcile:{local.date()}"


def test_due_offers_reconcile_at_three_with_an_agent_and_summary_at_four() -> None:
    no_agent = tenancy.Active(id=uuid4(), timezone=LOUISVILLE, agent_id=None)
    assert worker.due(datetime(2026, 12, 18, 12, tzinfo=UTC), no_agent) == [
        queue.Summary(for_date=date(2026, 12, 17))
    ]
    t = tenancy.Active(id=uuid4(), timezone=LOUISVILLE, agent_id="agent_x")
    assert worker.due(datetime(2026, 12, 18, 7, 59, tzinfo=UTC), t) == []  # 02:59 local
    assert worker.due(datetime(2026, 12, 18, 8, 0, tzinfo=UTC), t) == [
        queue.Reconcile(for_date=date(2026, 12, 18))
    ]
    assert worker.due(datetime(2026, 12, 18, 9, 0, tzinfo=UTC), t) == [  # 04:00 local
        queue.Reconcile(for_date=date(2026, 12, 18)),
        queue.Summary(for_date=date(2026, 12, 17)),
    ]


def test_tick_queues_reconcile_once_per_tenant(tenant: Wired) -> None:  # noqa: F811
    now = datetime(2026, 12, 18, 9, tzinfo=UTC)  # 04:00 in Louisville
    worker.tick(now)
    worker.tick(now + timedelta(minutes=1))
    with tenant_scope(tenant.tid) as db:
        keys = db.scalars(select(QueueJob.dedupe_key).where(QueueJob.kind == "reconcile")).all()
    assert keys == ["reconcile:2026-12-18"]


@dataclass
class FakeRetell:
    """`call.list` (two pages) and `call.retrieve` over a dict of call objects."""

    calls: dict[str, dict[str, Any]]
    retrieved: list[str] = field(default_factory=list)
    criteria: list[Any] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.call = SimpleNamespace(list=self._list, retrieve=self._retrieve)

    def _list(self, filter_criteria: Any, pagination_key: Any = None, **_: Any) -> Any:
        self.criteria.append(filter_criteria)
        ids = list(self.calls)
        page, more = (ids[2:], False) if pagination_key == "p2" else (ids[:2], len(ids) > 2)
        items = [SimpleNamespace(call_id=i) for i in page]
        return SimpleNamespace(items=items, has_more=more, pagination_key="p2" if more else None)

    def _retrieve(self, call_id: str) -> Any:
        self.retrieved.append(call_id)
        return SimpleNamespace(to_dict=lambda: self.calls[call_id])


def wire(w: Wired, call_id: str, **over: Any) -> dict[str, Any]:
    call = json.loads(fixture("call_analyzed.json", w, call_id))["call"]
    return {**call, **over}


def extract_jobs(w: Wired) -> list[str]:
    with tenant_scope(w.tid) as db:
        return list(db.scalars(select(QueueJob.dedupe_key).where(QueueJob.kind == "extract")).all())


def test_reconcile_backfills_missing_calls_once(
    client: TestClient,  # noqa: F811
    tenant: Wired,  # noqa: F811
) -> None:
    stored, ended_only, missing, pending = (f"call_{uuid4().hex}" for _ in range(4))
    post(client, "/retell/events", fixture("call_analyzed.json", tenant, stored))
    post(client, "/retell/events", fixture("call_ended.json", tenant, ended_only))
    fake = FakeRetell(
        {
            stored: wire(tenant, stored),
            ended_only: wire(tenant, ended_only),
            missing: wire(tenant, missing),
            pending: wire(tenant, pending, call_analysis=None),  # analysis not ready
        }
    )
    rc = cast(retell.Retell, fake)
    task = queue.Reconcile(for_date=date(2026, 12, 18))

    worker.reconcile(tenant.tid, task, rc)
    assert fake.criteria[0]["agent"] == [{"agent_id": tenant.agent_id}]
    assert len(fake.criteria) == 2  # followed the second page
    assert fake.retrieved == [ended_only, missing, pending]
    with tenant_scope(tenant.tid) as db:
        ids = set(db.scalars(select(Call.retell_call_id)))
        analyzed = db.scalars(
            select(WebhookEvent.call_id).where(WebhookEvent.event == "call_analyzed")
        ).all()
        backfilled = db.scalars(
            select(Call.transcript_object).where(Call.retell_call_id == missing)
        ).one()
    assert ids == {stored, ended_only, missing}
    assert sorted(analyzed) == sorted([stored, ended_only, missing])
    assert backfilled  # the transcript came from Get Call
    first = extract_jobs(tenant)
    assert len(first) == 3  # one extraction each: stored (webhook), ended_only, missing

    fake.retrieved.clear()
    worker.reconcile(tenant.tid, task, rc)  # a second run for the same date
    assert fake.retrieved == [pending]  # only the one still waiting on analysis
    assert extract_jobs(tenant) == first


def test_reconcile_is_the_handler_for_its_task() -> None:
    assert worker.HANDLERS[queue.Reconcile] is worker.reconcile
