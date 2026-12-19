"""`recap export`: the public read surface (docs/ARCHITECTURE.md sections 1 and 6).

JSON Lines of current v1.0 records, open items and entity candidates for one tenant. Agent
skills read this; they never get database credentials. Every read runs in one read-only
`tenant_scope`, so the export cannot write and cannot see another tenant.

Only current captures leave: a superseded capture is never read, and off-the-record content
was already dropped by `extract.finalize`. There is no transcript field to leak.

`no_caller` drops caller identity from every line: the `caller` field, `record.speaker`,
and any roster person's name in free text. The weekly-patterns skill must use it, so "no
patterns about a person" holds in code, not only in a prompt.
"""

import json
import re
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from recap.db import TenantDb, tenant_scope
from recap.models import Call, Capture, Person, Tenant

STAFF = "[staff]"
What = Literal["records", "open_items", "candidates", "profile"]


def local_today(db: TenantDb) -> date:
    return datetime.now(ZoneInfo(db.scalars(select(Tenant.timezone)).one())).date()


def _first_name(name: str | None) -> str | None:
    return name.split()[0] if name else None


def _staff_names(db: TenantDb) -> re.Pattern[str] | None:
    """Every roster person's full and first name, longest first, as whole words."""
    names = {n for full in db.scalars(select(Person.name)) for n in (full, full.split()[0])}
    if not names:
        return None
    alternatives = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    return re.compile(rf"\b(?:{alternatives})\b", re.IGNORECASE)


def _scrub(value: Any, names: re.Pattern[str] | None) -> Any:
    if names is None:
        return value
    if isinstance(value, str):
        return names.sub(STAFF, value)
    if isinstance(value, dict):
        return {k: _scrub(v, names) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v, names) for v in value]
    return value


def records(db: TenantDb, since: date, until: date, no_caller: bool = False) -> Iterator[dict]:
    """One line per call with a current capture whose report date is in [since, until]."""
    rows = db.execute(
        select(Call.retell_call_id, Capture.report_date, Capture.record, Person.name, Person.role)
        .join(Call, Call.id == Capture.call_id)
        .outerjoin(Person, Person.id == Capture.person_id)
        .where(Capture.is_current, Capture.report_date.between(since, until))
        .order_by(Capture.report_date, Call.started_at, Call.retell_call_id)
    ).all()
    names = _staff_names(db) if no_caller else None
    for r in rows:
        line: dict[str, Any] = {"call_id": r.retell_call_id, "report_date": str(r.report_date)}
        if no_caller:
            line["record"] = _scrub({k: v for k, v in r.record.items() if k != "speaker"}, names)
        else:
            first = _first_name(r.name)
            line["caller"] = {"first_name": first, "role": r.role} if first else None
            line["record"] = r.record
        yield line


_OPEN_ITEMS = text("""
    SELECT oi.id, oi.text, oi.opened_on, e.name AS subject, e.kind AS subject_kind,
           call.retell_call_id, p.name AS caller, p.role
    FROM v_open_items oi
    JOIN captures c ON c.id = oi.opened_by_capture_id
    JOIN calls call ON call.id = c.call_id
    LEFT JOIN entities e ON e.id = oi.subject_entity_id
    LEFT JOIN people p ON p.id = oi.opened_by_person_id
    ORDER BY oi.opened_on, oi.id
""")


def open_items(db: TenantDb, no_caller: bool = False) -> Iterator[dict]:
    """Every item still open (v_open_items), with its age in days at the tenant's today."""
    today = local_today(db)
    names = _staff_names(db) if no_caller else None
    for r in db.execute(_OPEN_ITEMS):
        line: dict[str, Any] = {
            "item_id": str(r.id),
            "text": r.text,
            "subject": {"kind": r.subject_kind, "name": r.subject} if r.subject else None,
            "opened_on": str(r.opened_on),
            "age_days": (today - r.opened_on).days,
            "call_id": r.retell_call_id,
        }
        if no_caller:
            line = _scrub(line, names)
        else:
            first = _first_name(r.caller)
            line["caller"] = {"first_name": first, "role": r.role} if first else None
        yield line


_CANDIDATES = text("""
    SELECT ec.id, ec.kind, ec.heard_as, ec.status, ec.mention_count,
           c.report_date, call.retell_call_id
    FROM v_entity_candidates ec
    JOIN captures c ON c.id = ec.first_capture_id
    JOIN calls call ON call.id = c.call_id
    ORDER BY c.report_date, ec.kind, ec.heard_as
""")


def candidates(db: TenantDb, no_caller: bool = False) -> Iterator[dict]:
    """Names heard that are not on the roster, with current mention counts."""
    names = _staff_names(db) if no_caller else None
    for r in db.execute(_CANDIDATES):
        yield _scrub(
            {
                "candidate_id": str(r.id),
                "kind": r.kind,
                "heard_as": r.heard_as,
                "status": r.status,
                "mention_count": r.mention_count,
                "first_report_date": str(r.report_date),
                "first_call_id": r.retell_call_id,
            },
            names,
        )


def export(
    tid: UUID,
    what: What,
    since: date | None = None,
    until: date | None = None,
    last: int | None = None,
    no_caller: bool = False,
) -> Iterator[str]:
    """JSON Lines of one kind. `last=N` means the N
    tenant-local days before today. Lines are yielded inside one read-only scope."""
    with tenant_scope(tid, read_only=True) as db:
        if what == "profile":  # the pinned snapshot the tenant runs on, not the file
            lines = [db.scalars(select(Tenant.profile)).one()]
        elif what == "open_items":
            lines = open_items(db, no_caller)
        elif what == "candidates":
            lines = candidates(db, no_caller)
        else:
            if last is not None:
                today = local_today(db)
                since, until = today - timedelta(days=last), today - timedelta(days=1)
            if since is None:
                raise ValueError("records need --since or --last")
            lines = records(db, since, until or local_today(db), no_caller)
        for line in lines:
            yield json.dumps(line, ensure_ascii=False, sort_keys=True)
