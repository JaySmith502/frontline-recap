"""`recap export`: current records only, off-the-record never leaves, one tenant per export,
and `--no-caller` carries no caller identity anywhere (docs/ARCHITECTURE.md section 6)."""

import json
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update
from typer.testing import CliRunner

from recap import export, extract, queue
from recap.cli import app
from recap.db import tenant_scope
from recap.models import Call, Person, Tenant
from tests.test_extract import model_returns, saved_output, stored_call
from tests.test_webhooks import DANA, Wired, client, tenant  # noqa: F401

EVER = {"since": date(2000, 1, 1), "until": date(2100, 1, 1)}


def lines(tid: UUID, what: export.What = "records", **kw: Any) -> list[dict[str, Any]]:
    args = EVER if what == "records" else {}
    return [json.loads(line) for line in export.export(tid, what, **args, **kw)]


def everything(tid: UUID, **kw: Any) -> str:
    return "\n".join(
        [
            *export.export(tid, "records", **EVER, **kw),
            *export.export(tid, "open_items", **kw),
            *export.export(tid, "candidates", **kw),
        ]
    )


def extracted(client: TestClient, w: Wired, monkeypatch: pytest.MonkeyPatch) -> UUID:  # noqa: F811
    call_id = stored_call(client, w)
    model_returns(monkeypatch, saved_output())
    extract.run(w.tid, queue.Extract(call_id=call_id))
    return call_id


def retell_id(tid: UUID, call_id: UUID) -> str:
    with tenant_scope(tid) as db:
        return db.scalars(select(Call.retell_call_id).where(Call.id == call_id)).one()


def test_export_returns_only_the_current_capture_after_a_rerun(
    client: TestClient,  # noqa: F811
    tenant: Wired,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_id = extracted(client, tenant, monkeypatch)
    task, _ = extract.rerun(tenant.tid, retell_id(tenant.tid, call_id))
    extract.run(tenant.tid, task)
    (only,) = lines(tenant.tid)
    assert only["record"]["provenance"]["extraction_version"] == 2
    assert only["record"]["supersedes"] is not None
    assert only["call_id"] == retell_id(tenant.tid, call_id)
    assert only["caller"] == {"first_name": "Dana", "role": "driver"}
    (item,) = lines(tenant.tid, "open_items")  # v1's item stopped counting with v1
    assert item["call_id"] == only["call_id"]
    assert all(c["mention_count"] == 1 for c in lines(tenant.tid, "candidates"))


def test_off_the_record_span_never_appears(
    client: TestClient,  # noqa: F811
    tenant: Wired,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extracted(client, tenant, monkeypatch)
    out = everything(tenant.tid).lower()
    assert "copper run" in out  # the export is not simply empty
    assert "front desk" not in out
    assert "transcript" not in out


def test_tenant_a_export_never_contains_tenant_b_calls(
    client: TestClient,  # noqa: F811
    tenant: Wired,  # noqa: F811
    two_tenants: tuple[UUID, UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    b = Wired(two_tenants[1])
    with tenant_scope(b.tid) as db:
        db.execute(update(Tenant).values(retell_agent_id=b.agent_id, phone_numbers=[b.number]))
        db.execute(insert(Person).values(name="Dana Whitfield", phone_e164=DANA, role="driver"))
    a_call = retell_id(tenant.tid, extracted(client, tenant, monkeypatch))
    b_call = retell_id(b.tid, extracted(client, b, monkeypatch))
    assert [line["call_id"] for line in lines(tenant.tid)] == [a_call]
    assert [line["call_id"] for line in lines(b.tid)] == [b_call]
    assert b_call not in everything(tenant.tid)
    assert all(i["call_id"] == a_call for i in lines(tenant.tid, "open_items"))
    assert all(c["first_call_id"] == a_call for c in lines(tenant.tid, "candidates"))


def test_no_caller_output_has_no_caller_name_role_or_person_id(
    client: TestClient,  # noqa: F811
    tenant: Wired,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extracted(client, tenant, monkeypatch)
    with tenant_scope(tenant.tid) as db:
        person_id = str(db.scalars(select(Person.id)).one())
    assert "Dana" in everything(tenant.tid)  # the recap names her; --no-caller must not
    out = everything(tenant.tid, no_caller=True)
    for leak in ("dana", "whitfield", person_id, '"caller"', '"speaker"', '"role"', "person_id"):
        assert leak not in out.lower(), leak
    assert "[staff] drove a group" in out
    (line,) = lines(tenant.tid, no_caller=True)
    assert set(line) == {"call_id", "report_date", "record"}


def test_cli_export_and_notify_send(
    client: TestClient,  # noqa: F811
    tenant: Wired,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extracted(client, tenant, monkeypatch)
    with tenant_scope(tenant.tid) as db:
        key = db.scalars(select(Tenant.key)).one()
    runner = CliRunner()
    result = runner.invoke(app, ["export", "--tenant", key, "--since", "2000-01-01"])
    assert result.exit_code == 0, result.output
    assert len(result.stdout.splitlines()) == 1
    both = runner.invoke(app, ["export", "--tenant", key, "--since", "2000-01-01", "--last", "1"])
    assert both.exit_code != 0
    sent = runner.invoke(
        app,
        ["notify", "send", "--tenant", key, "--subject", "Digest", "--to", "o@example.com"],
        input="# Digest\n",
    )
    assert sent.exit_code == 0, sent.output
    empty = runner.invoke(app, ["notify", "send", "--tenant", key, "--subject", "x"], input=" ")
    assert empty.exit_code == 1
