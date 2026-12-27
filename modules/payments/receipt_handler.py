"""Receipt screenshot and transaction reference capture handler.

Callback prefix: pay:
"""

from __future__ import annotations

import logging
import re
from typing import Any

from adapters.dynamodb import DynamoDBAdapter
from app.config import Settings
from app.models import Order, OrderStatus, ReceiptExtraction
from app.telegram_client import TelegramClient
from modules.payments.verifier import HttpPostFn, verify_and_route_payment

logger = logging.getLogger(__name__)

_PROVIDER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Telebirr", re.compile(r"\btele\s*birr\b", re.IGNORECASE)),
    ("CBE", re.compile(r"\b(?:cbe|commercial\s+bank)\b", re.IGNORECASE)),
    ("Abyssinia", re.compile(r"\b(?:abyssinia|boa)\b", re.IGNORECASE)),
    ("Awash", re.compile(r"\bawash\b", re.IGNORECASE)),
    ("Dashen", re.compile(r"\bdashen\b", re.IGNORECASE)),
    ("MPesa", re.compile(r"\bm-?pesa\b", re.IGNORECASE)),
)
_TX_REF_RE = re.compile(r"\b(?=[A-Za-z0-9_-]{8,32}\b)(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]+\b")


def _detect_image_format(raw_bytes: bytes, mime_type: str = "") -> str | None:
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "webp"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    lower_mime = mime_type.lower()
    if lower_mime == "image/png":
        return "png"
    if lower_mime in ("image/jpeg", "image/jpg"):
        return "jpeg"
    if lower_mime == "image/webp":
        return "webp"
    if lower_mime == "image/gif":
        return "gif"
    return None


def _parse_text_reference(text: str) -> ReceiptExtraction | None:
    cleaned = text.strip()
    if not cleaned:
        return None
    provider: str | None = None
    for name, pattern in _PROVIDER_PATTERNS:
        if pattern.search(cleaned):
            provider = name
            break
    ref_match = _TX_REF_RE.search(cleaned)
    if not ref_match:
        return None
    return ReceiptExtraction(
        provider=provider,
        transaction_ref=ref_match.group(0).upper(),
        is_readable=True,
        raw_notes=cleaned[:200],
    )


async def handle_receipt_submission(
    message: dict[str, Any],
    shop_id: str,
    order_id: str,
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
    settings: Settings | None = None,
    bedrock: Any | None = None,
    http_post: HttpPostFn | None = None,
) -> dict[str, Any]:
    """Download highest-res receipt photo or read transaction code for an awaiting_payment order."""
    sender_id = (message.get("from") or {}).get("id")
    if isinstance(sender_id, bool) or not isinstance(sender_id, int) or sender_id <= 0:
        return {"status": "ignored", "reason": "missing_sender_id"}

    order_row = db.get_order(shop_id, order_id)
    if not isinstance(order_row, dict):
        await telegram.send_message(sender_id, "We could not find that order.")
        return {"status": "ignored", "reason": "order_not_found"}

    if int(order_row.get("buyer_telegram_id", -1)) != sender_id:
        await telegram.send_message(sender_id, "You do not have access to that order.")
        return {"status": "ignored", "reason": "not_order_owner"}

    if str(order_row.get("status") or "") != OrderStatus.AWAITING_PAYMENT.value:
        await telegram.send_message(
            sender_id,
            f"Order {order_id} is not currently awaiting payment.",
        )
        return {"status": "ignored", "reason": "invalid_order_status"}

    order = Order.model_validate(order_row)
    text = str(message.get("text") or message.get("caption") or "").strip()

    # Check highest-res photo or document attachment first
    photos = message.get("photo")
    doc = message.get("document") if isinstance(message.get("document"), dict) else None
    file_id: str | None = None
    mime_type = ""
    if isinstance(photos, list) and photos:
        best = photos[-1]
        if isinstance(best, dict) and best.get("file_id"):
            file_id = str(best["file_id"])
            mime_type = "image/jpeg"
    elif doc and doc.get("file_id"):
        mime_type = str(doc.get("mime_type") or "").lower()
        if mime_type.startswith("image/") or mime_type == "application/pdf":
            file_id = str(doc["file_id"])

    extraction: ReceiptExtraction | None = None
    if file_id:
        if mime_type == "application/pdf":
            extraction = _parse_text_reference(text) or ReceiptExtraction(
                is_readable=False,
                raw_notes="PDF receipt attached — please review manually.",
            )
        elif bedrock is not None:
            try:
                raw_bytes = await telegram.download_file(file_id)
                img_fmt = _detect_image_format(raw_bytes, mime_type) or "jpeg"
                for attempt in range(2):
                    try:
                        raw_ext = bedrock.extract_receipt(raw_bytes, image_format=img_fmt)
                        extraction = (
                            raw_ext
                            if isinstance(raw_ext, ReceiptExtraction)
                            else ReceiptExtraction.model_validate(raw_ext)
                        )
                        break
                    except Exception as exc:
                        if attempt == 1:
                            raise exc
            except Exception as exc:
                logger.warning("Receipt OCR unavailable for order=%s: %s", order_id, exc)
                extraction = _parse_text_reference(text) or ReceiptExtraction(
                    is_readable=False,
                    raw_notes="Automatic receipt reading unavailable; sent for manual seller review.",
                )
        else:
            extraction = _parse_text_reference(text) or ReceiptExtraction(
                is_readable=False,
                raw_notes="Receipt image received; automatic reading is disabled — sent for manual review.",
            )
    else:
        extraction = _parse_text_reference(text)
        if extraction is None:
            await telegram.send_message(
                sender_id,
                "Please send a clear receipt screenshot or include your transaction reference code (e.g., Telebirr FT12345678).",
            )
            return {"status": "invalid_input"}

    return await verify_and_route_payment(
        order,
        extraction,
        db=db,
        telegram=telegram,
        settings=settings,
        receipt_photo_file_id=file_id,
        http_post=http_post,
    )
