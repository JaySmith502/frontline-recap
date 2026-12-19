from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from recap import profile

PROFILES = sorted(profile.PROFILES_DIR.glob("*.yaml"))


def _raw(path: Path) -> dict[str, object]:
    return yaml.safe_load(path.read_text())


def test_profiles_exist() -> None:
    assert PROFILES, "parametrized profile tests would silently pass on an empty profiles/"


@pytest.mark.parametrize("path", PROFILES, ids=lambda p: p.stem)
def test_profile_loads_and_matches_its_file_name(path: Path) -> None:
    loaded = profile.load(path.stem)
    assert loaded.key == path.stem
    assert "demo_seed" not in loaded.snapshot()


@pytest.mark.parametrize("path", PROFILES, ids=lambda p: p.stem)
def test_snapshot_round_trips(path: Path) -> None:
    loaded = profile.load(path.stem)
    assert profile.Profile.model_validate(loaded.snapshot()) == loaded.model_copy(
        update={"demo_seed": None}
    )


@pytest.mark.parametrize("path", PROFILES, ids=lambda p: p.stem)
def test_unknown_top_level_key_is_rejected(path: Path) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        profile.Profile.model_validate({**_raw(path), "surprise": 1})


@pytest.mark.parametrize("path", PROFILES, ids=lambda p: p.stem)
def test_unknown_nested_key_is_rejected(path: Path) -> None:
    raw = _raw(path)
    agent = raw["agent"]
    assert isinstance(agent, dict)
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        profile.Profile.model_validate({**raw, "agent": {**agent, "temperature": 0.2}})


@pytest.mark.parametrize("path", PROFILES, ids=lambda p: p.stem)
def test_new_top_level_event_type_is_rejected(path: Path) -> None:
    raw = _raw(path)
    event_types = raw["event_types"]
    assert isinstance(event_types, dict)
    with pytest.raises(ValidationError, match="event_types"):
        profile.Profile.model_validate({**raw, "event_types": {**event_types, "gossip": []}})


@pytest.mark.parametrize("path", PROFILES, ids=lambda p: p.stem)
def test_alert_on_a_disabled_subtype_is_rejected(path: Path) -> None:
    raw = _raw(path)
    alerts = [{"when": {"type": "safety", "subtype": "meteor_strike"}, "action": "immediate"}]
    with pytest.raises(ValidationError, match="not enabled"):
        profile.Profile.model_validate({**raw, "alerts": alerts})
