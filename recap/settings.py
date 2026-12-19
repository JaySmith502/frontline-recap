"""Environment -> one validated, frozen Settings object.

Every process (api, worker, cli) builds Settings, so the prod + signature-bypass rule
lives here and nowhere else.
"""

from functools import lru_cache
from typing import Literal, Self

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", frozen=True)

    app_env: Literal["dev", "prod"] = "dev"
    public_base_url: str = "http://localhost:8000"
    database_url: str  # must be a non-superuser role; see db.assert_rls_effective
    retell_api_key: SecretStr = SecretStr("")
    anthropic_api_key: SecretStr = SecretStr("")
    extraction_model: str = ""
    admin_token: SecretStr = SecretStr("")  # reserved; no admin HTTP API in v1
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from: str = ""
    delivery_mode: Literal["log", "smtp"] = "log"
    dev_skip_signature: bool = False

    @model_validator(mode="after")
    def _refuse_unsafe_prod(self) -> Self:
        if self.app_env == "prod" and self.dev_skip_signature:
            raise ValueError("DEV_SKIP_SIGNATURE=1 is not allowed when APP_ENV=prod")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # pyright: ignore[reportCallIssue]  # fields come from the environment
