from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration comes from environment variables prefixed with PAYRELAY_.

    Secrets are SecretStr so they never leak into logs, reprs or error pages.
    """

    model_config = SettingsConfigDict(env_prefix="PAYRELAY_", env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./payrelay.db"
    redis_url: str = "redis://localhost:6379/0"
    broker_url: str = "amqp://guest:guest@localhost:5672//"

    provider_base_url: str = "http://localhost:9000"
    provider_timeout_seconds: float = 5.0
    callback_url: str = "http://localhost:8000/v1/callbacks/provider"
    callback_secret: SecretStr = SecretStr("dev-only-secret")

    idempotency_ttl_seconds: int = 24 * 3600
    status_cache_ttl_seconds: int = 3600

    submit_max_retries: int = 5
    retry_backoff_base_seconds: float = 2.0
    retry_backoff_max_seconds: float = 60.0
    stuck_payment_after_seconds: int = 300

    log_level: str = "INFO"

    # Operator dashboard (http://localhost:8000/). Change the password in .env.
    dashboard_username: str = "admin"
    dashboard_password: SecretStr = SecretStr("payrelay")
    dashboard_session_hours: int = 8


@lru_cache
def get_settings() -> Settings:
    return Settings()
