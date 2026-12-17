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


class Settings(BaseModel):
    """Typed runtime configuration for SuqAI."""

    app_env: Literal["local", "aws"] = "local"

    # Telegram Bot API
    telegram_bot_token: str = ""
    telegram_webhook_secret: str = ""

    # AWS
    aws_region: str = "us-east-1"
    s3_bucket_name: str = "suqai-data-dev"
    dynamodb_table_prefix: str = ""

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
        raw_env = os.getenv("APP_ENV", "local").strip().lower()
        app_env: Literal["local", "aws"] = "aws" if raw_env == "aws" else "local"

        return cls(
            app_env=app_env,
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_webhook_secret=os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip(),
            aws_region=os.getenv("AWS_REGION", "us-east-1").strip(),
            s3_bucket_name=os.getenv("S3_BUCKET_NAME", "suqai-data-dev").strip(),
            dynamodb_table_prefix=os.getenv("DYNAMODB_TABLE_PREFIX", "").strip(),
            bedrock_chat_model_id=os.getenv(
                "BEDROCK_CHAT_MODEL_ID", "amazon.nova-lite-v1:0"
            ).strip(),
            bedrock_embed_model_id=os.getenv(
                "BEDROCK_EMBED_MODEL_ID", "amazon.titan-embed-text-v2:0"
            ).strip(),
            bedrock_embed_dimensions=int(os.getenv("BEDROCK_EMBED_DIMENSIONS", "512")),
            local_vector_cache_dir=os.getenv(
                "LOCAL_VECTOR_CACHE_DIR", "./local_data/vectors"
            ).strip(),
            daily_shop_msg_cap=int(os.getenv("DAILY_SHOP_MSG_CAP", "150")),
            enable_auto_verify=_parse_bool(os.getenv("ENABLE_AUTO_VERIFY"), False),
            verify_api_url=os.getenv(
                "VERIFY_API_URL", "https://cheki.et/api/verify"
            ).strip(),
            verify_api_key=os.getenv("VERIFY_API_KEY", "").strip(),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings.from_env()
