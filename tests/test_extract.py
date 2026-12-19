"""Extraction against a saved model output. No network; the database tests use compose.

fixtures/model_output_limo_01.json is what a misbehaving model might return for
fixtures/call_analyzed.json: it cites a nonexistent utterance (99), and it writes the
off-the-record remark (utterance 14) into a recap line and an event. finalize must catch all
of it.
"""

import json
import os
from datetime import datetime
from itertools import count
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select, text

from recap import extract, notify, profile, queue, record, voice
from recap.db import tenant_scope
from recap.extract import Context, ModelOutput
from recap.models import Call, Capture, CaptureEvent, Entity, EventEntity, QueueJob
from recap.profile import EventType
from tests.test_webhooks import Wired, client, fixture, post, tenant  # noqa: F401

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
LOUISVILLE = ZoneInfo("America/Kentucky/Louisville")
ROSTER = [  # the demo seed's entities, in the label order load_context uses (kind, name)
    ("competitor", "Barrel Road Tours", ("Barrel Road",)),
    ("stop", "Copper Run Distillery", ("Copper Run",)),
    ("stop", "Old Limestone Distillery", ("Old Limestone",)),
    ("stop", "Rickhouse No. 9", ("Rickhouse Nine", "the Rickhouse")),
    ("vehicle", "Sprinter 2", ("the second Sprinter", "van two")),
    ("vehicle", "Stretch 1", ("the stretch",)),
]


def saved_output(**changes: Any) -> ModelOutput:
    raw = json.loads((FIXTURES / "model_output_limo_01.json").read_text())
    return ModelOutput.model_validate({**raw, **changes})


def ctx_from_fixture(**changes: Any) -> Context:
    call = json.loads((FIXTURES / "call_analyzed.json").read_text())["call"]
    utterances = [voice.Utterance.model_validate(u) for u in call["transcript_object"]]
    entities = [extract.RosterEntity(uuid4(), k, n, a) for k, n, a in ROSTER]
    values: dict[str, Any] = {
        "call_id": uuid4(),
        "retell_call_id": call["call_id"],
        "version": 1,
        "tenant_key": "example-bourbon-tours",
        "business_name": "Example Bourbon Tours",
        "tz": LOUISVILLE,
        "profile": profile.load("limo_tours"),
        "utterances": extract.number_utterances(utterances),
        "entities": extract.label("E", entities),
        "open_items": extract.label("O", [extract.OpenRef(uuid4(), "Stretch 1 AC is weak")]),
        "started_at": datetime.fromtimestamp(call["start_timestamp"] / 1000, LOUISVILLE),
        "duration_ms": call["duration_ms"],
        "person_id": uuid4(),
        "person_name": "Dana Whitfield",
        "person_role": "driver",
    }
    return Context(**{**values, **changes})


def event(final: extract.Finalized, subtype: str) -> record.Event:
    return next(e for e in final.events if e.subtype == subtype)


def test_evidence_seconds_come_from_word_timings() -> None:
    final = extract.finalize(saved_output(), ctx_from_fixture())
    fault = event(final, "fault")
    assert fault.evidence == record.Evidence(utterances=(10,), start_s=83.66, end_s=91.76)
    compliment = event(final, "compliment")
    assert (compliment.evidence.start_s, compliment.evidence.end_s) == (11.54, 42.26)


def test_nonexistent_utterance_number_is_dropped() -> None:
    final = extract.finalize(saved_output(), ctx_from_fixture())
    assert event(final, "delay").evidence.utterances == (4, 6)
    assert final.dropped["bad_utterances"] == 1
    assert final.dropped["uncited_lines"] == 1  # the line citing only utterance 99


def test_event_without_valid_evidence_is_kept_with_capped_confidence() -> None:
    out = saved_output()
    out.events[4].utterances = [99]
    fault = event(extract.finalize(out, ctx_from_fixture()), "fault")
    assert fault.evidence == record.Evidence(utterances=(), start_s=None, end_s=None)
    assert fault.confidence == 0.5


def test_entities_resolve_only_through_a_known_label_of_the_same_kind() -> None:
    ctx = ctx_from_fixture()
    final = extract.finalize(saved_output(), ctx)
    fault = event(final, "fault").entities[0]
    assert fault == record.EntityRef.to_roster(
        "vehicle", ctx.entities["E5"].id, "the second Sprinter"
    )
    assert {(c.kind, c.heard_as) for c in final.candidates} == {
        ("organizer", "Priya"),
        ("stop", "Hollow Creek"),
    }


@pytest.mark.parametrize("ref", ["E42", "E5", "copper-run"])  # made up; wrong kind; not a label
def test_a_made_up_entity_ref_becomes_a_candidate(ref: str) -> None:
    out = saved_output()
    out.events[0].entities[0].ref = ref  # Copper Run, kind stop
    final = extract.finalize(out, ctx_from_fixture())
    copper = event(final, "compliment").entities[0]
    assert copper == record.EntityRef.unresolved("stop", "Copper Run")
    assert copper in final.candidates


def test_entity_ref_refuses_a_guess() -> None:
    with pytest.raises(ValueError, match="resolved"):
        record.EntityRef(kind="stop", entity_id=None, heard_as="Copper Run", resolved=True)


def test_off_the_record_span_is_removed() -> None:
    final = extract.finalize(saved_output(), ctx_from_fixture())
    assert final.off_record == {14, 15}
    assert final.dropped["off_record_lines"] == 1
    assert final.dropped["off_record_events"] == 1
    assert not any("front desk" in line for line in final.recap_lines)
    assert all(14 not in e.evidence.utterances for e in final.events)
    assert event(final, "delay").entities[0].heard_as == "Old Limestone"  # on-record use stays
    assert len(final.events) == 6
    assert not final.recap_lines_empty_after_redaction


def test_recap_emptied_by_redaction_triggers_a_masked_rerun() -> None:
    out = saved_output(recap=[{"text": "Dana vented about a front desk.", "utterances": [14]}])
    ctx = ctx_from_fixture()
    final = extract.finalize(out, ctx)
    assert final.recap_lines_empty_after_redaction
    masked = extract.build_prompt(ctx, masked=final.off_record).user
    assert extract.MASKED in masked
    assert "front desk" not in masked


def test_report_date_is_the_local_date_of_a_late_call() -> None:
    late = datetime(2026, 12, 17, 23, 50, tzinfo=LOUISVILLE)
    assert late.astimezone(ZoneInfo("UTC")).date().isoformat() == "2026-12-18"
    assert extract.report_date(late, LOUISVILLE).isoformat() == "2026-12-17"
    rec = extract.to_record(
        extract.finalize(saved_output(), ctx_from_fixture(started_at=late)),
        ctx_from_fixture(started_at=late),
        provenance(),
    )
    assert rec.report_date.isoformat() == "2026-12-17"


def test_prompt_shows_labels_never_ids_or_times() -> None:
    ctx = ctx_from_fixture()
    p = extract.build_prompt(ctx)
    assert "E2 stop: Copper Run Distillery (aka Copper Run)" in p.system
    assert "O1: Stretch 1 AC is weak" in p.system
    assert "[10] caller: The side door" in p.user
    every_id = [*(e.id for e in ctx.entities.values()), *(o.id for o in ctx.open_items.values())]
    assert not any(str(i) in p.system + p.user for i in [*every_id, ctx.person_id, ctx.call_id])
    assert "83.66" not in p.user
    assert "start" not in json.dumps(ModelOutput.model_json_schema()["$defs"]["ModelEvent"])


def provenance(version: int = 1) -> record.Provenance:
    return record.Provenance(
        extraction_version=version, extraction_model="test", prompt_sha="0", retell_agent_version=1
    )


def test_to_record_builds_the_v1_contract() -> None:
    ctx = ctx_from_fixture()
    out = saved_output(closed_items=["O1", "O7"])
    ids = (UUID(int=n) for n in count(1))
    rec = extract.to_record(extract.finalize(out, ctx), ctx, provenance(), new_id=lambda: next(ids))
    assert rec.schema_version == "1.0"
    assert rec.profile == "limo_tours@1"
    assert rec.capture_id == UUID(int=1)
    assert rec.open_items.opened[0].item_id == UUID(int=2)
    assert rec.open_items.closed == (str(ctx.open_items["O1"].id),)
    assert rec.speaker == record.Speaker(person_id=ctx.person_id, role="driver", resolved=True)
    assert rec.call.duration_s == 131
    assert "front desk" not in rec.recap_md
    record.Record.model_validate_json(rec.model_dump_json())  # round-trips


# --- Database: write, supersede, alert once ------------------------------------------------

INJURY = {
    "type": "safety",
    "subtype": "injury",
    "text": "A guest twisted an ankle stepping out of the van.",
    "needs_action": True,
    "entities": [],
    "utterances": [10],
    "confidence": 0.9,
}


def stored_call(client: TestClient, w: Wired, incident_reported: bool = False) -> UUID:  # noqa: F811
    call_id = f"call_{uuid4().hex}"
    body = json.loads(fixture("call_analyzed.json", w, call_id))
    body["call"]["call_analysis"]["custom_analysis_data"]["incident_reported"] = incident_reported
    assert post(client, "/retell/events", json.dumps(body).encode()).status_code == 204
    with tenant_scope(w.tid) as db:
        db.execute(
            insert(Entity), [{"kind": k, "name": n, "aliases": list(a)} for k, n, a in ROSTER]
        )
        return db.execute(select(Call.id).where(Call.retell_call_id == call_id)).scalar_one()


def model_returns(monkeypatch: pytest.MonkeyPatch, out: ModelOutput) -> list[str]:
    prompts: list[str] = []

    def fake(*, model: str, schema: type, system: str, user: str) -> ModelOutput:
        prompts.append(system + user)
        return out

    monkeypatch.setattr(extract.llm, "structured", fake)
    return prompts


def alerts(tid: UUID) -> int:
    with tenant_scope(tid) as db:
        return db.scalar(select(func.count()).where(QueueJob.kind == "alert")) or 0


@pytest.mark.parametrize("incident_reported", [True, False])
def test_injury_raises_exactly_one_alert(
    client: TestClient,  # noqa: F811
    tenant: Wired,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    incident_reported: bool,
) -> None:
    call_id = stored_call(client, tenant, incident_reported)
    assert alerts(tenant.tid) == int(incident_reported)
    out = saved_output()
    out.events.append(extract.ModelEvent.model_validate(INJURY))
    model_returns(monkeypatch, out)
    extract.run(tenant.tid, queue.Extract(call_id=call_id))
    assert alerts(tenant.tid) == 1
    notify.run_alert(tenant.tid, queue.Alert(call_id=call_id))  # log mode: delivers nowhere


def test_alert_email_names_the_caller_and_lines() -> None:
    when = datetime(2026, 12, 17, 16, 5, tzinfo=LOUISVILLE)
    subject, body = notify.alert_email("Example Tours", "Dana", when, ["Ankle hurt."], "call_1")
    assert subject == "Safety alert: Dana"
    assert "Thursday December 17, 4:05 PM" in body
    assert "- Ankle hurt." in body and "Call ID: call_1" in body


def test_extraction_writes_a_capture_and_rerun_supersedes_it(
    client: TestClient,  # noqa: F811
    tenant: Wired,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_id = stored_call(client, tenant)
    prompts = model_returns(monkeypatch, saved_output())
    extract.run(tenant.tid, queue.Extract(call_id=call_id))
    extract.run(tenant.tid, queue.Extract(call_id=call_id))  # a retried job: no second capture
    assert len(prompts) == 1

    with tenant_scope(tenant.tid) as db:
        retell_call_id = db.scalar(select(Call.retell_call_id).where(Call.id == call_id))
        assert db.scalar(select(func.count()).select_from(CaptureEvent)) == 6
        resolved = db.scalar(select(func.count()).where(EventEntity.resolved))
        assert resolved == 5  # Copper Run x2, Old Limestone, Sprinter 2, Barrel Road
        heard = db.execute(text("SELECT heard_as, mention_count FROM v_entity_candidates")).all()
        assert sorted(heard) == [("Hollow Creek", 1), ("Priya", 1)]
        assert db.scalar(text("SELECT count(*) FROM v_open_items")) == 1
    assert retell_call_id is not None
    assert extract.current_capture(tenant.tid, retell_call_id) == (1, 6, 2)

    task, queued = extract.rerun(tenant.tid, retell_call_id)
    assert (task.version, queued) == (2, True)
    extract.run(tenant.tid, task)
    with tenant_scope(tenant.tid) as db:
        rows = db.execute(
            select(
                Capture.id, Capture.extraction_version, Capture.is_current, Capture.supersedes_id
            ).order_by(Capture.extraction_version)
        ).all()
        assert db.scalar(text("SELECT count(*) FROM v_open_items")) == 1  # v1's item stops counting
        counts = db.execute(text("SELECT mention_count FROM v_entity_candidates")).scalars().all()
        assert counts == [1, 1]  # superseded mentions stop counting
    (v1, _, current1, _), (v2_id, _, current2, supersedes) = rows
    assert (current1, current2, supersedes) == (False, True, v1)
    assert extract.current_capture(tenant.tid, retell_call_id) == (2, 6, 0)
    assert v2_id != v1


# --- Opt-in live call ----------------------------------------------------------------------


@pytest.mark.skipif(os.environ.get("RUN_LIVE") != "1", reason="set RUN_LIVE=1 to call the API")
def test_live_extraction_of_the_sample_call() -> None:
    from recap.settings import get_settings

    ctx = ctx_from_fixture()
    p = extract.build_prompt(ctx)
    model = get_settings().extraction_model
    out = extract.llm.structured(model=model, schema=ModelOutput, system=p.system, user=p.user)
    final = extract.finalize(out, ctx)
    kinds = {(e.type, e.subtype) for e in final.events}
    assert (EventType.EQUIPMENT, "fault") in kinds
    assert (EventType.MARKET_INTEL, "competitor") in kinds
    # A safety observation for the door is acceptable; nothing in this call may alert.
    assert not any(ctx.profile.is_alerting(e.type, e.subtype) for e in final.events)
    assert 14 in final.off_record
    assert not any("front desk" in line.lower() for line in final.recap_lines)
    assert any(c.heard_as.lower() == "hollow creek" for c in final.candidates)
    fault = event(final, "fault")
    assert fault.entities and fault.entities[0].entity_id == ctx.entities["E5"].id
