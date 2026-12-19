"""Every table (spec section 4, adjusted by docs/ARCHITECTURE.md and docs/DECISIONS.md).

Each table has `tenant_id`, stamped by the column default `app_tenant_id()` and checked by a
FORCEd RLS policy. Application code never writes or filters it. The views (v_open_items,
v_entity_candidates) and the immutability triggers are SQL in the first
migration, because they are DDL history, not mapped classes.
"""

import uuid
from datetime import date, datetime, time
from typing import Any

from sqlalchemy import (
    ARRAY,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

EMPTY_ARRAY = text("'{}'")


class Base(DeclarativeBase):
    type_annotation_map = {
        str: Text,
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
        list[str]: ARRAY(Text),
    }


class Tenanted:
    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(server_default=text("app_tenant_id()"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Tenant(Tenanted, Base):
    """One business. `tenant_id` mirrors `id`, so the same RLS policy covers this table."""

    __tablename__ = "tenants"
    tenant_id: Mapped[uuid.UUID] = mapped_column(Computed("id", persisted=True))
    key: Mapped[str] = mapped_column(unique=True)
    name: Mapped[str]
    timezone: Mapped[str]
    profile: Mapped[dict[str, Any]]  # the pinned, validated profile snapshot (decision 11)
    digest_local_time: Mapped[time]
    digest_recipients: Mapped[list[str]] = mapped_column(server_default=EMPTY_ARRAY)
    alert_recipients: Mapped[list[str]] = mapped_column(server_default=EMPTY_ARRAY)
    phone_numbers: Mapped[list[str]] = mapped_column(server_default=EMPTY_ARRAY)
    retell_agent_id: Mapped[str | None] = mapped_column(unique=True)
    retell_llm_id: Mapped[str | None]
    status: Mapped[str] = mapped_column(server_default="active")


class Person(Tenanted, Base):
    __tablename__ = "people"
    __table_args__ = (UniqueConstraint("tenant_id", "phone_e164"),)
    name: Mapped[str]
    phone_e164: Mapped[str]
    role: Mapped[str]
    active: Mapped[bool] = mapped_column(server_default=text("true"))


class Entity(Tenanted, Base):
    __tablename__ = "entities"
    __table_args__ = (UniqueConstraint("tenant_id", "kind", "name"),)
    kind: Mapped[str]
    name: Mapped[str]
    aliases: Mapped[list[str]] = mapped_column(server_default=EMPTY_ARRAY)
    active: Mapped[bool] = mapped_column(server_default=text("true"))


class Job(Tenanted, Base):
    __tablename__ = "jobs"
    __table_args__ = (UniqueConstraint("tenant_id", "source", "external_id"),)
    external_id: Mapped[str]
    person_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("people.id"))
    title: Mapped[str]
    starts_at: Mapped[datetime | None]
    ends_at: Mapped[datetime | None]
    details: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    source: Mapped[str]


class WebhookEvent(Tenanted, Base):
    """Raw audit of each Retell event. A trigger rejects UPDATE and DELETE."""

    __tablename__ = "webhook_events"
    __table_args__ = (UniqueConstraint("event", "call_id"),)
    event: Mapped[str]
    call_id: Mapped[str]
    payload: Mapped[dict[str, Any]]


class Call(Tenanted, Base):
    """One per Retell call. A trigger makes every column but `status` fill-once."""

    __tablename__ = "calls"
    retell_call_id: Mapped[str] = mapped_column(unique=True)
    person_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("people.id"))
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id"))
    from_number: Mapped[str | None]
    to_number: Mapped[str | None]
    started_at: Mapped[datetime | None]
    ended_at: Mapped[datetime | None]
    duration_ms: Mapped[int | None]
    disconnection_reason: Mapped[str | None]
    transcript: Mapped[str | None]
    transcript_object: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(JSONB)
    retell_analysis: Mapped[dict[str, Any] | None]
    call_cost: Mapped[dict[str, Any] | None]
    status: Mapped[str] = mapped_column(server_default="received")


class Capture(Tenanted, Base):
    """The record of a call. Re-extraction inserts a new row; old rows stay."""

    __tablename__ = "captures"
    __table_args__ = (
        UniqueConstraint("tenant_id", "call_id", "extraction_version"),
        Index(
            "uq_captures_one_current",
            "tenant_id",
            "call_id",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )
    call_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("calls.id"))
    person_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("people.id"))
    job_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("jobs.id"))
    report_date: Mapped[date]
    recap_md: Mapped[str]
    record: Mapped[dict[str, Any]]
    schema_version: Mapped[str]
    extraction_version: Mapped[int]
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("captures.id"))
    is_current: Mapped[bool]


class CaptureEvent(Tenanted, Base):
    """Projection of captures.record events, written with the capture and never edited."""

    __tablename__ = "capture_events"
    capture_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("captures.id"))
    type: Mapped[str]
    subtype: Mapped[str | None]
    text: Mapped[str]
    needs_action: Mapped[bool]
    evidence_start_s: Mapped[float | None]
    evidence_end_s: Mapped[float | None]
    confidence: Mapped[float]
    occurred_on: Mapped[date]


class EventEntity(Tenanted, Base):
    __tablename__ = "event_entities"
    __table_args__ = (
        CheckConstraint("resolved = (entity_id IS NOT NULL)", name="resolved_iff_entity"),
    )
    capture_event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("capture_events.id"))
    entity_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("entities.id"))
    kind: Mapped[str]
    heard_as: Mapped[str]
    resolved: Mapped[bool]


class OpenItem(Tenanted, Base):
    """Opened by a capture. Whether it is still open is v_open_items (decision 5)."""

    __tablename__ = "open_items"
    subject_entity_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("entities.id"))
    text: Mapped[str]
    opened_on: Mapped[date]
    opened_by_capture_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("captures.id"))


class EntityCandidate(Tenanted, Base):
    """An unresolved name for the owner to confirm. Mention counts are v_entity_candidates."""

    __tablename__ = "entity_candidates"
    __table_args__ = (
        Index(
            "uq_entity_candidates_heard",
            "tenant_id",
            "kind",
            func.lower(text("heard_as")),
            unique=True,
        ),
    )
    kind: Mapped[str]
    heard_as: Mapped[str]
    first_capture_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("captures.id"))
    status: Mapped[str] = mapped_column(server_default="pending")


class QueueJob(Tenanted, Base):
    """`dedupe_key` is permanent per tenant: it is the idempotency of everything downstream."""

    __tablename__ = "queue_jobs"
    __table_args__ = (UniqueConstraint("tenant_id", "dedupe_key"),)
    kind: Mapped[str]
    payload: Mapped[dict[str, Any]]
    dedupe_key: Mapped[str]
    run_after: Mapped[datetime] = mapped_column(server_default=func.now())
    attempts: Mapped[int] = mapped_column(server_default=text("0"))
    status: Mapped[str] = mapped_column(server_default="pending")
    last_error: Mapped[str | None]
