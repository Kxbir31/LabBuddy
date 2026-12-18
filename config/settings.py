"""Application settings loaded from environment variables and .env."""

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_MODEL_NAME = "groq/openai/gpt-oss-20b"
DEFAULT_FALLBACK_MODEL_NAME = "groq/openai/gpt-oss-120b"
DEFAULT_MAX_PDF_SIZE_MB = 20
DEFAULT_MIN_READABLE_CHARACTERS = 50
DEFAULT_DATABASE_PATH = "data/labbuddy.db"
DEFAULT_USER_ID = "default_user"
DEFAULT_LLM_REQUEST_TIMEOUT_SECONDS = 25.0
DEFAULT_LLM_MAX_RETRIES = 2
DEFAULT_LLM_RETRY_BASE_DELAY_SECONDS = 0.5
DEFAULT_LLM_RETRY_MAX_DELAY_SECONDS = 8.0
DEFAULT_CHAT_TURN_TIMEOUT_SECONDS = 45.0
DEFAULT_EXPLANATION_TIMEOUT_SECONDS = 60.0


class Settings(BaseSettings):
    """Runtime configuration for LabBuddy."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    groq_api_key: str | None = None
    model_name: str = DEFAULT_MODEL_NAME
    fallback_model_name: str = DEFAULT_FALLBACK_MODEL_NAME
    max_pdf_size_mb: int = DEFAULT_MAX_PDF_SIZE_MB
    min_readable_characters: int = DEFAULT_MIN_READABLE_CHARACTERS
    date_day_first: bool = True
    database_path: str = DEFAULT_DATABASE_PATH
    default_user_id: str = DEFAULT_USER_ID
    llm_request_timeout_seconds: float = DEFAULT_LLM_REQUEST_TIMEOUT_SECONDS
    llm_max_retries: int = DEFAULT_LLM_MAX_RETRIES
    llm_retry_base_delay_seconds: float = DEFAULT_LLM_RETRY_BASE_DELAY_SECONDS
    llm_retry_max_delay_seconds: float = DEFAULT_LLM_RETRY_MAX_DELAY_SECONDS
    chat_turn_timeout_seconds: float = DEFAULT_CHAT_TURN_TIMEOUT_SECONDS
    explanation_timeout_seconds: float = DEFAULT_EXPLANATION_TIMEOUT_SECONDS


def get_settings() -> Settings:
    """Return a Settings instance loaded from the environment and .env."""
    return Settings()
