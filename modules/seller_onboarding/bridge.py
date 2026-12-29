"""Adapter bridge connecting PR #11 seller_onboarding classes to SuqAI adapters.

Also handles channel_sync approval callbacks (ing:ok / ing:no) and
import-draft text edit commands without modifying SetupFlow or BatchImporter.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from adapters.dynamodb import DynamoDBAdapter
from adapters.s3_vectors import S3VectorAdapter
from app.seller_shop import resolve_selected_shop, shop_is_owned_by
from app.telegram_client import TelegramAPIError, TelegramClient
from modules.channel_sync.sync import attach_order_button, get_shop_by_channel

logger = logging.getLogger(__name__)

_DRAFT_EDIT_RE = re.compile(
    r"^\s*(?:all\s+stock\s+\d+|remove\s+\d+|\d+\s+(?:price|stock|name)\s+.+?)\s*$",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, Decimal)):
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _normalize_timestamp(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        return datetime.fromtimestamp(int(value), tz=timezone.utc).isoformat()
    return _utc_now_iso()


def _normalize_pending(record: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(record, dict):
        return None
    normalized = dict(record)
    ttl_val = _coerce_int(normalized.get("ttl"))
    if ttl_val is not None:
        normalized["ttl"] = ttl_val
    return normalized


def _normalize_payment_accounts(raw_accounts: Any) -> list[dict[str, str]]:
    if not isinstance(raw_accounts, list):
        return []
    normalized: list[dict[str, str]] = []
    for entry in raw_accounts:
        if not isinstance(entry, dict):
            continue
        provider = str(entry.get("provider") or "").strip()
        raw_num = entry.get("account_number") if entry.get("account_number") is not None else entry.get("number")
        raw_holder = (
            entry.get("account_holder_name")
            if entry.get("account_holder_name") is not None
            else entry.get("holder")
        )
        account_number = str(raw_num or "").strip()
        account_holder_name = str(raw_holder or "").strip()
        if provider and account_number and account_holder_name:
            normalized.append(
                {
                    "provider": provider,
                    "account_number": account_number,
                    "account_holder_name": account_holder_name,
                }
            )
    return normalized


async def safe_answer_callback(
    telegram: TelegramClient,
    callback_id: str,
    *,
    text: str | None = None,
    show_alert: bool = False,
) -> None:
    if not callback_id:
        return
    try:
        await telegram.answer_callback_query(
            callback_id,
            text=text,
            show_alert=show_alert,
        )
    except TelegramAPIError as exc:
        logger.debug("answer_callback_query failed (id=%s): %s", callback_id, exc)


async def _edit_or_send(
    telegram: TelegramClient,
    chat_id: int,
    message_id: int | None,
    text: str,
    reply_markup: dict[str, Any] | None = None,
) -> None:
    if message_id is not None:
        try:
            await telegram.edit_message_text(chat_id, message_id, text, reply_markup=reply_markup)
            return
        except TelegramAPIError as exc:
            if "message is not modified" in str(exc).lower():
                return
            logger.debug("edit_message_text failed (chat=%s msg=%s): %s", chat_id, message_id, exc)
    await telegram.send_message(chat_id, text, reply_markup=reply_markup)


class DynamoDBPortAdapter:
    """Async adapter implementing modules.seller_onboarding.ports.Database."""

    def __init__(
        self,
        db: DynamoDBAdapter,
        *,
        updated_at_overrides: dict[str, str] | None = None,
    ) -> None:
        self._db = db
        self._updated_at_overrides = updated_at_overrides if updated_at_overrides is not None else {}

    async def get_shop_by_owner(self, owner_id: int) -> dict[str, Any] | None:
        return self._db.get_shop_by_owner(owner_id)

    async def list_shops_by_owner(self, owner_id: int) -> list[dict[str, Any]]:
        return self._db.list_shops_by_owner(owner_id)

    async def get_shop_by_id(self, shop_id: str) -> dict[str, Any] | None:
        return self._db.get_shop(shop_id)

    async def get_shop_by_channel(self, channel_id: int) -> dict[str, Any] | None:
        return get_shop_by_channel(self._db, channel_id)

    async def save_shop(self, shop: dict[str, Any]) -> None:
        item = dict(shop)
        shop_id = str(item.get("shop_id") or "").strip()
        if not shop_id:
            raise ValueError("shop must include a non-empty 'shop_id'.")
        if "payment_accounts" in item:
            item["payment_accounts"] = _normalize_payment_accounts(item["payment_accounts"])

        synced_ts = self._updated_at_overrides.pop(shop_id, None)
        item["updated_at"] = synced_ts or _normalize_timestamp(item.get("updated_at"))
        self._db.put_shop(item)

        channel_id = item.get("channel_id")
        if item.get("status") == "live" and isinstance(channel_id, int) and not isinstance(channel_id, bool):
            self._db.put_shop(
                {
                    "shop_id": f"CHANNEL#{channel_id}",
                    "target_shop_id": shop_id,
                    "updated_at": item["updated_at"],
                }
            )

    async def get_product(self, shop_id: str, product_id: str) -> dict[str, Any] | None:
        return self._db.get_product(shop_id, product_id)

    async def put_product(self, product: dict[str, Any]) -> None:
        item = dict(product)
        item["updated_at"] = _normalize_timestamp(item.get("updated_at"))
        self._db.put_product(item)

    async def get_pending(self, action_id: str) -> dict[str, Any] | None:
        return _normalize_pending(self._db.get_pending_action(action_id))

    async def create_pending(self, action_id: str, data: dict[str, Any]) -> bool:
        item = dict(data)
        item["action_id"] = action_id
        return self._db.create_pending_action_if_absent(item)

    async def append_pending_item(self, action_id: str, item: dict[str, Any]) -> dict[str, Any]:
        updated = self._db.append_pending_item(action_id, item)
        return _normalize_pending(updated) or {}

    async def update_pending(self, action_id: str, fields: dict[str, Any]) -> None:
        self._db.update_pending_action(action_id, fields)

    async def save_pending(self, action_id: str, data: dict[str, Any]) -> None:
        item = dict(data)
        item["action_id"] = action_id
        self._db.put_pending_action(item)

    async def pop_pending(self, action_id: str) -> dict[str, Any] | None:
        return _normalize_pending(self._db.pop_pending_action(action_id))


class S3VectorPortAdapter:
    """Async adapter implementing ports.VectorStore with merge-by-id and Bedrock-off tolerance."""

    def __init__(
        self,
        db: DynamoDBAdapter,
        *,
        vector_store: S3VectorAdapter | None = None,
        embed_fn: Callable[[str], list[float]] | None = None,
        updated_at_overrides: dict[str, str] | None = None,
    ) -> None:
        self._db = db
        self._vector_store = vector_store
        self._embed_fn = embed_fn
        self._updated_at_overrides = updated_at_overrides if updated_at_overrides is not None else {}

    async def save_chunks(self, shop_id: str, chunks: list[dict[str, Any]]) -> None:
        if not chunks:
            return
        if self._vector_store is None or self._embed_fn is None:
            logger.info("Skipping vector indexing for shop=%s (vector_store/embed_fn not wired).", shop_id)
            return

        embedded_updates: dict[str, dict[str, Any]] = {}
        for chunk in chunks:
            if not isinstance(chunk, dict):
                continue
            chunk_id = str(chunk.get("id") or "").strip()
            text = str(chunk.get("text") or "").strip()
            if not chunk_id or not text:
                continue
            try:
                embedding = chunk.get("embedding")
                if embedding is None:
                    embedding = self._embed_fn(text)
            except Exception as exc:
                logger.warning(
                    "Embedding failed for shop=%s chunk=%s; skipping vector sync: %s",
                    shop_id,
                    chunk_id,
                    exc,
                )
                return
            embedded_updates[chunk_id] = {**chunk, "id": chunk_id, "text": text, "embedding": list(embedding)}

        if not embedded_updates:
            return

        merged: dict[str, dict[str, Any]] = {}
        existing_payload = self._vector_store._load_payload(shop_id, shop_updated_at=None)
        if isinstance(existing_payload, dict) and isinstance(existing_payload.get("chunks"), list):
            for existing in existing_payload["chunks"]:
                if isinstance(existing, dict) and existing.get("id"):
                    merged[str(existing["id"])] = existing
        merged.update(embedded_updates)

        updated_at = _utc_now_iso()
        self._vector_store.save_chunks(shop_id, list(merged.values()), updated_at)
        self._updated_at_overrides[shop_id] = updated_at

        shop = self._db.get_shop(shop_id)
        if isinstance(shop, dict):
            synced_shop = dict(shop)
            synced_shop["updated_at"] = updated_at
            self._db.put_shop(synced_shop)


def build_ports(
    db: DynamoDBAdapter,
    *,
    vector_store: S3VectorAdapter | None = None,
    embed_fn: Callable[[str], list[float]] | None = None,
) -> tuple[DynamoDBPortAdapter, S3VectorPortAdapter]:
    """Create paired DB and VectorStore port adapters sharing Shops.updated_at sync state."""
    overrides: dict[str, str] = {}
    return (
        DynamoDBPortAdapter(db, updated_at_overrides=overrides),
        S3VectorPortAdapter(
            db,
            vector_store=vector_store,
            embed_fn=embed_fn,
            updated_at_overrides=overrides,
        ),
    )


async def handle_channel_sync_callback(
    callback_query: dict[str, Any],
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
    vector_store: S3VectorAdapter | None = None,
    embed_fn: Callable[[str], list[float]] | None = None,
) -> None:
    """Handle channel_sync approval callbacks (ing:ok:<action_id> / ing:no:<action_id>)."""
    callback_id = str(callback_query.get("id") or "")
    data = str(callback_query.get("data") or "")
    sender_id = _coerce_int((callback_query.get("from") or {}).get("id"))
    message = callback_query.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id") or sender_id
    raw_msg_id = message.get("message_id")
    message_id = raw_msg_id if isinstance(raw_msg_id, int) and not isinstance(raw_msg_id, bool) else None

    parts = data.split(":", 2)
    if len(parts) != 3 or parts[1] not in ("ok", "no") or not parts[2]:
        await safe_answer_callback(telegram, callback_id, text="Invalid action.", show_alert=True)
        return
    action, action_id = parts[1], parts[2]

    if sender_id is None or sender_id <= 0:
        await safe_answer_callback(telegram, callback_id, text="Invalid user.", show_alert=True)
        return

    pending = _normalize_pending(db.get_pending_action(action_id))
    if pending is None:
        await safe_answer_callback(telegram, callback_id, text="This draft expired or was already handled.", show_alert=True)
        return
    shop_id = str(pending.get("shop_id") or "")
    shop = db.get_shop(shop_id) if shop_id else None
    selected_shop = resolve_selected_shop(db, sender_id)
    if (
        not shop_is_owned_by(shop, sender_id)
        or not isinstance(selected_shop, dict)
        or str(selected_shop.get("shop_id") or "") != shop_id
        or _coerce_int(pending.get("actor_telegram_id")) != sender_id
    ):
        await safe_answer_callback(telegram, callback_id, text="You cannot manage this draft.", show_alert=True)
        return

    claimed = _normalize_pending(db.pop_pending_action(action_id))
    if claimed is None or str(claimed.get("shop_id") or "") != shop_id:
        await safe_answer_callback(telegram, callback_id, text="This draft was already handled.", show_alert=True)
        return

    if action == "no":
        await safe_answer_callback(telegram, callback_id, text="Draft ignored.")
        if chat_id is not None:
            await _edit_or_send(telegram, int(chat_id), message_id, "Ignored — channel post draft discarded.")
        return

    payload = claimed.get("payload") if isinstance(claimed.get("payload"), dict) else {}
    raw_product = payload.get("product")
    if payload.get("source") != "channel_sync" or not isinstance(raw_product, dict):
        await safe_answer_callback(telegram, callback_id, text="Invalid channel draft payload.", show_alert=True)
        return

    product = dict(raw_product)
    product["shop_id"] = shop_id
    product_id = str(product.get("product_id") or "").strip()
    if not product_id:
        await safe_answer_callback(telegram, callback_id, text="Draft is missing product_id.", show_alert=True)
        return
    product["updated_at"] = _utc_now_iso()
    db.put_product(product)

    _, vec_port = build_ports(db, vector_store=vector_store, embed_fn=embed_fn)
    name = str(product.get("name") or product_id)
    description = str(product.get("description") or "")
    await vec_port.save_chunks(
        shop_id,
        [
            {
                "id": f"prod-{product_id}",
                "type": "product",
                "product_id": product_id,
                "text": f"{name}\n{description}".strip(),
            }
        ],
    )

    button_note = ""
    channel_id = _coerce_int(payload.get("channel_id"))
    channel_msg_id = _coerce_int(payload.get("message_id"))
    if channel_id is not None and channel_msg_id is not None:
        try:
            await attach_order_button(
                channel_id,
                channel_msg_id,
                shop_id,
                product_id,
                telegram=telegram,
            )
            button_note = "\nOrder button attached to the channel post."
        except (TelegramAPIError, ValueError) as exc:
            logger.warning("attach_order_button failed for shop=%s prod=%s: %s", shop_id, product_id, exc)
            button_note = "\nSaved to catalog, but I could not attach the channel button (check admin permissions)."

    await safe_answer_callback(telegram, callback_id, text="Published to catalog.")
    if chat_id is not None:
        action_label = "Updated" if payload.get("is_edit") else "Published"
        await _edit_or_send(
            telegram,
            int(chat_id),
            message_id,
            f"{action_label}: {name}{button_note}",
        )


async def handle_import_text_edit(
    shop_id: str,
    seller_telegram_id: int,
    text: str,
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
    vector_store: S3VectorAdapter | None = None,
    embed_fn: Callable[[str], list[float]] | None = None,
) -> bool:
    """Handle batch-import edit commands (e.g. '2 price 950', 'remove 2')."""
    if not _DRAFT_EDIT_RE.match(text or ""):
        return False

    shop = db.get_shop(shop_id)
    if not isinstance(shop, dict) or shop.get("status") == "setup":
        return False

    from .batch_importer import BatchImporter
    from .parser import parse_product

    db_port, vec_port = build_ports(db, vector_store=vector_store, embed_fn=embed_fn)
    importer = BatchImporter(telegram, db_port, vec_port, parse_product)
    return await importer.on_text(shop, seller_telegram_id, text)
