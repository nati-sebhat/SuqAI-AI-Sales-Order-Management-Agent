"""Application configuration loaded from environment variables.


"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field

load_dotenv()


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_str(name: str, default: str = "") -> str:
    """Read an environment variable, falling back if unset or blank."""
    raw = os.getenv(name)
    if raw is None:
        return default
    stripped = raw.strip()
    return stripped if stripped else default


def _env_int(name: str, default: int) -> int:
    """Read an integer environment variable, falling back if unset or blank."""
    raw = os.getenv(name)
    if raw is None:
        return default
    stripped = raw.strip()
    if not stripped:
        return default
    return int(stripped)


class Settings(BaseModel):
    """Typed runtime configuration for SuqAI."""

    app_env: Literal["local", "aws"] = "local"

    # Telegram Bot API
    telegram_bot_token: str = ""
    telegram_webhook_secret: str = ""

    # AWS
    aws_region: str = "eu-north-1"
    s3_bucket_name: str = ""
    dynamodb_table_prefix: str = ""

    # LLM provider ("gemini" or "bedrock")
    llm_provider: Literal["gemini", "bedrock"] = "gemini"

    # Gemini API (REST over httpx)
    gemini_api_key: str = ""
    gemini_chat_model: str = "gemini-3.5-flash-lite"
    gemini_embed_model: str = "gemini-embedding-2"
    gemini_embed_dimensions: int = Field(default=768, ge=1)

    # Bedrock models
    bedrock_chat_model_id: str = "amazon.nova-lite-v1:0"
    bedrock_embed_model_id: str = "amazon.titan-embed-text-v2:0"
    bedrock_embed_dimensions: int = Field(default=512, ge=1)

    # Vector cache path
    local_vector_cache_dir: str = "./local_data/vectors"

    # Cost & rate guardrails
    daily_shop_msg_cap: int = Field(default=150, ge=1)

    # Optional external bank verification
    enable_auto_verify: bool = False
    verify_api_url: str = "https://cheki.et/api/verify"
    verify_api_key: str = ""

    log_level: str = "INFO"

    @property
    def vector_cache_dir(self) -> Path:
        """Return /tmp/suqai_vectors on AWS Lambda and local_data/vectors locally."""
        if self.app_env == "aws":
            return Path("/tmp/suqai_vectors")
        return Path(self.local_vector_cache_dir)

    def table_name(self, base_name: str) -> str:
        """Return a DynamoDB table name with optional environment prefix."""
        return f"{self.dynamodb_table_prefix}{base_name}"

    @classmethod
    def from_env(cls) -> Settings:
        """Load configuration from environment variables."""
        raw_env = _env_str("APP_ENV", "local").lower()
        app_env: Literal["local", "aws"] = "aws" if raw_env == "aws" else "local"
        gemini_api_key = _env_str("GEMINI_API_KEY", "")
        raw_provider = _env_str(
            "LLM_PROVIDER",
            "gemini" if gemini_api_key else "bedrock",
        ).lower()
        llm_provider: Literal["gemini", "bedrock"] = (
            "gemini" if raw_provider == "gemini" else "bedrock"
        )

        return cls(
            app_env=app_env,
            llm_provider=llm_provider,
            gemini_api_key=gemini_api_key,
            gemini_chat_model=_env_str("GEMINI_CHAT_MODEL", "gemini-3.5-flash-lite"),
            gemini_embed_model=_env_str("GEMINI_EMBED_MODEL", "gemini-embedding-2"),
            gemini_embed_dimensions=_env_int("GEMINI_EMBED_DIMENSIONS", 768),
            telegram_bot_token=_env_str("TELEGRAM_BOT_TOKEN", ""),
            telegram_webhook_secret=_env_str("TELEGRAM_WEBHOOK_SECRET", ""),
            aws_region=_env_str("AWS_REGION", "eu-north-1"),
            s3_bucket_name=_env_str("S3_BUCKET_NAME", ""),
            dynamodb_table_prefix=_env_str("DYNAMODB_TABLE_PREFIX", ""),
            bedrock_chat_model_id=_env_str(
                "BEDROCK_CHAT_MODEL_ID", "amazon.nova-lite-v1:0"
            ),
            bedrock_embed_model_id=_env_str(
                "BEDROCK_EMBED_MODEL_ID", "amazon.titan-embed-text-v2:0"
            ),
            bedrock_embed_dimensions=_env_int("BEDROCK_EMBED_DIMENSIONS", 512),
            local_vector_cache_dir=_env_str(
                "LOCAL_VECTOR_CACHE_DIR", "./local_data/vectors"
            ),
            daily_shop_msg_cap=_env_int("DAILY_SHOP_MSG_CAP", 150),
            enable_auto_verify=_parse_bool(os.getenv("ENABLE_AUTO_VERIFY"), False),
            verify_api_url=_env_str("VERIFY_API_URL", "https://cheki.et/api/verify"),
            verify_api_key=_env_str("VERIFY_API_KEY", ""),
            log_level=_env_str("LOG_LEVEL", "INFO").upper(),
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings.from_env()