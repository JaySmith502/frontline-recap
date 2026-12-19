"""Tenant isolation is a database fact (docs/ARCHITECTURE.md section 1)."""

from datetime import date
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from recap import tenancy
from recap.db import engine, tenant_scope
from recap.models import Base, Call, Capture, Entity, OpenItem, Person, WebhookEvent

VIEWS = ("v_open_items", "v_entity_candidates")


def _seed_roster(tid: UUID, phone: str) -> None:
    with tenant_scope(tid) as db:
        db.execute(insert(Person).values(name="Dana Whitfield", phone_e164=phone, role="driver"))
        db.execute(insert(Entity).values(kind="stop", name="Copper Run Distillery"))


def test_every_table_forces_row_level_security() -> None:
    with engine().connect() as conn:
        flags = dict(
            conn.execute(
                text("select relname, relrowsecurity and relforcerowsecurity from pg_class")
            ).all()
        )
    missing = [t for t in Base.metadata.tables if not flags.get(t)]
    assert missing == []


def test_tenant_a_sees_none_of_tenant_bs_rows(two_tenants: tuple[UUID, UUID]) -> None:
    a, b = two_tenants
    _seed_roster(a, "+15025550101")
    _seed_roster(b, "+15025550101")
    with tenant_scope(a, read_only=True) as db:
        for table in Base.metadata.sorted_tables:
            seen = set(db.scalars(select(table.c.tenant_id)).all())
            assert seen <= {a}, table.name
        for view in VIEWS:
            seen = set(db.scalars(text(f"select tenant_id from {view}")).all())  # noqa: S608
            assert seen <= {a}, view
        assert len(db.scalars(select(Person.id)).all()) == 1


def test_a_session_outside_any_scope_sees_nothing_and_cannot_insert() -> None:
    tenancy.seed()  # make sure there is data to not see
    with Session(engine()) as db:
        for table in Base.metadata.sorted_tables:
            assert db.execute(select(table)).first() is None, table.name
        with pytest.raises(DBAPIError):
            db.execute(insert(Person).values(name="X", phone_e164="+15025550199", role="driver"))


def test_writing_another_tenants_id_is_rejected(two_tenants: tuple[UUID, UUID]) -> None:
    a, b = two_tenants
    with pytest.raises(DBAPIError, match="row-level security"), tenant_scope(a) as db:
        db.execute(
            insert(Person).values(tenant_id=b, name="X", phone_e164="+15025550199", role="driver")
        )


def test_read_only_scope_cannot_write(two_tenants: tuple[UUID, UUID]) -> None:
    a, _ = two_tenants
    with pytest.raises(DBAPIError, match="read-only"), tenant_scope(a, read_only=True) as db:
        db.execute(insert(Entity).values(kind="stop", name="Copper Run Distillery"))


def _call(db: Session, **values: object) -> UUID:
    return db.execute(
        insert(Call).values(retell_call_id=f"call_{uuid4().hex}", **values).returning(Call.id)
    ).scalar_one()


def test_call_raw_columns_fill_once(two_tenants: tuple[UUID, UUID]) -> None:
    a, _ = two_tenants
    with tenant_scope(a) as db:
        cid = _call(db, duration_ms=1000)
        db.execute(update(Call).where(Call.id == cid).values(transcript="filled", status="done"))
    with pytest.raises(DBAPIError, match="calls.transcript is write-once"), tenant_scope(a) as db:
        db.execute(update(Call).where(Call.id == cid).values(transcript="changed"))


def test_webhook_events_reject_update_and_delete(two_tenants: tuple[UUID, UUID]) -> None:
    a, _ = two_tenants
    with Session(engine()) as db:  # never committed: immutable rows would outlive the test
        db.execute(text("select set_config('app.tenant_id', :t, true)"), {"t": str(a)})
        db.execute(
            insert(WebhookEvent).values(
                event="call_ended", call_id=f"call_{uuid4().hex}", payload={}
            )
        )
        for statement in (
            "update webhook_events set payload = '{}'::jsonb",
            "delete from webhook_events",
        ):
            with pytest.raises(DBAPIError, match="immutable"), db.begin_nested():
                db.execute(text(statement))


def test_open_item_closes_when_a_current_capture_lists_it(
    two_tenants: tuple[UUID, UUID],
) -> None:
    a, _ = two_tenants
    day = date(2026, 12, 17)
    capture = {
        "report_date": day,
        "recap_md": "",
        "schema_version": "1.0",
        "extraction_version": 1,
        "is_current": True,
    }
    with tenant_scope(a) as db:
        cid = _call(db)
        opener = db.execute(
            insert(Capture).values(call_id=cid, record={}, **capture).returning(Capture.id)
        ).scalar_one()
        item = db.execute(
            insert(OpenItem)
            .values(text="Sprinter 2 brake light", opened_on=day, opened_by_capture_id=opener)
            .returning(OpenItem.id)
        ).scalar_one()
        assert db.scalars(text("select id from v_open_items")).all() == [item]

        cid2 = _call(db)
        closed = {"open_items": {"opened": [], "closed": [str(item)]}}
        db.execute(insert(Capture).values(call_id=cid2, record=closed, **capture))
        assert db.scalars(text("select id from v_open_items")).all() == []
