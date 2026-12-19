"""M7: a second profile runs in the same stack with no code of its own. A construction tenant
extracts, alerts and exports from profile data alone, and neither tenant's export holds the
other's data."""

import json
from collections.abc import Iterator
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from recap import extract, profile, queue, roster, tenancy
from recap.db import tenant_scope
from recap.extract import ModelOutput
from recap.models import Call, QueueJob, Tenant
from tests.test_export import everything, extracted, lines, retell_id
from tests.test_extract import FIXTURES, model_returns
from tests.test_webhooks import Wired, client, fixture, post, tenant  # noqa: F401

CONSTRUCTION = profile.load("construction_eod")


@pytest.fixture
def builder() -> Iterator[Wired]:
    """A construction_eod tenant with the demo seed's foremen and entities."""
    demo = CONSTRUCTION.demo_seed
    assert demo is not None
    tid = tenancy.create(
        profile_key=CONSTRUCTION.key,
        name="Example Test Builders",
        key=f"test-builders-{uuid4().hex[:8]}",
        timezone=demo.tenant.timezone,
    )
    w = Wired(tid)
    with tenant_scope(tid) as db:
        db.execute(update(Tenant).values(retell_agent_id=w.agent_id, phone_numbers=[w.number]))
        roster.upsert_people(db, demo.people)
        roster.upsert_entities(db, demo.entities)
    yield w
    tenancy.offboard(tid)


def builder_call(client: TestClient, w: Wired, monkeypatch: pytest.MonkeyPatch) -> str:  # noqa: F811
    call_id = f"call_{uuid4().hex}"
    raw = fixture("call_analyzed_construction.json", w, call_id)
    assert post(client, "/retell/events", raw).status_code == 204
    with tenant_scope(w.tid) as db:
        row = db.scalars(select(Call.id).where(Call.retell_call_id == call_id)).one()
    out = json.loads((FIXTURES / "model_output_construction_01.json").read_text())
    model_returns(monkeypatch, ModelOutput.model_validate(out))
    extract.run(w.tid, queue.Extract(call_id=row))
    return call_id


def alert_jobs(tid: UUID) -> int:
    with tenant_scope(tid) as db:
        return db.scalar(select(func.count()).where(QueueJob.kind == "alert")) or 0


def test_construction_call_extracts_alerts_and_exports_from_profile_data(
    client: TestClient,  # noqa: F811
    builder: Wired,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_id = builder_call(client, builder, monkeypatch)
    (line,) = lines(builder.tid)
    assert line["call_id"] == call_id
    assert line["caller"] == {"first_name": "Ana", "role": "foreman"}
    record = line["record"]
    assert record["profile"] == "construction_eod@1"
    subtypes = {e["subtype"] for e in record["events"]}
    assert {"inspection_passed", "material_short", "breakdown", "injury"} <= subtypes
    assert alert_jobs(builder.tid) == 1  # safety/injury alerts by the profile's rule
    out = everything(builder.tid).lower()
    assert "last" not in out  # the off-the-record remark about the laborer
    assert "pinecrest concrete" in out  # an unknown name stays a candidate
    assert {i["subject"]["name"] for i in lines(builder.tid, "open_items")} == {
        "Skid Steer 3",
        "Quarry Lane Lumber",
    }


def test_limo_and_construction_exports_never_hold_each_others_data(
    client: TestClient,  # noqa: F811
    tenant: Wired,  # noqa: F811
    builder: Wired,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    b_call = builder_call(client, builder, monkeypatch)
    assert everything(tenant.tid) == ""  # nothing of the builder's shows in an idle tenant
    a_call = retell_id(tenant.tid, extracted(client, tenant, monkeypatch))
    limo, builders = everything(tenant.tid), everything(builder.tid)
    assert b_call not in limo and "quarry lane" not in limo.lower()
    assert a_call not in builders and "copper run" not in builders.lower()
    assert [line["call_id"] for line in lines(tenant.tid)] == [a_call]
    assert [line["call_id"] for line in lines(builder.tid)] == [b_call]
