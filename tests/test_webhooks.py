"""The Retell webhooks end to end through FastAPI, against the compose database."""

import json
import statistics
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from random import randint
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import OperationalError

from recap import calls, retell
from recap.api import create_app, verified_body
from recap.db import tenant_scope
from recap.models import Call, Job, Person, QueueJob, Tenant, WebhookEvent
from recap.settings import get_settings

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
KEY = "key_test_webhook_only"
DANA = "+15025550101"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """An app that checks signatures against KEY, whatever the local .env says."""
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("RETELL_API_KEY", KEY)
    monkeypatch.setenv("DEV_SKIP_SIGNATURE", "0")
    get_settings.cache_clear()
    with TestClient(create_app()) as c:
        yield c
    get_settings.cache_clear()


class Wired:
    def __init__(self, tid: UUID) -> None:
        self.tid = tid
        self.agent_id = f"agent_{uuid4().hex}"
        self.number = f"+1555{randint(1000000, 9999999)}"  # noqa: S311  # not crypto


@pytest.fixture
def tenant(two_tenants: tuple[UUID, UUID]) -> Wired:
    """Tenant A with a Retell agent, a phone number, and Dana on the roster."""
    w = Wired(two_tenants[0])
    with tenant_scope(w.tid) as db:
        db.execute(update(Tenant).values(retell_agent_id=w.agent_id, phone_numbers=[w.number]))
        db.execute(insert(Person).values(name="Dana Whitfield", phone_e164=DANA, role="driver"))
    return w


def fixture(name: str, w: Wired, call_id: str, **call: Any) -> bytes:
    body = json.loads((FIXTURES / name).read_text())
    inner = body["call_inbound"] if name == "call_inbound.json" else body["call"]
    inner.update({"call_id": call_id, "agent_id": w.agent_id, "to_number": w.number, **call})
    return json.dumps(body).encode()


def post(client: TestClient, route: str, raw: bytes, signature: str | None = "sign") -> Any:
    headers = {"Content-Type": "application/json"}
    if signature == "sign":
        headers["X-Retell-Signature"] = retell.sign(raw, KEY)
    elif signature is not None:
        headers["X-Retell-Signature"] = signature
    return client.post(route, content=raw, headers=headers)


def jobs(tid: UUID) -> list[tuple[str, str]]:
    with tenant_scope(tid) as db:
        return [
            (kind, status) for kind, status in db.execute(select(QueueJob.kind, QueueJob.status))
        ]


def test_every_retell_route_depends_on_the_signature_check() -> None:
    routes = [r for r in create_app().routes if isinstance(r, APIRoute)]
    retell_routes = [r for r in routes if r.path.startswith("/retell")]
    assert {r.path for r in retell_routes} == {"/retell/events", "/retell/inbound"}
    for r in retell_routes:
        assert verified_body in {d.call for d in r.dependant.dependencies}, r.path


@pytest.mark.parametrize("route", ["/retell/events", "/retell/inbound"])
def test_missing_signature_is_401(client: TestClient, tenant: Wired, route: str) -> None:
    raw = fixture("call_analyzed.json", tenant, f"call_{uuid4().hex}")
    assert post(client, route, raw, signature=None).status_code == 401


@pytest.mark.parametrize("route", ["/retell/events", "/retell/inbound"])
def test_bad_signature_is_401(client: TestClient, tenant: Wired, route: str) -> None:
    raw = fixture("call_analyzed.json", tenant, f"call_{uuid4().hex}")
    other_key = retell.sign(raw, "some_other_key")
    assert post(client, route, raw, signature=other_key).status_code == 401
    tampered = raw.replace(b"user_hangup", b"agent_hangup")
    assert post(client, route, tampered, signature=retell.sign(raw, KEY)).status_code == 401


def test_call_events_store_one_call_and_queue_one_extract(
    client: TestClient, tenant: Wired
) -> None:
    call_id = f"call_{uuid4().hex}"
    ended = fixture("call_ended.json", tenant, call_id)
    analyzed = fixture("call_analyzed.json", tenant, call_id)
    for raw in (ended, analyzed, analyzed, ended):  # Retell retries: each kind handled once
        assert post(client, "/retell/events", raw).status_code == 204

    with tenant_scope(tenant.tid) as db:
        events = db.scalar(select(func.count()).where(WebhookEvent.call_id == call_id))
        person_id, analysis, utterances = db.execute(
            select(Call.person_id, Call.retell_analysis, Call.transcript_object).where(
                Call.retell_call_id == call_id
            )
        ).one()
        dana = db.scalar(select(Person.id).where(Person.phone_e164 == DANA))
    assert events == 2
    assert person_id == dana
    assert analysis is not None  # filled by call_analyzed after call_ended
    assert isinstance(utterances, list)
    assert utterances[0]["words"][0]["start"] == 0.4  # Retell's seconds, as sent
    assert jobs(tenant.tid) == [("extract", "pending")]


def test_reported_incident_also_queues_an_alert(client: TestClient, tenant: Wired) -> None:
    raw = json.loads(fixture("call_analyzed.json", tenant, f"call_{uuid4().hex}"))
    raw["call"]["call_analysis"]["custom_analysis_data"]["incident_reported"] = True
    assert post(client, "/retell/events", json.dumps(raw).encode()).status_code == 204
    assert sorted(jobs(tenant.tid)) == [("alert", "pending"), ("extract", "pending")]


def test_unknown_agent_and_ignored_kinds_store_nothing(client: TestClient, tenant: Wired) -> None:
    unknown = fixture("call_analyzed.json", tenant, f"call_{uuid4().hex}")
    unknown = unknown.replace(tenant.agent_id.encode(), b"agent_nobody")
    assert post(client, "/retell/events", unknown).status_code == 204
    ignored = json.loads(fixture("call_ended.json", tenant, f"call_{uuid4().hex}"))
    ignored["event"] = "transcript_updated"
    assert post(client, "/retell/events", json.dumps(ignored).encode()).status_code == 204
    with tenant_scope(tenant.tid) as db:
        assert db.scalar(select(func.count()).select_from(WebhookEvent)) == 0
        assert db.scalar(select(func.count()).select_from(Call)) == 0


def inbound(client: TestClient, w: Wired, **call: Any) -> Any:
    raw = fixture("call_inbound.json", w, f"call_{uuid4().hex}", **call)
    response = post(client, "/retell/inbound", raw)
    assert response.status_code == 200
    return response.json()["call_inbound"]


def test_inbound_unknown_number_gets_an_empty_reply(client: TestClient, tenant: Wired) -> None:
    assert inbound(client, tenant, to_number="+15550000000") == {}


def test_inbound_unknown_caller(client: TestClient, tenant: Wired) -> None:
    reply = inbound(client, tenant, from_number="+15025559999")
    variables = reply["dynamic_variables"]
    assert variables["call_status"] == "UNKNOWN_CALLER"
    assert variables["caller_name"] == "there"
    assert variables["business_name"].startswith("Example Test Tours")
    assert "person_id" not in reply["metadata"]


def test_inbound_known_caller_first_then_returning(client: TestClient, tenant: Wired) -> None:
    now = datetime.now(UTC)
    with tenant_scope(tenant.tid) as db:
        dana = db.scalar(select(Person.id).where(Person.phone_e164 == DANA))
        job = db.execute(
            insert(Job)
            .values(
                external_id="T-100",
                person_id=dana,
                title="the Bourbon Trail Classic",
                ends_at=now - timedelta(hours=1),
                source="csv",
            )
            .returning(Job.id)
        ).scalar_one()

    reply = inbound(client, tenant)
    variables = reply["dynamic_variables"]
    assert variables["call_status"] == "FIRST_CALL"
    assert variables["caller_name"] == "Dana"
    assert variables["agent_name"] == "June"
    assert variables["job_context"].startswith("The tour was the Bourbon Trail Classic.")
    assert variables["open_items"] == "none"
    assert variables["last_recap"] == "none"
    assert all(isinstance(v, str) for v in variables.values())
    assert reply["metadata"] == {
        "tenant_id": str(tenant.tid),
        "person_id": str(dana),
        "job_id": str(job),
        "profile_version": "1",
    }
    assert "Dana Whitfield" in reply["agent_override"]["agent"]["boosted_keywords"]

    raw = fixture("call_ended.json", tenant, f"call_{uuid4().hex}")
    assert post(client, "/retell/events", raw).status_code == 204
    assert inbound(client, tenant)["dynamic_variables"]["call_status"] == "RETURNING"


def test_inbound_database_error_still_answers_with_defaults(
    client: TestClient, tenant: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object) -> None:
        raise OperationalError("SELECT 1", {}, Exception("connection lost"))

    monkeypatch.setattr(calls, "precall", broken)
    reply = inbound(client, tenant)
    assert reply == {"dynamic_variables": {"call_status": "UNKNOWN_CALLER"}}


def test_inbound_median_under_300_ms(client: TestClient, tenant: Wired) -> None:
    raw = fixture("call_inbound.json", tenant, f"call_{uuid4().hex}")
    headers = {"X-Retell-Signature": retell.sign(raw, KEY)}
    timings = []
    for _ in range(20):
        start = time.perf_counter()
        assert client.post("/retell/inbound", content=raw, headers=headers).status_code == 200
        timings.append(time.perf_counter() - start)
    assert statistics.median(timings) < 0.3
