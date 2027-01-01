from datetime import date
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_admin_url: str
    database_url: str

    jwt_secret_key: str = "change-this-secret-key"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 480

    as_of_date: date = date(2026, 12, 31)
    knowledge_dir: Path = Path("./erp/knowledge")

    llm_provider: str = "gemini"
    llm_model: str = "gemini-3.8-flash"
    llm_models: str = "gemini-3.8-flash,gemini-4-hydrogen,gemini-3.5-flash-lite"
    llm_api_key: str = ""
    llm_api_keys: str = ""
    llm_timeout_seconds: int = 30
    llm_max_retries: int = 2
    llm_quota_cooldown_seconds: int = 60

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def resolved_llm_api_keys(self) -> list[str]:
        raw = self.llm_api_keys or self.llm_api_key
        return [k.strip() for k in raw.split(",") if k.strip()]

    @property
    def resolved_llm_models(self) -> list[str]:
        raw = self.llm_models or self.llm_model
        return [m.strip() for m in raw.split(",") if m.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()