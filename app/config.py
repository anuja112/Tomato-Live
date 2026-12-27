from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    port: int = 8000
    host: str = "0.0.0.0"
    database_url: str = "sqlite+aiosqlite:///./tomato.db"
    redis_url: str = ""
    jwt_secret: str = "dev-only-change-me"
    jwt_expire_hours: int = 24
    admin_email: str = "admin@tomato.local"
    admin_password: str = "change-me-admin"
    payment_webhook_secret: str = "whsec_aiopen_r2_test"
    webhook_tolerance_seconds: int = 300
    enable_eval_actors: bool = False
    dispatch_radius_km: float = 10.0
    offer_ttl_seconds: int = 30
    location_offline_seconds: int = 60
    dispatch_poll_ms: int = 50
    dispatch_stale_seconds: int = 20
    start_dispatch_worker: bool = True
    average_speed_kmh: float = 25.0
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"
    enable_batching: bool = True
    batch_max_pickup_km: float = 1.0
    enable_surge: bool = True
    surge_ratio: float = 1.0
    surge_radius_multiplier: float = 2.0
    rate_limit_enabled: bool = True
    rate_limit_per_minute: int = 3000
    dispatch_batch_size: int = 40

    @property
    def sqlalchemy_url(self) -> str:
        url = self.database_url
        if url.startswith("postgres://"):
            return "postgresql+asyncpg://" + url[len("postgres://") :]
        if url.startswith("postgresql://") and "+asyncpg" not in url:
            return "postgresql+asyncpg://" + url[len("postgresql://") :]
        if url.startswith("sqlite:///") and "+aiosqlite" not in url:
            return "sqlite+aiosqlite:///" + url[len("sqlite:///") :]
        return url

    @property
    def is_sqlite(self) -> bool:
        return self.sqlalchemy_url.startswith("sqlite")


@lru_cache
def get_settings() -> Settings:
    return Settings()
