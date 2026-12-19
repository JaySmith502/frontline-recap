"""Profiles: a business type's vocabulary and agent tuning, as YAML data (spec section 6).

Open vocabulary (entity kinds, subtypes, coverage keys, alert rules) is data that code only
compares against. Closed vocabulary is the enums below: a YAML that needs a new value fails
validation instead of half-working. Every model forbids unknown keys.

A tenant runs on the snapshot pinned in `tenants.profile` (decision 11), never on the file.
"""

from collections.abc import Sequence
from datetime import time
from enum import StrEnum
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from recap.roster import PERSON, EntityRow, PersonRow

PROFILES_DIR = Path(__file__).resolve().parent.parent / "profiles"


class EventType(StrEnum):
    JOB_FACT = "job_fact"
    PROBLEM = "problem"
    CUSTOMER_SIGNAL = "customer_signal"
    EQUIPMENT = "equipment"
    STAFFING = "staffing"
    SAFETY = "safety"
    MARKET_INTEL = "market_intel"
    IDEA = "idea"
    FOLLOW_UP = "follow_up"


class SectionKey(StrEnum):
    NEEDS_DECISION = "needs_decision"
    WHAT_HAPPENED = "what_happened"
    FOLLOW_UPS = "follow_ups"
    OPEN_ITEMS = "open_items"
    NEW_NAMES = "new_names"
    COVERAGE = "coverage"


class Trigger(StrEnum):
    AFTER_JOB = "after_job"
    END_OF_DAY = "end_of_day"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Caller(_Strict):
    role: str
    trigger: Trigger
    target_minutes: int = Field(gt=0)
    job_noun: str


class Agent(_Strict):
    name: str
    voice_id: str
    language: str
    model: str
    max_call_minutes: int = Field(gt=0)
    end_after_silence_seconds: int = Field(gt=0)
    responsiveness: float = Field(ge=0, le=1)
    interruption_sensitivity: float = Field(ge=0, le=1)
    enable_backchannel: bool


class Opener(_Strict):
    with_job: str
    without_job: str


class CoverageItem(_Strict):
    key: str
    ask: str


class EntityKind(_Strict):
    key: str
    label: str


class AlertWhen(_Strict):
    type: EventType
    subtype: str | None = None


class AlertRule(_Strict):
    when: AlertWhen
    action: Literal["immediate"]


class DigestConfig(_Strict):
    local_time: time
    sections: tuple[SectionKey, ...]
    lead_with: EventType


class PostCallField(_Strict):
    name: str
    type: str  # Retell's allowed field types are checked when M4 syncs the agent
    description: str


class DemoTenant(_Strict):
    name: str
    timezone: str
    digest_recipients: tuple[str, ...] = ()
    alert_recipients: tuple[str, ...] = ()
    retell_agent_id: str | None = None  # fictional; `recap retell sync` sets the real one
    phone_numbers: tuple[str, ...] = ()


class DemoSeed(_Strict):
    """Fictional data for `recap seed`. Never part of a tenant's pinned snapshot."""

    tenant: DemoTenant
    people: tuple[PersonRow, ...] = ()
    entities: tuple[EntityRow, ...] = ()


def _repeats(values: Sequence[str]) -> set[str]:
    return {v for v in values if values.count(v) > 1}


class Profile(_Strict):
    key: str
    version: int = Field(ge=1)
    description: str
    caller: Caller
    agent: Agent
    opener: Opener
    coverage: tuple[CoverageItem, ...]
    entity_kinds: tuple[EntityKind, ...]
    event_types: dict[EventType, tuple[str, ...]]  # a type left out is switched off
    alerts: tuple[AlertRule, ...] = ()
    digest: DigestConfig
    retell_post_call_fields: tuple[PostCallField, ...] = ()
    demo_seed: DemoSeed | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        kinds = [k.key for k in self.entity_kinds]
        problems = [
            f"repeated {name}: {sorted(dupes)}"
            for name, values in (
                ("entity kind", kinds),
                ("coverage key", [c.key for c in self.coverage]),
                ("digest section", list(self.digest.sections)),
            )
            if (dupes := _repeats(values))
        ]
        if PERSON in kinds:
            problems.append("entity kind 'person' is reserved for callers in roster.csv")
        for rule in self.alerts:
            subtypes = self.event_types.get(rule.when.type)
            if subtypes is None or (rule.when.subtype and rule.when.subtype not in subtypes):
                problems.append(f"alert on {rule.when.type}/{rule.when.subtype} is not enabled")
        if self.digest.lead_with not in self.event_types:
            problems.append(f"digest.lead_with {self.digest.lead_with} is not enabled")
        if self.demo_seed and (bad := {e.kind for e in self.demo_seed.entities} - set(kinds)):
            problems.append(f"demo_seed entity kinds not in entity_kinds: {sorted(bad)}")
        if problems:
            raise ValueError("; ".join(problems))
        return self

    def is_alerting(self, type: EventType, subtype: str | None) -> bool:
        """True if an event of this type and subtype raises an immediate alert."""
        return any(r.when.type == type and r.when.subtype in (None, subtype) for r in self.alerts)

    def snapshot(self) -> dict[str, object]:
        """What `tenants.profile` stores: the validated profile minus the demo data."""
        return self.model_dump(mode="json", exclude={"demo_seed"})


def load_path(path: Path) -> Profile:
    return Profile.model_validate(yaml.safe_load(path.read_text()))


def load(key: str) -> Profile:
    profile = load_path(PROFILES_DIR / f"{key}.yaml")
    if profile.key != key:
        raise ValueError(f"profiles/{key}.yaml declares key {profile.key!r}")
    return profile
