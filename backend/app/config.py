"""Validated local configuration; environment variables are the only overrides."""
from functools import lru_cache
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class Settings(BaseModel):
    database_url: str = "sqlite:///./storage/clipforge.db"
    storage_dir: Path = Path("./storage")
    log_level: str = "INFO"
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8765, ge=1, le=65535)
    segment_seconds: int = Field(default=30, ge=2, le=300)
    min_free_gb: float = Field(default=1.0, ge=0)
    ffmpeg_path: str | None = None
    ffprobe_path: str | None = None
    source_hosts: str = ""
    allow_private_test_sources: bool = False
    whisper_model_id: str = "Systran/faster-whisper-small"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    render_preset: Literal["ultrafast", "veryfast", "medium"] = "veryfast"
    render_encoder: Literal["auto", "cpu", "nvenc"] = "auto"
    auto_render_limit: int = Field(default=10, ge=0, le=100)
    auto_highlight_limit: int = Field(default=10, ge=0, le=100)
    source_retention_days: int = Field(default=30, ge=1, le=3650)
    youtube_client_secrets_file: Path | None = None
    packaging_model: str = "qwen2.5vl:3b"
    vision_provider: Literal["ollama", "gemini"] = "gemini"
    vision_model: str = "qwen2.5vl:3b"
    gemini_model: str = "gemini-3.6-flash"
    gemini_api_key_file: Path | None = None
    gemini_scout_interval_seconds: int = Field(default=600, ge=30, le=3600)

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: str) -> str:
        if not value.startswith(("sqlite:///", "postgresql://", "postgresql+psycopg://")):
            raise ValueError("Database URL must be SQLite or PostgreSQL")
        return value

    @field_validator("api_host")
    @classmethod
    def require_loopback(cls, value: str) -> str:
        if value not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("API only binds to loopback")
        return value


@lru_cache
def get_settings() -> Settings:
    prefix = "CLIPFORGE_"
    return Settings.model_validate({
        key: os.environ[prefix + key.upper()]
        for key in Settings.model_fields
        if prefix + key.upper() in os.environ
    })

