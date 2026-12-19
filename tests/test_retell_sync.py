"""Retell provisioning (M4) against a hand-written fake of the SDK surface it uses."""

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update

from recap import profile, retell, tenancy
from recap.db import tenant_scope
from recap.models import Tenant

BASE = "https://tunnel.example.com"
PROFILE = profile.load("limo_tours")


def make(voice: str | None = "voice_1") -> retell.Desired:
    return retell.desired(PROFILE, "Example Test Tours", BASE, voice)


@dataclass
class Version:
    llm: dict[str, Any]
    agent: dict[str, Any]
    published: bool = False


@dataclass
class FakeRetell:
    """Models what sync depends on: versions that freeze when published, and tags."""

    versions: list[Version] = field(default_factory=list)
    tags: dict[str, int] = field(default_factory=dict)
    phones: dict[str, dict[str, Any]] = field(default_factory=dict)
    created: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.llm = SimpleNamespace(create=self._llm_create, update=self._llm_update)
        self.agent = SimpleNamespace(
            create=self._agent_create,
            retrieve=self._retrieve,
            update=self._agent_update,
            create_version=self._create_version,
            publish=self._publish,
            get_root=self._get_root,
            update_root=self._update_root,
        )
        self.phone_number = SimpleNamespace(update=self._phone_update)

    def _llm_create(self, **kw: Any) -> Any:
        self.created.append("llm")
        self.versions = [Version(llm=kw, agent={})]
        return SimpleNamespace(llm_id="llm_1")

    def _agent_create(self, response_engine: dict[str, Any], **kw: Any) -> Any:
        self.created.append("agent")
        self.versions[0].agent = kw
        self.tags = {}
        return SimpleNamespace(agent_id="agent_1")

    def _retrieve(self, agent_id: str) -> Any:
        v = len(self.versions) - 1
        engine = SimpleNamespace(llm_id="llm_1", version=v)
        return SimpleNamespace(
            version=v, is_published=self.versions[v].published, response_engine=engine
        )

    def _llm_update(self, llm_id: str, *, version: int, **kw: Any) -> None:
        assert not self.versions[version].published, "a published version cannot be edited"
        self.versions[version].llm = kw

    def _agent_update(self, agent_id: str, **kw: Any) -> None:
        assert not self.versions[-1].published, "a published version cannot be edited"
        self.versions[-1].agent = {**self.versions[-1].agent, **kw}

    def _create_version(self, agent_id: str, *, base_version: int) -> None:
        self.created.append("version")
        base = self.versions[base_version]
        self.versions.append(Version(llm=dict(base.llm), agent=dict(base.agent)))

    def _publish(self, agent_id: str, *, version: int) -> None:
        self.versions[version].published = True

    def _get_root(self, agent_id: str) -> Any:
        return SimpleNamespace(tags={k: SimpleNamespace(version=v) for k, v in self.tags.items()})

    def _update_root(self, agent_id: str, *, tags: dict[str, dict[str, int]]) -> None:
        self.tags.update({k: v["version"] for k, v in tags.items()})

    def _phone_update(self, number: str, **kw: Any) -> None:
        self.phones[number] = kw


def fake(c: FakeRetell) -> Any:
    return cast(Any, c)


def test_render_prompt_fills_placeholders_and_keeps_retell_variables() -> None:
    text = retell.render_prompt(PROFILE, "Example Test Tours")
    assert "[[" not in text
    assert not text.startswith("<!--")
    assert all(c.ask in text for c in PROFILE.coverage)
    assert "{{agent_name}}" in text and "{{call_status}}" in text


def test_desired_converts_and_maps_profile_settings() -> None:
    d = make()
    assert d.agent["max_call_duration_ms"] == PROFILE.agent.max_call_minutes * 60_000
    assert d.agent["end_call_after_silence_ms"] == PROFILE.agent.end_after_silence_seconds * 1000
    assert d.agent["post_call_analysis_data"] == [
        f.model_dump() for f in PROFILE.retell_post_call_fields
    ]
    assert d.agent["webhook_url"] == f"{BASE}/retell/events"
    assert d.phone["inbound_webhook_url"] == f"{BASE}/retell/inbound"
    assert d.llm["model_config"]["primary"]["model"] == PROFILE.agent.model
    assert d.llm["default_dynamic_variables"]["business_name"] == "Example Test Tours"
    assert "voice_id" not in make(None).agent


@pytest.mark.parametrize(
    "url", ["http://localhost:8000", "https://127.0.0.1", "http://x.example.com"]
)
def test_desired_rejects_urls_retell_cannot_reach(url: str) -> None:
    with pytest.raises(ValueError, match="PUBLIC_BASE_URL"):
        retell.desired(PROFILE, "X", url, "v")


def test_desired_rejects_empty_model() -> None:
    blank = PROFILE.model_copy(update={"agent": PROFILE.agent.model_copy(update={"model": ""})})
    with pytest.raises(ValueError, match="limo_tours.yaml"):
        retell.desired(blank, "X", BASE, "v")


def test_first_sync_creates_once_and_second_sync_creates_nothing() -> None:
    c, numbers = FakeRetell(), ["+15025550100", "+15025550199"]
    ids = retell.sync(fake(c), make(), None, None, numbers)
    assert ids == ("llm_1", "agent_1")
    assert c.created == ["llm", "agent"]
    assert set(c.phones) == set(numbers)
    for n in numbers:
        bound = c.phones[n]["inbound_agents"]
        assert bound == [{"agent_id": "agent_1", "weight": 1, "agent_version": "prod"}]
        assert c.phones[n]["inbound_webhook_url"] == f"{BASE}/retell/inbound"
    assert retell.sync(fake(c), make(), *ids, numbers) == ids
    assert c.created == ["llm", "agent"]


def test_sync_after_publish_makes_one_new_version_then_edits_it() -> None:
    c = FakeRetell()
    ids = retell.sync(fake(c), make(), None, None, [])
    retell.publish(fake(c), "agent_1")
    retell.sync(fake(c), make(), *ids, [])
    retell.sync(fake(c), make(), *ids, [])
    assert c.created == ["llm", "agent", "version"]
    assert [v.published for v in c.versions] == [True, False]


def test_first_sync_needs_a_voice_and_later_syncs_do_not() -> None:
    c = FakeRetell()
    with pytest.raises(ValueError, match="--voice"):
        retell.sync(fake(c), make(None), None, None, [])
    assert c.created == []
    ids = retell.sync(fake(c), make(), None, None, [])
    retell.sync(fake(c), make(None), *ids, [])
    assert c.versions[0].agent["voice_id"] == "voice_1"


def test_publish_stages_and_promote_goes_live() -> None:
    c = FakeRetell()
    retell.sync(fake(c), make(), None, None, [])
    with pytest.raises(ValueError, match="publish first"):
        retell.promote(fake(c), "agent_1")
    assert retell.publish(fake(c), "agent_1") == 0
    assert c.tags == {"staging": 0}
    assert retell.publish(fake(c), "agent_1") == 0  # already published: no error
    assert retell.promote(fake(c), "agent_1") == 0
    assert c.tags["prod"] == 0


def test_tenant_retell_sync_stores_ids_and_repins_the_profile(
    two_tenants: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tenancy, "get_settings", lambda: SimpleNamespace(public_base_url=BASE))
    tid = two_tenants[0]
    with tenant_scope(tid) as db:
        key = db.scalars(select(Tenant.key)).one()
        stale = {**PROFILE.snapshot(), "version": 0}
        db.execute(update(Tenant).values(profile=stale, phone_numbers=["+15025550177"]))
    c = FakeRetell()
    ids = tenancy.retell_sync(key, f"voice_{uuid4().hex[:6]}", fake(c))
    with tenant_scope(tid, read_only=True) as db:
        t = db.execute(select(Tenant.retell_llm_id, Tenant.retell_agent_id, Tenant.profile)).one()
    assert (t.retell_llm_id, t.retell_agent_id) == ids
    assert t.profile["version"] == PROFILE.version
    assert "+15025550177" in c.phones
