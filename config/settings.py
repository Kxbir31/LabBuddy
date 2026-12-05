"""Application settings loaded from environment variables and .env."""

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_MODEL_NAME = "groq/openai/gpt-oss-20b"
DEFAULT_FALLBACK_MODEL_NAME = "groq/llama-3.3-70b-versatile"
DEFAULT_MAX_PDF_SIZE_MB = 20
DEFAULT_MIN_READABLE_CHARACTERS = 50
DEFAULT_DATABASE_PATH = "data/labbuddy.db"
DEFAULT_USER_ID = "default_user"


class Settings(BaseSettings):
    """Runtime configuration for LabBuddy."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    groq_api_key: str | None = None
    model_name: str = DEFAULT_MODEL_NAME
    fallback_model_name: str = DEFAULT_FALLBACK_MODEL_NAME
    max_pdf_size_mb: int = DEFAULT_MAX_PDF_SIZE_MB
    min_readable_characters: int = DEFAULT_MIN_READABLE_CHARACTERS
    date_day_first: bool = True
    database_path: str = DEFAULT_DATABASE_PATH
    default_user_id: str = DEFAULT_USER_ID


def get_settings() -> Settings:
    """Return a Settings instance loaded from the environment and .env."""
    return Settings()
