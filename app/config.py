"""Application configuration loaded via Pydantic Settings."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed environment settings for the Jushuitan assistant backend."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Runtime environment
    app_env: str = "dev"
    app_host: str = "0.0.0.0"
    app_port: int = 8000

    # Database
    database_url: str = "sqlite:///./data/jushuitan_assistant.db"

    # App JWT authentication
    jwt_secret_key: str = "change-me-in-production"
    jwt_access_expire_minutes: int = 120
    jwt_refresh_expire_days: int = 14

    # Read-only MCP authentication (isolated from App JWT)
    mcp_api_key: str = "change-me-mcp-readonly-key"

    # Initial admin bootstrap (only used when users table is empty)
    bootstrap_admin_username: str = "admin"
    bootstrap_admin_password: str = "change-me-admin-password"

    # Jushuitan Open Platform
    jst_base_url: str = "https://openapi.jushuitan.com"
    jst_app_key: str = ""
    jst_app_secret: str = ""
    jst_access_token: str = ""
    jst_refresh_token: str = ""
    jst_rate_limit_qps: float = 4.0
    jst_webhook_token: str = ""

    # Default business parameters (overridable via system_settings)
    default_release_label: str = "APP_PASS"
    default_low_stock_threshold: int = 5
    default_supplier_overdue_hours: int = 24

    # Sync window & runtime toggles
    sync_initial_order_days: int = 14
    sync_initial_sku_days: int = 30
    dev_mock_mode: bool = False
    scheduler_enabled: bool = True


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings (call cache_clear() in tests when overriding env)."""
    return Settings()
