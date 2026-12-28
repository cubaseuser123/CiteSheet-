"""Centralized app settings and logging setup."""

import logging
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Loads runtime config from environment variables or a local .env file."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    llm_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    llm_api_key: str = "stub-key"
    llm_model: str = "gemini-2.5-flash"
    llm_stub_mode: bool = True

    max_upload_mb: int = 10
    max_rows: int = 50000
    sessions_dir: Path = Path("sessions")

    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"

    sandbox_mode: str = "docker"
    sandbox_image: str = "citesheet-sandbox:latest"
    sandbox_timeout_sec: int = 15 


settings = Settings()


def setup_logging() -> None:
    """Configure readable timestamped logs across every backend module."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s : %(message)s",
    )


