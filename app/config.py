from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration comes from environment variables (or a local .env file)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Neon: DATABASE_URL is the pooled (-pooler) URL for app traffic; DATABASE_URL_UNPOOLED is the
    # direct URL, used only for migrations.
    database_url: str = "postgresql://postgres:postgres@localhost:5435/contractguard"
    database_url_unpooled: str | None = None

    # Bearer token required on every /contracts, /diff and /ask call. Unset = open (local dev only).
    platform_api_token: str | None = None

    # Claude model used by POST /ask to write answers (credentials: ANTHROPIC_API_KEY or `ant auth login`).
    anthropic_model: str = "claude-opus-5-5"

    # Local embedding model (fastembed). Its dimension must match the vector(384) column.
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    # ONNX threads for embeddings. 1 suits small cloud instances; 0 = one per CPU core.
    embedding_threads: int = 1

    # Email alerts for breaking changes. SMTP_HOST unset = alerts are recorded but not sent.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None
    smtp_starttls: bool = True
    # Used when the affected consumer has no owner_email registered.
    alert_default_email: str | None = None

    max_body_bytes: int = 2_000_000
    log_level: str = "info"


@lru_cache
def get_settings() -> Settings:
    return Settings()
