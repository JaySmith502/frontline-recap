"""Tenants: creation, the pinned profile snapshot, and the cross-tenant lookups.

One of only two modules allowed to use `system_scope` (the other is queue.py). Everything
else reaches the database through `tenant_scope`.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo

import yaml
from sqlalchemy import CursorResult, any_, delete, insert, select, text, update

from recap import log, profile, retell, roster
from recap.db import system_scope, tenant_scope
from recap.models import Base, Tenant
from recap.settings import get_settings

DEMO_PROFILE = "limo_tours"
SECOND_DEMO = Path(__file__).resolve().parent.parent / "fixtures" / "demo_second_tenant.yaml"


class UnknownTenant(LookupError):
    pass


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def by_key(key: str) -> UUID | None:
    with system_scope() as db:
        return db.scalars(select(Tenant.id).where(Tenant.key == key)).one_or_none()


def by_agent(agent_id: str) -> UUID | None:
    """The active tenant whose Retell agent this is. Call events resolve the tenant here."""
    with system_scope() as db:
        return db.scalars(
            select(Tenant.id).where(Tenant.retell_agent_id == agent_id, Tenant.status == "active")
        ).one_or_none()


def by_number(to_number: str) -> UUID | None:
    """The active tenant that owns this phone number. The inbound webhook resolves here."""
    with system_scope() as db:
        # ponytail: sequential scan of tenants; add a GIN index on phone_numbers past ~1k tenants
        return db.scalars(
            select(Tenant.id).where(
                any_(Tenant.phone_numbers) == to_number, Tenant.status == "active"
            )
        ).one_or_none()


@dataclass(frozen=True)
class Active:
    """What the scheduler needs to know about a tenant."""

    id: UUID
    timezone: str
    agent_id: str | None


def active() -> list[Active]:
    """Every active tenant. The worker's scheduler walks this list once a minute."""
    with system_scope() as db:
        rows = db.execute(
            select(Tenant.id, Tenant.timezone, Tenant.retell_agent_id).where(
                Tenant.status == "active"
            )
        ).all()
    return [Active(r.id, r.timezone, r.retell_agent_id) for r in rows]


def agent_of(tid: UUID) -> str | None:
    with tenant_scope(tid, read_only=True) as db:
        return db.scalars(select(Tenant.retell_agent_id)).one()


def require(key: str) -> UUID:
    if (tid := by_key(key)) is None:
        raise UnknownTenant(f"no tenant with key {key!r}")
    return tid


def create(
    *,
    profile_key: str,
    name: str,
    timezone: str,
    key: str | None = None,
    digest_recipients: Sequence[str] = (),
    alert_recipients: Sequence[str] = (),
    phone_numbers: Sequence[str] = (),
) -> UUID:
    """Pins the profile's current snapshot. Only `recap retell sync` re-pins it."""
    ZoneInfo(timezone)  # raises on an unknown IANA zone
    if bad := [n for n in phone_numbers if not re.fullmatch(roster.E164, n)]:
        raise ValueError(f"not E.164: {len(bad)} phone number(s)")
    pinned = profile.load(profile_key)
    with system_scope() as db:
        tid = db.execute(
            insert(Tenant)
            .values(
                key=key or slug(name),
                name=name,
                timezone=timezone,
                profile=pinned.snapshot(),
                digest_local_time=pinned.digest.local_time,
                digest_recipients=list(digest_recipients),
                alert_recipients=list(alert_recipients),
                phone_numbers=list(phone_numbers),
            )
            .returning(Tenant.id)
        ).scalar_one()
    log.info("tenant.created", tenant_id=tid, profile=pinned.key, profile_version=pinned.version)
    return tid


def seed_demo(profile_key: str, demo: profile.DemoSeed) -> UUID:
    """Get-or-create the demo tenant, then upsert its roster. Safe to run any number of times."""
    t = demo.tenant
    tid = by_key(slug(t.name)) or create(
        profile_key=profile_key,
        name=t.name,
        timezone=t.timezone,
        digest_recipients=t.digest_recipients,
        alert_recipients=t.alert_recipients,
    )
    with tenant_scope(tid) as db:
        if t.retell_agent_id or t.phone_numbers:  # fictional IDs the fixtures post with
            db.execute(
                update(Tenant).values(
                    retell_agent_id=t.retell_agent_id, phone_numbers=list(t.phone_numbers)
                )
            )
        roster.upsert_people(db, demo.people)
        roster.upsert_entities(db, demo.entities)
    return tid


def seed() -> list[UUID]:
    """Every profile's demo tenant, plus a second limo_tours one for isolation checks."""
    demos = [profile.load(p.stem) for p in sorted(profile.PROFILES_DIR.glob("*.yaml"))]
    second = profile.DemoSeed.model_validate(yaml.safe_load(SECOND_DEMO.read_text()))
    return [seed_demo(p.key, p.demo_seed) for p in demos if p.demo_seed] + [
        seed_demo(DEMO_PROFILE, second)
    ]


IMMUTABLE = ("calls", "webhook_events")


def offboard(tid: UUID) -> dict[str, int]:
    """Delete every row the tenant owns, the tenant last. Irreversible; export first.

    The raw tables reject DELETE. As their owner, switch those triggers off inside this one
    transaction; DDL is transactional, so no other session ever sees them off.
    """
    deleted: dict[str, int] = {}
    with system_scope() as db:
        for table in IMMUTABLE:
            db.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER USER"))
        for table in reversed(Base.metadata.sorted_tables):
            result = db.execute(delete(table).where(table.c.tenant_id == tid))
            count = cast(CursorResult[Any], result).rowcount
            if count:
                deleted[table.name] = count
        for table in IMMUTABLE:
            db.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER USER"))
    log.info("tenant.offboarded", tenant_id=tid, rows=sum(deleted.values()))
    return deleted


def _agent_id(key: str) -> str:
    if (agent_id := agent_of(require(key))) is None:
        raise UnknownTenant(f"tenant {key!r} has no Retell agent; run `recap retell sync`")
    return agent_id


def retell_sync(key: str, voice_id: str | None, client: retell.Retell) -> tuple[str, str]:
    """Push the current profile file to Retell, then re-pin the snapshot. The only re-pin."""
    tid = require(key)
    with tenant_scope(tid, read_only=True) as db:
        t = db.scalars(select(Tenant)).one()
        name, numbers = t.name, t.phone_numbers
        llm_id, agent_id = t.retell_llm_id, t.retell_agent_id
        profile_key = t.profile["key"]
    fresh = profile.load(profile_key)
    voice = voice_id or fresh.agent.voice_id
    d = retell.desired(fresh, name, get_settings().public_base_url, voice)
    llm_id, agent_id = retell.sync(client, d, llm_id, agent_id, numbers)  # no transaction open
    with tenant_scope(tid) as db:
        db.execute(
            update(Tenant).values(
                retell_llm_id=llm_id,
                retell_agent_id=agent_id,
                profile=fresh.snapshot(),
                digest_local_time=fresh.digest.local_time,
            )
        )
    log.info(
        "retell.synced",
        tenant_id=tid,
        agent_id=agent_id,
        llm_id=llm_id,
        profile_version=fresh.version,
    )
    return llm_id, agent_id


def retell_publish(key: str, client: retell.Retell) -> int:
    return retell.publish(client, _agent_id(key))


def retell_promote(key: str, client: retell.Retell) -> int:
    return retell.promote(client, _agent_id(key))
