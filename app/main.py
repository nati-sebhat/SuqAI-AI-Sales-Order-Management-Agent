"""FastAPI application, AWS Lambda Mangum handler, and local long-polling loop.


"""

from __future__ import annotations

import asyncio
import hmac
import logging
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from mangum import Mangum

from adapters.dynamodb import DynamoDBAdapter
from app.config import Settings, get_settings
from app.router import route_update
from app.webedit import build_router
from app.telegram_client import TelegramClient

settings: Settings = get_settings()
logging.basicConfig(level=getattr(logging, settings.log_level, logging.INFO))
# Keep httpx/httpcore out of INFO/DEBUG logs so bot tokens in Telegram URLs are not logged.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

app = FastAPI(title="SuqAI Bot API", version="0.1.0")

_db: DynamoDBAdapter | None = None
_telegram: TelegramClient | None = None
_ai_clients_ready: bool = False
_ai: Any | None = None
_vector_store: Any | None = None
_embed_fn: Any | None = None


def _build_clients(cfg: Settings) -> tuple[DynamoDBAdapter, TelegramClient]:
    db = DynamoDBAdapter(
        region_name=cfg.aws_region,
        table_prefix=cfg.dynamodb_table_prefix,
    )
    telegram = TelegramClient(bot_token=cfg.telegram_bot_token)
    return db, telegram


def _get_clients(cfg: Settings) -> tuple[DynamoDBAdapter, TelegramClient]:
    """Lazily reuse DynamoDB and Telegram clients across warm Lambda invocations."""
    global _db, _telegram
    if _db is None or _telegram is None:
        _db, _telegram = _build_clients(cfg)
    return _db, _telegram


def _build_ai_clients(cfg: Settings) -> tuple[Any | None, Any | None, Any | None]:
    """Build the configured LLM adapter (Gemini or Bedrock), S3 vector store, and embed_fn."""
    ai: Any | None = None
    if cfg.llm_provider == "gemini":
        if cfg.gemini_api_key:
            from adapters.gemini import GeminiAdapter

            ai = GeminiAdapter(
                api_key=cfg.gemini_api_key,
                chat_model_id=cfg.gemini_chat_model,
                embed_model_id=cfg.gemini_embed_model,
                embed_dimensions=cfg.gemini_embed_dimensions,
            )
        else:
            logger.warning("LLM_PROVIDER=gemini but GEMINI_API_KEY is empty; AI features disabled.")
    else:
        from adapters.bedrock import BedrockAdapter

        ai = BedrockAdapter(
            region_name=cfg.aws_region,
            chat_model_id=cfg.bedrock_chat_model_id,
            embed_model_id=cfg.bedrock_embed_model_id,
            embed_dimensions=cfg.bedrock_embed_dimensions,
        )

    vector_store: Any | None = None
    if cfg.s3_bucket_name:
        from adapters.s3_vectors import S3VectorAdapter

import utils.transport
import utils.session
        vector_store = S3VectorAdapter(
            bucket_name=cfg.s3_bucket_name,
            cache_dir=cfg.vector_cache_dir,
            region_name=cfg.aws_region,
        )
    else:
        logger.warning("S3_BUCKET_NAME is empty; vector indexing and semantic search disabled.")

    embed_fn = ai.embed_text if ai is not None else None
    return ai, vector_store, embed_fn


def _get_ai_clients(cfg: Settings) -> tuple[Any | None, Any | None, Any | None]:
    """Lazily reuse AI and vector clients across warm Lambda invocations."""
    global _ai_clients_ready, _ai, _vector_store, _embed_fn
    if not _ai_clients_ready:
        _ai, _vector_store, _embed_fn = _build_ai_clients(cfg)
        _ai_clients_ready = True
    return _ai, _vector_store, _embed_fn


app.include_router(build_router(lambda: _get_clients(settings)[0], lambda: _get_ai_clients(settings), settings.telegram_bot_token,
                                lambda: _get_clients(settings)[1]))


@app.get("/health")
async def health() -> dict[str, Any]:
    """Liveness check for AWS Lambda Function URL and local development."""
    return {
        "status": "ok",
        "app_env": settings.app_env,
        "auto_verify": settings.enable_auto_verify,
    }


@app.post("/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, Any]:
    """Receive Telegram Bot API webhook updates on AWS Lambda."""
    if settings.app_env == "aws" and not settings.telegram_webhook_secret:
        logger.error("TELEGRAM_WEBHOOK_SECRET must be set when APP_ENV=aws.")
        raise HTTPException(
            status_code=500,
            detail="Webhook secret is not configured.",
        )

    if settings.telegram_webhook_secret:
        provided = (x_telegram_bot_api_secret_token or "").encode("utf-8")
        expected = settings.telegram_webhook_secret.encode("utf-8")
        if not hmac.compare_digest(provided, expected):
            raise HTTPException(status_code=403, detail="Invalid webhook secret token.")

    try:
        update = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.") from None

    if not isinstance(update, dict):
        raise HTTPException(status_code=400, detail="Update payload must be a JSON object.")

    db, telegram = _get_clients(settings)
    ai, vector_store, embed_fn = _get_ai_clients(settings)
    try:
        result = await route_update(
            update=update,
            settings=settings,
            db=db,
            telegram=telegram,
            bedrock=ai,
            vector_store=vector_store,
            embed_fn=embed_fn,
        )
    except Exception:
        logger.exception("Unhandled error while processing update_id=%s", update.get("update_id"))
        return {"ok": False, "error": "internal_error"}
    return {"ok": True, **result}


# AWS Lambda entrypoint (lifespan="off" is required for stateless Lambda execution)
handler = Mangum(app, lifespan="off")


async def run_local_polling() -> None:
    """Poll Telegram updates locally when APP_ENV=local."""
    if settings.app_env != "local":
        raise RuntimeError("Local polling is only intended when APP_ENV=local.")

    db, telegram = _get_clients(settings)
    ai, vector_store, embed_fn = _get_ai_clients(settings)
    bot_username = await telegram.get_bot_username()
    logger.info(
        "Starting local long polling for @%s (llm=%s, ai=%s, vectors=%s)",
        bot_username,
        settings.llm_provider,
        ai is not None,
        vector_store is not None,
    )

    offset: int | None = None
    while True:
        try:
            updates = await telegram.get_updates(offset=offset, timeout=25)
            for update in updates:
                update_id = update.get("update_id")
                # Advance offset before routing so one broken update cannot loop forever locally.
                if isinstance(update_id, int):
                    offset = update_id + 1
                await route_update(
                    update=update,
                    settings=settings,
                    db=db,
                    telegram=telegram,
                    bedrock=ai,
                    vector_store=vector_store,
                    embed_fn=embed_fn,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error in local polling loop; retrying in 3s.")
            await asyncio.sleep(3)


if __name__ == "__main__":
    asyncio.run(run_local_polling())