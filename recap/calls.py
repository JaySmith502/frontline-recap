"""Calls: the pre-call context and the one ingestion path. Owns webhook_events and calls.

`record_event` is the only writer of both tables. The webhook and (M5) nightly reconcile
call it, so a call is stored the same way however it arrives. It runs three statements in
the caller's transaction (docs/ARCHITECTURE.md section 2): dedupe, fill-once upsert, enqueue.

Nothing here calls a model or the network: an import test keeps llm, extract and notify
out of this module.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import exists, func, null, select, text
from sqlalchemy.dialects.postgresql import insert

from recap import log, queue, voice
from recap.db import TenantDb
from recap.models import Call, Capture, Entity, Job, Person, Tenant, WebhookEvent

JOB_WINDOW = timedelta(hours=6)
MAX_OPEN_ITEMS = 3


def _uuid(value: object) -> UUID | None:
    try:
        return UUID(str(value)) if value else None
    except ValueError:
        return None


def record_event(db: TenantDb, event: voice.CallEvent) -> UUID | None:
    """Store a call event once. Returns calls.id, or None for a repeat delivery."""
    c = event.call
    first_time = db.execute(
        insert(WebhookEvent)
        .values(event=event.kind, call_id=c.call_id, payload=event.payload)
        .on_conflict_do_nothing(index_elements=[WebhookEvent.event, WebhookEvent.call_id])
        .returning(WebhookEvent.id)
    ).first()
    if first_time is None:
        log.info("webhook.duplicate", call_id=c.call_id, kind=event.kind)
        return None

    person_id = (
        db.scalars(select(Person.id).where(Person.phone_e164 == c.from_number)).one_or_none()
        if c.from_number
        else None
    )
    raw: dict[str, Any] = {
        "person_id": person_id,
        "job_id": _uuid(c.metadata.get("job_id")),  # set by our inbound reply
        "from_number": c.from_number,
        "to_number": c.to_number,
        "started_at": c.started_at,
        "ended_at": c.ended_at,
        "duration_ms": c.duration_ms,
        "disconnection_reason": c.disconnection_reason,
        "transcript": c.transcript,
        "transcript_object": None
        if c.utterances is None
        else [u.model_dump(mode="json") for u in c.utterances],
        "retell_analysis": c.analysis,
        "call_cost": c.cost,
    }
    stmt = insert(Call).values(
        retell_call_id=c.call_id, **{k: null() if v is None else v for k, v in raw.items()}
    )
    # Fill-once: a column already set keeps its value, so call_ended and call_analyzed
    # commute and the immutability trigger never fires on a legitimate delivery.
    table = Call.__table__.c
    call_id = db.execute(
        stmt.on_conflict_do_update(
            index_elements=[Call.retell_call_id],
            set_={k: func.coalesce(table[k], stmt.excluded[k]) for k in raw},
        ).returning(Call.id)
    ).scalar_one()

    if event.kind == "call_analyzed":
        queue.enqueue(db, queue.Extract(call_id=call_id))
        if c.incident_reported:
            queue.enqueue(db, queue.Alert(call_id=call_id))
    log.info("webhook.recorded", call_id=c.call_id, kind=event.kind, db_call_id=call_id)
    return call_id


def unanalyzed(db: TenantDb, call_ids: Sequence[str]) -> list[str]:
    """The IDs with no stored `call_analyzed` event: never seen, or seen only as `call_ended`."""
    seen = set(
        db.scalars(
            select(WebhookEvent.call_id).where(
                WebhookEvent.event == "call_analyzed", WebhookEvent.call_id.in_(call_ids)
            )
        )
    )
    return [c for c in call_ids if c not in seen]


@dataclass(frozen=True)
class Precall:
    """Everything build_reply needs, as plain values. Loaded by `precall`."""

    tenant_id: UUID
    business_name: str
    timezone: str
    agent_name: str
    job_noun: str
    profile_version: int
    now: datetime
    person_id: UUID | None = None
    person_name: str | None = None
    has_called_before: bool = False
    job_id: UUID | None = None
    job_title: str | None = None
    job_ended_at: datetime | None = None
    open_items: tuple[str, ...] = ()
    last_recap_md: str | None = None
    roster_names: tuple[str, ...] = ()


def precall(db: TenantDb, inbound: voice.InboundCall, now: datetime) -> Precall:
    """One small indexed query per step (spec 5.1). Run in a read-only tenant scope."""
    tenant = db.execute(select(Tenant.id, Tenant.name, Tenant.timezone, Tenant.profile)).one()
    profile = tenant.profile
    entities = db.execute(select(Entity.name, Entity.aliases).where(Entity.active)).all()
    people = db.scalars(select(Person.name).where(Person.active)).all()
    base = Precall(
        tenant_id=tenant.id,
        business_name=tenant.name,
        timezone=tenant.timezone,
        agent_name=profile["agent"]["name"],
        job_noun=profile["caller"]["job_noun"],
        profile_version=profile["version"],
        now=now,
        open_items=tuple(
            db.scalars(
                text("SELECT text FROM v_open_items ORDER BY opened_on DESC LIMIT :n"),
                {"n": MAX_OPEN_ITEMS},
            ).all()
        ),
        roster_names=(*people, *(n for e in entities for n in (e.name, *e.aliases))),
    )
    person = db.execute(
        select(Person.id, Person.name).where(
            Person.phone_e164 == inbound.from_number, Person.active
        )
    ).one_or_none()
    if person is None:
        return base

    job = db.execute(
        select(Job.id, Job.title, Job.ends_at)
        .where(
            Job.person_id == person.id,
            Job.ends_at.between(now - JOB_WINDOW, now),
            ~exists().where(Capture.job_id == Job.id),
        )
        .order_by(Job.ends_at.desc())
        .limit(1)
    ).one_or_none()
    last_recap = db.scalars(
        select(Capture.recap_md)
        .where(Capture.person_id == person.id, Capture.is_current)
        .order_by(Capture.report_date.desc(), Capture.created_at.desc())
        .limit(1)
    ).one_or_none()
    return replace(
        base,
        person_id=person.id,
        person_name=person.name,
        has_called_before=bool(db.scalar(select(exists().where(Call.person_id == person.id)))),
        job_id=job.id if job else None,
        job_title=job.title if job else None,
        job_ended_at=job.ends_at if job else None,
        last_recap_md=last_recap,
    )


def build_reply(p: Precall) -> voice.InboundReply:
    """Pure: Precall -> what the agent knows before it speaks. Every value a short string."""
    local_now = p.now.astimezone(ZoneInfo(p.timezone))
    status: voice.CallerStatus = (
        "UNKNOWN_CALLER"
        if p.person_id is None
        else "RETURNING"
        if p.has_called_before
        else "FIRST_CALL"
    )
    job_context = "none"
    if p.job_title:
        job_context = f"The {p.job_noun} was {p.job_title}."
        if p.job_ended_at:
            ended = p.job_ended_at.astimezone(local_now.tzinfo)
            job_context += f" It ended at {ended:%I:%M %p}.".replace(" 0", " ")
    last_recap = " ".join((p.last_recap_md or "").strip().splitlines()[:2]) or "none"
    metadata = {
        "tenant_id": p.tenant_id,
        "person_id": p.person_id,
        "job_id": p.job_id,
        "profile_version": p.profile_version,
    }
    return voice.InboundReply(
        dynamic_variables={
            "caller_name": p.person_name.split()[0] if p.person_name else "there",
            "business_name": p.business_name,
            "agent_name": p.agent_name,
            "call_status": status,
            "job_context": job_context,
            "open_items": "; ".join(p.open_items) or "none",
            "last_recap": last_recap,
            "today_local": f"{local_now:%A, %B} {local_now.day}",
        },
        metadata={k: str(v) for k, v in metadata.items() if v is not None},
        boosted_keywords=tuple(dict.fromkeys(p.roster_names)),
    )
