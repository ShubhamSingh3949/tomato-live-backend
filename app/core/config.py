import os
from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "Tomato Live Backend"
    app_version: str = "1.0.0"
    environment: Literal["development", "test", "production"] = "development"
    debug: bool = False
    log_level: str = "INFO"

    # Database & Redis
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/tomato_live"
    database_url_pooled: str | None = None
    postgres_url: str | None = None
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_recycle: int = 1800
    redis_url: str = "redis://localhost:6379/0"
    upstash_redis_url: str | None = None

    # Security
    jwt_secret: str = "dev-only-change-me-in-production-tomato-live-secret-key"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60 * 24

    # Webhook
    webhook_secret: str = "whsec_aiopen_r2_test"
    webhook_tolerance_seconds: int = 300

    # Evaluator
    eval_enabled: bool = True

    # Dispatch & Tracking
    dispatch_search_radius_km: float = 15.0
    dispatch_offer_ttl_seconds: int = 30
    dispatch_max_attempts: int = 10
    rider_offline_after_seconds: int = 60
    eta_avg_speed_kmh: float = 25.0
    eta_pickup_buffer_minutes: float = 4.0
    eta_prep_default_minutes: float = 12.0

    # Worker & Queue
    rq_queue_name: str = "dispatch"
    worker_poll_interval_seconds: float = 1.0
    worker_heartbeat_ttl_seconds: int = 30
    outbox_batch_size: int = 50
    outbox_max_attempts: int = 10

    # SSE (kept safely below Vercel Hobby 300s Function maxDuration so clients reconnect cleanly)
    sse_poll_interval_seconds: float = 1.0
    sse_heartbeat_seconds: float = 15.0
    sse_max_duration_seconds: float = 240.0

    # CORS
    cors_origins: str = "*"

    # Rate Limiting (requests per minute per client IP on sensitive endpoints)
    rate_limit_enabled: bool = True
    rate_limit_default_per_minute: int = 600
    rate_limit_location_per_minute: int = 120

    # Auto-create tables on startup (only intended for quick local SQLite/dev; prod uses Alembic)
    auto_create_tables: bool = False

    # Optional external LLM key (not required; support endpoint is strictly grounded deterministically)
    openai_api_key: str | None = None

    @property
    def is_vercel(self) -> bool:
        return os.getenv("VERCEL") == "1"

    @property
    def effective_redis_url(self) -> str:
        """Prefer REDIS_URL; fall back to UPSTASH_REDIS_URL if explicitly provided by Marketplace."""
        if self.redis_url and self.redis_url != "redis://localhost:6379/0":
            return self.redis_url.strip()
        if self.upstash_redis_url:
            return self.upstash_redis_url.strip()
        return self.redis_url.strip()

    @property
    def normalized_database_url(self) -> str:
        """Normalize postgres:// or postgresql:// URLs to psycopg v3 while preserving query params (e.g. sslmode)."""
        raw = self.database_url.strip()
        if raw == "postgresql+psycopg://postgres:postgres@localhost:5432/tomato_live":
            if self.database_url_pooled:
                raw = self.database_url_pooled.strip()
            elif self.postgres_url:
                raw = self.postgres_url.strip()
        if raw.startswith("postgres://"):
            return raw.replace("postgres://", "postgresql+psycopg://", 1)
        if raw.startswith("postgresql://") and "+psycopg" not in raw and "+asyncpg" not in raw:
            return raw.replace("postgresql://", "postgresql+psycopg://", 1)
        return raw

    @property
    def cors_origin_list(self) -> list[str]:
        if self.cors_origins.strip() == "*":
            return ["*"]
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
