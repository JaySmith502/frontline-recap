"""People, entities and jobs: the tenant's roster, and its CSV import.

Imports are upserts, so running one twice changes nothing. A file with a problem (a
duplicate phone, an unknown entity kind, a job for an unknown phone) is rejected whole,
before anything is written. Errors name CSV line numbers, never names or phone numbers.

roster.csv: kind,name,phone_e164,role,aliases
  kind `person` is a caller (phone_e164 and role required); any other kind is an entity kind
  from the tenant's profile. aliases are separated by `;`.
jobs.csv: external_id,phone_e164,title,starts_at,ends_at, plus any extra columns as details.
  phone_e164 (optional) must match a person; times are ISO 8601 with an offset.
"""

import csv
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from recap.db import TenantDb, tenant_scope
from recap.models import Entity, Job, Person, Tenant

E164 = r"^\+[1-9]\d{6,14}$"
PERSON = "person"
JOB_COLUMNS = ("external_id", "phone_e164", "title", "starts_at", "ends_at")


class _Row(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class PersonRow(_Row):
    name: str = Field(min_length=1)
    phone_e164: str = Field(pattern=E164)
    role: str = Field(min_length=1)


class EntityRow(_Row):
    kind: str = Field(min_length=1)
    name: str = Field(min_length=1)
    aliases: tuple[str, ...] = ()


class JobRow(_Row):
    external_id: str = Field(min_length=1)
    phone_e164: str | None = Field(default=None, pattern=E164)
    title: str = Field(min_length=1)
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None
    details: dict[str, str] = {}


class RosterError(ValueError):
    pass


def _reject_repeats(column: str, keyed: Iterable[tuple[int, str]]) -> None:
    """A key on two lines is ambiguous (which name is right?), so the whole file is refused."""
    keyed = list(keyed)
    counts = Counter(k for _, k in keyed)
    if lines := [line for line, k in keyed if counts[k] > 1]:
        raise RosterError(f"duplicate {column} on lines {lines}; nothing imported")


def _read(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]


def _parse[T: BaseModel](model: type[T], line: int, data: Mapping[str, object]) -> T:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        fields = sorted({".".join(map(str, e["loc"])) for e in exc.errors()})
        raise RosterError(f"line {line}: invalid {', '.join(fields)}") from None


def read_roster_csv(path: Path) -> tuple[list[PersonRow], list[EntityRow]]:
    people: list[tuple[int, PersonRow]] = []
    entities: list[EntityRow] = []
    for line, row in enumerate(_read(path), start=2):
        if row.get("kind") == PERSON:
            fields = {k: row.get(k, "") for k in ("name", "phone_e164", "role")}
            people.append((line, _parse(PersonRow, line, fields)))
        else:
            aliases = tuple(a.strip() for a in row.get("aliases", "").split(";") if a.strip())
            fields = {"kind": row.get("kind", ""), "name": row.get("name", ""), "aliases": aliases}
            entities.append(_parse(EntityRow, line, fields))
    _reject_repeats("phone_e164", ((line, p.phone_e164) for line, p in people))
    return [p for _, p in people], entities


def read_jobs_csv(path: Path) -> list[JobRow]:
    jobs: list[JobRow] = []
    for line, row in enumerate(_read(path), start=2):
        fields: dict[str, object] = {k: row.get(k) or None for k in JOB_COLUMNS}
        fields["details"] = {k: v for k, v in row.items() if k not in JOB_COLUMNS and v}
        jobs.append(_parse(JobRow, line, fields))
    _reject_repeats("external_id", ((i + 2, j.external_id) for i, j in enumerate(jobs)))
    return jobs


def upsert_people(db: TenantDb, rows: Sequence[PersonRow]) -> int:
    """Keyed on phone: a phone already on file updates that person instead of adding one."""
    for r in rows:
        stmt = insert(Person).values(name=r.name, phone_e164=r.phone_e164, role=r.role)
        db.execute(
            stmt.on_conflict_do_update(
                index_elements=[Person.tenant_id, Person.phone_e164],
                set_={"name": r.name, "role": r.role, "active": True},
            )
        )
    return len(rows)


def upsert_entities(db: TenantDb, rows: Sequence[EntityRow]) -> int:
    """Keyed on (kind, name). Kinds must be in the tenant's pinned profile."""
    snapshot = db.scalars(select(Tenant.profile)).one()  # RLS: only this tenant's row
    kinds = {k["key"] for k in snapshot["entity_kinds"]}
    if bad := sorted({r.kind for r in rows} - kinds):
        raise RosterError(f"entity kinds not in this tenant's profile: {bad}; nothing imported")
    for r in rows:
        stmt = insert(Entity).values(kind=r.kind, name=r.name, aliases=list(r.aliases))
        db.execute(
            stmt.on_conflict_do_update(
                index_elements=[Entity.tenant_id, Entity.kind, Entity.name],
                set_={"aliases": list(r.aliases), "active": True},
            )
        )
    return len(rows)


def upsert_jobs(db: TenantDb, rows: Sequence[JobRow], source: str = "csv") -> int:
    """Keyed on (source, external_id). A phone that matches no person rejects the batch."""
    phones = {r.phone_e164 for r in rows if r.phone_e164}
    person_ids = dict(
        db.execute(select(Person.phone_e164, Person.id).where(Person.phone_e164.in_(phones))).all()
    )
    unknown = [i + 2 for i, r in enumerate(rows) if r.phone_e164 and r.phone_e164 not in person_ids]
    if unknown:  # rows map 1:1 to CSV data lines, so i + 2 is the line number
        raise RosterError(f"phone_e164 matches no person on lines {unknown}; nothing imported")
    for r in rows:
        values = {
            "person_id": person_ids.get(r.phone_e164) if r.phone_e164 else None,
            "title": r.title,
            "starts_at": r.starts_at,
            "ends_at": r.ends_at,
            "details": r.details,
        }
        stmt = insert(Job).values(external_id=r.external_id, source=source, **values)
        db.execute(
            stmt.on_conflict_do_update(
                index_elements=[Job.tenant_id, Job.source, Job.external_id], set_=values
            )
        )
    return len(rows)


def import_roster(tid: UUID, path: Path) -> tuple[int, int]:
    people, entities = read_roster_csv(path)
    with tenant_scope(tid) as db:
        return upsert_people(db, people), upsert_entities(db, entities)


def import_jobs(tid: UUID, path: Path) -> int:
    jobs = read_jobs_csv(path)
    with tenant_scope(tid) as db:
        return upsert_jobs(db, jobs)
