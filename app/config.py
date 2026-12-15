from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

_CONFIG_FILE = Path(__file__).resolve().parent.parent / "config.yaml"


class LoggingSettings(BaseSettings):
    level: str = "INFO"
    loki_enabled: bool = False
    loki_url: str = "http://localhost:3100/loki/api/v1/push"
    loki_labels: dict[str, str] = {}


class StorageClientSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    endpoint_url: str = "http://localhost:9000"
    public_endpoint_url: str = "http://localhost:9000"
    access_key: str = ""
    secret_key: str = ""
    region: str = "us-east-1"
    presign_expiry_seconds: int = 900
    max_file_bytes: int = 10 * 1024 * 1024


class LLMSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    api_key: str = ""
    model: str = "gpt-4o-mini"
    fallback_model: str = "gpt-4o-mini"
    max_tokens: int = 1000
    temperature: float = 0.3
    monthly_budget_usd: float = 50.0
    cache_ttl_hours: int = 24
    enabled: bool = True


class AnalyticsSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    buffer_size: int = 100
    flush_interval_seconds: int = 5
    aggregation_enabled: bool = True
    retention_days: int | None = None  # None = forever
    daily_aggregation_enabled: bool = True
    daily_aggregation_hour: int = 2  # UTC hour to run daily aggregation (0-23)


class VietQrSettings(BaseSettings):
    """VietQR.vn API access, its callback login and the receiving account."""

    model_config = SettingsConfigDict(extra="ignore")

    enabled: bool = False
    # Sandbox by default; production is https://api.vietqr.org
    endpoint: str = "https://dev.vietqr.org"
    # Issued by VietQR.vn for calls we make to them.
    username: str = ""
    password: str = ""
    # Chosen by us and given to VietQR.vn for calls they make to us.
    callback_username: str = ""
    callback_password: str = ""
    # Receiving account, also used for the static QR on manual bank transfers.
    bank_code: str = ""
    bank_account: str = ""
    account_name: str = ""


DEMO_ECOMMERCE_PRICES: dict[str, int] = {
    # Mirrors Nexa-FE packages/cms/.../ecommerce/data/ecommerceCatalogue.ts, used
    # by the admin demo storefront. Public orders are priced from the site's own
    # published product records; these prices apply only to a site that has no
    # product records at all.
    "p-ly-gom": 320_000,
    "p-den-may": 680_000,
    "p-khay-go": 250_000,
    "p-binh-hoa": 390_000,
    "p-tham-len": 1_250_000,
    "p-nen-thom": 180_000,
    "p-gio-may": 220_000,
    "p-coc-su": 150_000,
}


class EcommerceSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    prices: dict[str, int] = Field(default_factory=lambda: dict(DEMO_ECOMMERCE_PRICES))
    free_shipping_threshold: int = Field(default=500_000, ge=0)
    shipping_fee: int = Field(default=30_000, ge=0)


class Settings(BaseSettings):
    # Nested settings are overridable via the "__" delimiter, e.g.
    # STORAGE__ENDPOINT_URL, LOGGING__LEVEL.
    model_config = SettingsConfigDict(env_nested_delimiter="__")

    # Application
    app_name: str = "Nexa-Client-BE"
    app_env: str = "development"
    app_debug: bool = False
    app_host: str = "0.0.0.0"
    app_port: int = 8002

    rate_limit_storage_uri: str = "memory://"

    # PocketBase (IDP)
    pocketbase_url: str = "https://your-pocketbase-instance.example.com"
    pocketbase_auth_collection: str = "users"

    pocketbase_admin_email: str = ""
    pocketbase_admin_password: str = ""
    pocketbase_timeout: float = 10.0
    pocketbase_max_retries: int = 3
    pocketbase_retry_backoff: float = 0.5

    # Test credentials
    test_identity: str = ""
    test_password: str = ""

    # CORS
    allowed_origins: str = "http://localhost:3000"

    # Site deployment
    site_base_domain: str = "promotiem.shop"

    # Cloudflare
    cloudflare_api_token: str = ""
    cloudflare_account_id: str = ""
    cloudflare_zone_id: str = ""
    cloudflare_timeout: float = 30.0
    cloudflare_max_retries: int = 3
    cloudflare_retry_backoff: float = 1.0

    # Logging
    logging: LoggingSettings = LoggingSettings()

    # Storage (RustFS / S3)
    storage: StorageClientSettings = StorageClientSettings()

    # LLM (AI)
    llm: LLMSettings = LLMSettings()

    # Analytics
    analytics: AnalyticsSettings = AnalyticsSettings()

    # VietQR.vn payments
    vietqr: VietQrSettings = VietQrSettings()

    # Public ecommerce checkout pricing
    ecommerce: EcommerceSettings = EcommerceSettings()

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        **kwargs: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        sources: list = [kwargs["init_settings"], kwargs["env_settings"]]
        if _CONFIG_FILE.exists():
            sources.append(
                YamlConfigSettingsSource(settings_cls, yaml_file=_CONFIG_FILE)
            )
        return tuple(sources)

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]

    @property
    def is_development(self) -> bool:
        return self.app_env == "development"


@lru_cache
def get_settings() -> Settings:
    return Settings()
