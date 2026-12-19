import pytest
from pydantic import ValidationError

from recap.api import create_app
from recap.settings import Settings, get_settings

DB = "postgresql+psycopg://recap:x@localhost/recap"


def test_prod_with_signature_bypass_is_refused() -> None:
    with pytest.raises(ValidationError, match="DEV_SKIP_SIGNATURE"):
        Settings(database_url=DB, app_env="prod", dev_skip_signature=True)


def test_dev_with_signature_bypass_is_allowed() -> None:
    assert Settings(database_url=DB, app_env="dev", dev_skip_signature=True).dev_skip_signature


def test_prod_without_bypass_is_allowed() -> None:
    settings = Settings(database_url=DB, app_env="prod", dev_skip_signature=False)
    assert settings.app_env == "prod"


def test_api_refuses_to_start_with_prod_and_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("DEV_SKIP_SIGNATURE", "1")
    get_settings.cache_clear()
    try:
        with pytest.raises(ValidationError, match="DEV_SKIP_SIGNATURE"):
            create_app()
    finally:
        get_settings.cache_clear()
