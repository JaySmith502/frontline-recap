"""Shared fixtures. Database tests run against the compose database (`make test`)."""

from collections.abc import Iterator
from uuid import UUID, uuid4

import pytest

from recap import tenancy


@pytest.fixture
def two_tenants() -> Iterator[tuple[UUID, UUID]]:
    """Two fresh tenants on limo_tours, offboarded (every row they own deleted) afterwards."""

    def make(label: str) -> UUID:
        return tenancy.create(
            profile_key="limo_tours",
            name=f"Example Test Tours {label}",
            key=f"test-{label}-{uuid4().hex[:8]}",
            timezone="America/Kentucky/Louisville",
        )

    ids = (make("a"), make("b"))
    yield ids
    for tid in ids:
        tenancy.offboard(tid)
