"""Extraction: a stored call -> a versioned capture (spec 8.2, docs/ARCHITECTURE.md section 4).

Two type families. `Model*` types are what the model may say: untrusted, `extra="forbid"`,
and with no field for a timestamp or a UUID. `record.*` types are trusted and built only by
`finalize` and `to_record`, which check every claim in code:

- evidence keeps only utterance numbers that exist, and seconds come from word timings;
- an entity resolves only through a known E label of the right kind, otherwise it is a
  name as heard and becomes an entity candidate;
- any recap line, event or open item that cites an off-the-record utterance is dropped.

`run` holds no transaction across the model call: load, call, then write.
"""

import hashlib
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from string import Template
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict
from sqlalchemy import exists, func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from recap import llm, log, queue, record, voice
from recap.db import TenantDb, tenant_scope
from recap.models import (
    Call,
    Capture,
    CaptureEvent,
    Entity,
    EntityCandidate,
    EventEntity,
    Job,
    OpenItem,
    Person,
    Tenant,
    WebhookEvent,
)
from recap.profile import EventType, Profile
from recap.settings import get_settings

PROMPT = Path(__file__).resolve().parent / "prompts" / "extract.md"
MASKED = "[left out at caller's request]"
NO_EVIDENCE_CONFIDENCE = 0.5
MAX_OPEN_ITEMS = 20
ROLES = {"agent": "agent", "user": "caller"}


# --- What the model may say (untrusted) ---------------------------------------------------


class _Untrusted(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelEntity(_Untrusted):
    kind: str
    heard_as: str
    ref: str | None  # an E label from the prompt, or null


class ModelEvent(_Untrusted):
    type: EventType
    subtype: str | None
    text: str
    needs_action: bool
    entities: list[ModelEntity]
    utterances: list[int]
    confidence: float


class RecapLine(_Untrusted):
    text: str
    utterances: list[int]


class ModelOpenedItem(_Untrusted):
    text: str
    subject_ref: str | None
    utterances: list[int]


class OffRecordRange(_Untrusted):
    start: int
    end: int  # inclusive


class ModelOutput(_Untrusted):
    recap: list[RecapLine]
    events: list[ModelEvent]
    opened_items: list[ModelOpenedItem]
    closed_items: list[str]  # O labels
    off_record: list[OffRecordRange]


EMPTY_OUTPUT = ModelOutput(recap=[], events=[], opened_items=[], closed_items=[], off_record=[])


# --- Context: plain values loaded before the model call -----------------------------------


@dataclass(frozen=True)
class RosterEntity:
    id: UUID
    kind: str
    name: str
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class OpenRef:
    id: UUID
    text: str


@dataclass(frozen=True)
class Context:
    call_id: UUID  # calls.id
    retell_call_id: str
    version: int
    tenant_key: str
    business_name: str
    tz: ZoneInfo
    profile: Profile
    utterances: Mapping[int, voice.Utterance]  # from number_utterances
    entities: Mapping[str, RosterEntity]  # "E1" -> entity
    open_items: Mapping[str, OpenRef]  # "O1" -> item
    started_at: datetime
    duration_ms: int | None = None
    person_id: UUID | None = None
    person_name: str | None = None
    person_role: str | None = None
    job_id: UUID | None = None
    job_title: str | None = None
    agent_version: int | None = None


# --- Pure functions ------------------------------------------------------------------------


def number_utterances(utterances: Sequence[voice.Utterance]) -> dict[int, voice.Utterance]:
    """The one place numbering is defined: 1-based, in transcript order."""
    return {n: u for n, u in enumerate(utterances, start=1)}


def label(prefix: str, items: Iterable[Any]) -> dict[str, Any]:
    return {f"{prefix}{n}": item for n, item in enumerate(items, start=1)}


def evidence_for(
    numbers: Iterable[int], utterances: Mapping[int, voice.Utterance]
) -> record.Evidence:
    """Drops numbers that do not exist. Seconds come from the cited utterances' words."""
    kept = tuple(sorted({n for n in numbers if n in utterances}))
    words = [w for n in kept for w in utterances[n].words]
    return record.Evidence(
        utterances=kept,
        start_s=min((w.start for w in words), default=None),
        end_s=max((w.end for w in words), default=None),
    )


def resolve_entity(m: ModelEntity, refs: Mapping[str, RosterEntity]) -> record.EntityRef:
    """Resolved only through a known label of the same kind. Anything else is as heard."""
    known = refs.get(m.ref) if m.ref else None
    if known is not None and known.kind == m.kind:
        return record.EntityRef.to_roster(m.kind, known.id, m.heard_as)
    return record.EntityRef.unresolved(m.kind, m.heard_as)


def off_record_numbers(
    ranges: Iterable[OffRecordRange], utterances: Mapping[int, voice.Utterance]
) -> frozenset[int]:
    return frozenset(
        n
        for r in ranges
        for n in range(min(r.start, r.end), max(r.start, r.end) + 1)
        if n in utterances
    )


def report_date(started_at: datetime, tz: ZoneInfo) -> date:
    """The local date the call started on, in the tenant's time zone."""
    return started_at.astimezone(tz).date()


@dataclass(frozen=True)
class OpenedDraft:
    text: str
    subject: record.EntityRef | None
    evidence: record.Evidence


@dataclass(frozen=True)
class Finalized:
    recap_lines: tuple[str, ...]
    events: tuple[record.Event, ...]
    opened: tuple[OpenedDraft, ...]
    closed: tuple[UUID, ...]
    candidates: tuple[record.EntityRef, ...]  # unresolved names from kept events
    off_record: frozenset[int]
    dropped: Mapping[str, int]  # reason -> count

    @property
    def recap_lines_empty_after_redaction(self) -> bool:
        return not self.recap_lines and self.dropped.get("off_record_lines", 0) > 0


def finalize(out: ModelOutput, ctx: Context) -> Finalized:
    """Spec 8.2 step 4. Total: anything that fails a check is dropped and counted, never raised."""
    u = ctx.utterances
    off = off_record_numbers(out.off_record, u)
    kinds = {k.key for k in ctx.profile.entity_kinds}
    dropped: Counter[str] = Counter()

    def off_record(numbers: Iterable[int]) -> bool:
        return not off.isdisjoint(numbers)

    lines: list[str] = []
    for line in out.recap:
        if off_record(line.utterances):
            dropped["off_record_lines"] += 1
        elif not evidence_for(line.utterances, u).utterances:
            dropped["uncited_lines"] += 1
        elif line.text.strip():
            lines.append(line.text.strip())

    events: list[record.Event] = []
    for e in out.events:
        subtypes = ctx.profile.event_types.get(e.type)
        if off_record(e.utterances):
            dropped["off_record_events"] += 1
            continue
        if subtypes is None:
            dropped["disabled_event_types"] += 1
            continue
        evidence = evidence_for(e.utterances, u)
        dropped["bad_utterances"] += len(set(e.utterances) - set(evidence.utterances))
        dropped["unknown_entity_kinds"] += sum(m.kind not in kinds for m in e.entities)
        confidence = min(max(e.confidence, 0.0), 1.0)
        if not evidence.utterances:
            confidence = min(confidence, NO_EVIDENCE_CONFIDENCE)
        events.append(
            record.Event(
                type=e.type,
                subtype=e.subtype if e.subtype in subtypes else None,
                text=e.text.strip(),
                needs_action=e.needs_action,
                entities=tuple(
                    resolve_entity(m, ctx.entities) for m in e.entities if m.kind in kinds
                ),
                evidence=evidence,
                confidence=confidence,
            )
        )

    opened: list[OpenedDraft] = []
    for item in out.opened_items:
        if off_record(item.utterances):
            dropped["off_record_items"] += 1
            continue
        known = ctx.entities.get(item.subject_ref) if item.subject_ref else None
        opened.append(
            OpenedDraft(
                text=item.text.strip(),
                subject=record.EntityRef.to_roster(known.kind, known.id, known.name)
                if known
                else None,
                evidence=evidence_for(item.utterances, u),
            )
        )

    closed = tuple(
        dict.fromkeys(ctx.open_items[r].id for r in out.closed_items if r in ctx.open_items)
    )
    dropped["unknown_open_refs"] += sum(r not in ctx.open_items for r in out.closed_items)

    candidates = {
        (ref.kind, ref.heard_as.lower()): ref
        for e in events
        for ref in e.entities
        if not ref.resolved
    }
    return Finalized(
        recap_lines=tuple(lines),
        events=tuple(events),
        opened=tuple(opened),
        closed=closed,
        candidates=tuple(candidates.values()),
        off_record=off,
        dropped={k: v for k, v in dropped.items() if v},
    )


def to_record(
    final: Finalized,
    ctx: Context,
    provenance: record.Provenance,
    new_id: Callable[[], UUID] = uuid4,
) -> record.Record:
    return record.Record(
        capture_id=new_id(),
        tenant=ctx.tenant_key,
        profile=f"{ctx.profile.key}@{ctx.profile.version}",
        speaker=record.Speaker(
            person_id=ctx.person_id,
            role=ctx.person_role or ctx.profile.caller.role,
            resolved=ctx.person_id is not None,
        ),
        job=record.JobRef(job_id=ctx.job_id, title=ctx.job_title),
        occurred_at=ctx.started_at.astimezone(ctx.tz),
        report_date=report_date(ctx.started_at, ctx.tz),
        call=record.CallRef(
            retell_call_id=ctx.retell_call_id,
            duration_s=None if ctx.duration_ms is None else round(ctx.duration_ms / 1000),
        ),
        recap_md=" ".join(final.recap_lines),
        events=final.events,
        open_items=record.OpenItems(
            opened=tuple(
                record.OpenedItem(
                    item_id=new_id(), text=o.text, subject=o.subject, evidence=o.evidence
                )
                for o in final.opened
            ),
            closed=tuple(str(i) for i in final.closed),
        ),
        provenance=provenance,
    )


@dataclass(frozen=True)
class Prompt:
    system: str
    user: str
    sha: str  # of the template, so provenance names the prompt version


def build_prompt(ctx: Context, masked: frozenset[int] = frozenset()) -> Prompt:
    """Renders prompts/extract.md. The model sees E/O labels, never a UUID or a time."""
    template = PROMPT.read_text()
    p = ctx.profile

    def entity_line(ref: str, e: RosterEntity) -> str:
        aka = f" (aka {', '.join(e.aliases)})" if e.aliases else ""
        return f"{ref} {e.kind}: {e.name}{aka}"

    caller = ctx.person_name or "Not on the roster. Do not guess a name."
    if ctx.job_title:
        caller += f"\nThe call is about: {ctx.job_title}"
    system = Template(template).substitute(
        business=ctx.business_name,
        caller_role=ctx.person_role or p.caller.role,
        caller=caller,
        event_types="\n".join(
            f"- {t.value}: {', '.join(subs) or '(no subtypes)'}"
            for t, subs in p.event_types.items()
        ),
        roster="\n".join(entity_line(r, e) for r, e in ctx.entities.items()) or "(none)",
        entity_kinds=", ".join(f"{k.key} ({k.label})" for k in p.entity_kinds),
        open_items="\n".join(f"{r}: {o.text}" for r, o in ctx.open_items.items()) or "(none)",
    )
    transcript = "\n".join(
        f"[{n}] {ROLES.get(utt.role, utt.role)}: {MASKED if n in masked else utt.content}"
        for n, utt in ctx.utterances.items()
    )
    return Prompt(
        system=system,
        user=f"<transcript>\n{transcript}\n</transcript>",
        sha=hashlib.sha256(template.encode()).hexdigest()[:12],
    )


# --- I/O -----------------------------------------------------------------------------------

_OPEN_ITEMS = text("""
    SELECT o.id, o.text FROM v_open_items o
    JOIN captures c ON c.id = o.opened_by_capture_id
    WHERE c.call_id <> :call_id
    ORDER BY o.opened_on DESC, o.id
    LIMIT :n
""")


def load_context(db: TenantDb, task: queue.Extract) -> Context | None:
    """Values only, so no transaction outlives this. None if this version is already written."""
    if db.scalar(
        select(
            exists().where(
                Capture.call_id == task.call_id, Capture.extraction_version == task.version
            )
        )
    ):
        return None
    call = db.execute(select(Call).where(Call.id == task.call_id)).scalar_one()
    tenant = db.execute(select(Tenant.key, Tenant.name, Tenant.timezone, Tenant.profile)).one()
    person = (
        db.execute(select(Person.name, Person.role).where(Person.id == call.person_id)).one()
        if call.person_id
        else None
    )
    entities = db.execute(
        select(Entity.id, Entity.kind, Entity.name, Entity.aliases)
        .where(Entity.active)
        .order_by(Entity.kind, Entity.name)
    ).all()
    open_items = db.execute(_OPEN_ITEMS, {"call_id": call.id, "n": MAX_OPEN_ITEMS}).all()
    agent_version = db.scalar(
        select(WebhookEvent.payload["call"]["agent_version"].as_integer()).where(
            WebhookEvent.call_id == call.retell_call_id, WebhookEvent.event == "call_analyzed"
        )
    )
    raw = call.transcript_object if isinstance(call.transcript_object, list) else []
    return Context(
        call_id=call.id,
        retell_call_id=call.retell_call_id,
        version=task.version,
        tenant_key=tenant.key,
        business_name=tenant.name,
        tz=ZoneInfo(tenant.timezone),
        profile=Profile.model_validate(tenant.profile),
        utterances=number_utterances([voice.Utterance.model_validate(x) for x in raw]),
        entities=label(
            "E", (RosterEntity(e.id, e.kind, e.name, tuple(e.aliases)) for e in entities)
        ),
        open_items=label("O", (OpenRef(o.id, o.text) for o in open_items)),
        started_at=call.started_at or call.created_at,
        duration_ms=call.duration_ms,
        person_id=call.person_id,
        person_name=person.name if person else None,
        person_role=person.role if person else None,
        job_id=call.job_id,
        job_title=db.scalar(select(Job.title).where(Job.id == call.job_id))
        if call.job_id
        else None,
        agent_version=agent_version,
    )


def write_capture(db: TenantDb, call_id: UUID, rec: record.Record) -> record.Record:
    """Flip the old capture off first (one current capture per call), then insert the new one
    and its projections. Returns the record as stored, with `supersedes` filled in."""
    old = db.scalars(
        update(Capture)
        .where(Capture.call_id == call_id, Capture.is_current)
        .values(is_current=False)
        .returning(Capture.id)
    ).one_or_none()
    rec = rec.model_copy(update={"supersedes": old})
    db.execute(
        insert(Capture).values(
            id=rec.capture_id,
            call_id=call_id,
            person_id=rec.speaker.person_id,
            job_id=rec.job.job_id,
            report_date=rec.report_date,
            recap_md=rec.recap_md,
            record=rec.model_dump(mode="json"),
            schema_version=rec.schema_version,
            extraction_version=rec.provenance.extraction_version,
            supersedes_id=old,
            is_current=True,
        )
    )
    for event in rec.events:
        event_id = db.execute(
            insert(CaptureEvent)
            .values(
                capture_id=rec.capture_id,
                type=event.type.value,
                subtype=event.subtype,
                text=event.text,
                needs_action=event.needs_action,
                evidence_start_s=event.evidence.start_s,
                evidence_end_s=event.evidence.end_s,
                confidence=event.confidence,
                occurred_on=rec.report_date,
            )
            .returning(CaptureEvent.id)
        ).scalar_one()
        for ref in event.entities:
            db.execute(
                insert(EventEntity).values(
                    capture_event_id=event_id,
                    entity_id=ref.entity_id,
                    kind=ref.kind,
                    heard_as=ref.heard_as,
                    resolved=ref.resolved,
                )
            )
            if not ref.resolved:  # mention counts are v_entity_candidates
                db.execute(
                    insert(EntityCandidate)
                    .values(kind=ref.kind, heard_as=ref.heard_as, first_capture_id=rec.capture_id)
                    .on_conflict_do_nothing()
                )
    for item in rec.open_items.opened:
        db.execute(
            insert(OpenItem).values(
                id=item.item_id,
                subject_entity_id=item.subject.entity_id if item.subject else None,
                text=item.text,
                opened_on=rec.report_date,
                opened_by_capture_id=rec.capture_id,
            )
        )
    return rec


def regenerate_masked(ctx: Context, final: Finalized, model: str) -> ModelOutput:
    """The rare second call (decision 3): the off-record utterances are masked, and their
    numbers are carried into the new output so finalize still drops anything citing them."""
    p = build_prompt(ctx, masked=final.off_record)
    out = llm.structured(model=model, schema=ModelOutput, system=p.system, user=p.user)
    carried = [OffRecordRange(start=n, end=n) for n in sorted(final.off_record)]
    return out.model_copy(update={"off_record": [*out.off_record, *carried]})


def run(tid: UUID, task: queue.Extract) -> None:
    with tenant_scope(tid) as db:
        ctx = load_context(db, task)
    if ctx is None:
        log.info("extract.already_written", call_id=task.call_id, version=task.version)
        return
    model = get_settings().extraction_model
    prompt = build_prompt(ctx)
    out = (
        llm.structured(model=model, schema=ModelOutput, system=prompt.system, user=prompt.user)
        if ctx.utterances
        else EMPTY_OUTPUT  # nothing was said: an empty capture, no model call
    )
    final = finalize(out, ctx)
    if final.recap_lines_empty_after_redaction:
        final = finalize(regenerate_masked(ctx, final, model), ctx)
    provenance = record.Provenance(
        extraction_version=task.version,
        extraction_model=model,
        prompt_sha=prompt.sha,
        retell_agent_version=ctx.agent_version,
    )
    with tenant_scope(tid) as db:
        rec = write_capture(db, ctx.call_id, to_record(final, ctx, provenance))
        if any(ctx.profile.is_alerting(e.type, e.subtype) for e in rec.events):
            queue.enqueue(db, queue.Alert(call_id=ctx.call_id))  # same key as the webhook's
    log.info(
        "extract.written",
        call_id=ctx.call_id,
        capture_id=rec.capture_id,
        version=task.version,
        events=len(rec.events),
        candidates=len(final.candidates),
        **{f"dropped_{k}": v for k, v in final.dropped.items()},
    )


def rerun(tid: UUID, retell_call_id: str) -> tuple[queue.Extract, bool]:
    """Enqueue the next version (decision 4). False if that version is already queued."""
    with tenant_scope(tid) as db:
        call_id = db.scalars(select(Call.id).where(Call.retell_call_id == retell_call_id)).one()
        current = db.scalar(
            select(func.max(Capture.extraction_version)).where(Capture.call_id == call_id)
        )
        task = queue.Extract(call_id=call_id, version=(current or 0) + 1)
        return task, queue.enqueue(db, task)


def current_capture(tid: UUID, retell_call_id: str) -> tuple[int, int, int] | None:
    """(version, events, candidates) of the call's current capture, for `recap simulate`."""
    with tenant_scope(tid, read_only=True) as db:
        row = db.execute(
            select(Capture.id, Capture.extraction_version)
            .join(Call, Call.id == Capture.call_id)
            .where(Call.retell_call_id == retell_call_id, Capture.is_current)
        ).one_or_none()
        if row is None:
            return None
        events = db.scalar(
            select(func.count()).select_from(CaptureEvent).where(CaptureEvent.capture_id == row.id)
        )
        candidates = db.scalar(
            select(func.count())
            .select_from(EntityCandidate)
            .where(EntityCandidate.first_capture_id == row.id)
        )
        return row.extraction_version, events or 0, candidates or 0
