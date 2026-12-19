from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select

from recap import roster
from recap.db import tenant_scope
from recap.models import Entity, Job, Person

HEADER = "kind,name,phone_e164,role,aliases\n"


def _csv(tmp_path: Path, body: str, header: str = HEADER) -> Path:
    path = tmp_path / "roster.csv"
    path.write_text(header + body)
    return path


def test_duplicate_phone_in_one_file_is_rejected_with_line_numbers(tmp_path: Path) -> None:
    path = _csv(
        tmp_path,
        "person,Dana Whitfield,+15025550101,driver,\n"
        "stop,Copper Run Distillery,,,Copper Run\n"
        "person,Dana W,+15025550101,driver,\n",
    )
    with pytest.raises(roster.RosterError, match=r"duplicate phone_e164 on lines \[2, 4\]") as e:
        roster.read_roster_csv(path)
    assert "+1502" not in str(e.value) and "Dana" not in str(e.value)


def test_bad_phone_names_the_line_not_the_value(tmp_path: Path) -> None:
    path = _csv(tmp_path, "person,Dana Whitfield,502-555-0101,driver,\n")
    with pytest.raises(roster.RosterError, match="line 2: invalid phone_e164") as e:
        roster.read_roster_csv(path)
    assert "502" not in str(e.value)


def test_entity_rows_split_aliases(tmp_path: Path) -> None:
    path = _csv(tmp_path, "stop,Rickhouse No. 9,,,Rickhouse Nine; the Rickhouse\n")
    people, entities = roster.read_roster_csv(path)
    assert people == []
    assert entities[0].aliases == ("Rickhouse Nine", "the Rickhouse")


def test_reimport_with_a_known_phone_updates_instead_of_duplicating(
    two_tenants: tuple[UUID, UUID], tmp_path: Path
) -> None:
    a, _ = two_tenants
    roster.import_roster(a, _csv(tmp_path, "person,Dana Whitfield,+15025550101,driver,\n"))
    roster.import_roster(a, _csv(tmp_path, "person,Dana Whitfield,+15025550101,lead driver,\n"))
    with tenant_scope(a) as db:
        rows = db.execute(select(Person.phone_e164, Person.role)).all()
    assert rows == [("+15025550101", "lead driver")]


def test_same_phone_in_two_tenants_is_two_people(
    two_tenants: tuple[UUID, UUID], tmp_path: Path
) -> None:
    for tid in two_tenants:
        roster.import_roster(tid, _csv(tmp_path, "person,Dana Whitfield,+15025550101,driver,\n"))
    for tid in two_tenants:
        with tenant_scope(tid) as db:
            assert len(db.scalars(select(Person.id)).all()) == 1


def test_entity_kind_outside_the_profile_is_rejected(
    two_tenants: tuple[UUID, UUID], tmp_path: Path
) -> None:
    a, _ = two_tenants
    path = _csv(tmp_path, "spaceship,Hollow Creek Rocket,,,\n")
    with pytest.raises(roster.RosterError, match="spaceship"):
        roster.import_roster(a, path)
    with tenant_scope(a) as db:
        assert db.scalars(select(Entity.id)).all() == []


def test_jobs_import_links_by_phone_and_rejects_unknown_phones(
    two_tenants: tuple[UUID, UUID], tmp_path: Path
) -> None:
    a, _ = two_tenants
    roster.import_roster(a, _csv(tmp_path, "person,Dana Whitfield,+15025550101,driver,\n"))
    jobs = tmp_path / "jobs.csv"
    header = "external_id,phone_e164,title,starts_at,ends_at,group_size\n"
    jobs.write_text(header + "T-1,+15025550101,Distillery loop,2026-12-17T10:00:00-05:00,,12\n")
    assert roster.import_jobs(a, jobs) == 1
    assert roster.import_jobs(a, jobs) == 1  # idempotent
    with tenant_scope(a) as db:
        (job,) = db.scalars(select(Job)).all()
        assert job.person_id is not None and job.details == {"group_size": "12"}

    jobs.write_text(header + "T-2,+15025559999,Unknown driver,,,\n")
    with pytest.raises(roster.RosterError, match=r"matches no person on lines \[2\]"):
        roster.import_jobs(a, jobs)
