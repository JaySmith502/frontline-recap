"""The record contract, v1.0 (spec 8.1): what `captures.record` stores.

These are trusted types. Only `extract.finalize` and `extract.to_record` build them, after
every model claim has been checked in code. Changing the shape needs a version bump and a
line in docs/DECISIONS.md.

`open_items.closed` holds open item UUIDs as strings: the v_open_items view reads that path.
"""

from datetime import date, datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from recap.profile import EventType

SCHEMA_VERSION = "1.0"


class _Trusted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class EntityRef(_Trusted):
    """A roster entity, or a name as heard. There is no way to express a guessed match."""

    kind: str
    entity_id: UUID | None
    heard_as: str
    resolved: bool

    @model_validator(mode="after")
    def _resolved_iff_id(self) -> Self:
        if self.resolved != (self.entity_id is not None):
            raise ValueError("resolved must be true exactly when entity_id is set")
        return self

    @classmethod
    def to_roster(cls, kind: str, entity_id: UUID, heard_as: str) -> Self:
        return cls(kind=kind, entity_id=entity_id, heard_as=heard_as, resolved=True)

    @classmethod
    def unresolved(cls, kind: str, heard_as: str) -> Self:
        return cls(kind=kind, entity_id=None, heard_as=heard_as, resolved=False)


class Speaker(_Trusted):
    person_id: UUID | None
    role: str
    resolved: bool


class JobRef(_Trusted):
    job_id: UUID | None
    title: str | None


class CallRef(_Trusted):
    retell_call_id: str
    duration_s: int | None
    channel: Literal["phone"] = "phone"


class Evidence(_Trusted):
    """Utterance numbers that exist in the transcript; seconds computed from word timings."""

    utterances: tuple[int, ...]
    start_s: float | None
    end_s: float | None


class Event(_Trusted):
    type: EventType
    subtype: str | None
    text: str
    needs_action: bool
    entities: tuple[EntityRef, ...]
    evidence: Evidence
    confidence: float = Field(ge=0, le=1)


class OpenedItem(_Trusted):
    item_id: UUID  # the open_items row id; a later capture closes it by listing this
    text: str
    subject: EntityRef | None
    evidence: Evidence


class OpenItems(_Trusted):
    opened: tuple[OpenedItem, ...] = ()
    closed: tuple[str, ...] = ()  # open_items ids, as strings (v_open_items reads them)


class Provenance(_Trusted):
    extraction_version: int = Field(ge=1)
    extraction_model: str
    prompt_sha: str
    retell_agent_version: int | None


class Record(_Trusted):
    capture_id: UUID
    schema_version: Literal["1.0"] = SCHEMA_VERSION
    tenant: str  # tenants.key
    profile: str  # "limo_tours@1"
    speaker: Speaker
    job: JobRef
    occurred_at: datetime  # in the tenant's time zone
    report_date: date
    call: CallRef
    recap_md: str
    events: tuple[Event, ...]
    open_items: OpenItems
    provenance: Provenance
    supersedes: UUID | None = None
