"""Hybrid payment verification (duplicate blocking, optional auto-verify, seller fallback).

Callback prefix: pay:
  - pay:ok:<action_id>  Approve payment and mark order paid
  - pay:no:<action_id>  Reject payment and reopen order as awaiting_payment
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from adapters.dynamodb import DynamoDBAdapter
from app.config import Settings, get_settings
from app.models import Order, OrderStatus, PendingAction, ReceiptExtraction
from app.seller_shop import resolve_selected_shop, shop_is_owned_by
from app.telegram_client import TelegramAPIError, TelegramClient
from modules.orders.fulfillment import send_seller_order_card

logger = logging.getLogger(__name__)

_PAYMENT_REVIEW_TTL_SECONDS = 7 * 24 * 3600  # 7 days so seller buttons stay valid
_NON_DIGIT_RE = re.compile(r"\D+")
_ET_INTL_PHONE_RE = re.compile(r"^251([79]\d{8})$")
_ET_LOCAL_PHONE_RE = re.compile(r"^0([79]\d{8})$")
_VERIFIED_STATUSES = {"verified", "success", "paid", "confirmed"}

HttpPostFn = Callable[[str, dict[str, Any], dict[str, str]], Awaitable[dict[str, Any]]]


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


def _to_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip().replace(",", ""))
        return dec if dec.is_finite() else None
    except (TypeError, ValueError, InvalidOperation):
        return None


def _format_etb(value: Any) -> str:
    dec = _to_decimal(value)
    if dec is None:
        return "N/A"
    if dec == dec.to_integral_value():
        return f"{int(dec):,}"
    return f"{dec:,.2f}"


def _normalize_account(raw: str | None) -> str:
    if not raw:
        return ""
    digits = _NON_DIGIT_RE.sub("", raw)
    m_intl = _ET_INTL_PHONE_RE.match(digits)
    if m_intl:
        return "0" + m_intl.group(1)
    m_local = _ET_LOCAL_PHONE_RE.match(digits)
    if m_local:
        return "0" + m_local.group(1)
    return digits


def _normalize_provider(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = re.sub(r"\s+", " ", raw.strip()).upper()
    aliases = {
        "BANK OF ABYSSINIA": "ABYSSINIA",
        "BOA": "ABYSSINIA",
        "COMMERCIAL BANK OF ETHIOPIA": "CBE",
        "TELE BIRR": "TELEBIRR",
        "M-PESA": "MPESA",
    }
    return aliases.get(cleaned, cleaned)


def _masked_match(receiver_account: str, account_digits: str) -> bool:
    """True if a masked number like 1********6789 fits the shop's account."""
    masked = re.sub(r"[\s\-]", "", receiver_account)
    if not re.fullmatch(r"\d*[*xX•]+\d+", masked):
        return False
    start, end = re.split(r"[*xX•]+", masked)
    return len(end) >= 4 and account_digits.startswith(start) and account_digits.endswith(end)


def _receiver_matches_shop(
    shop: dict[str, Any] | None,
    provider_norm: str,
    receiver_account: str | None,
) -> bool | None:
    """Return True on match, False on mismatch, or None when insufficient info to compare."""
    if not isinstance(shop, dict) or not receiver_account:
        return None
    expected_accounts = shop.get("payment_accounts")
    if not isinstance(expected_accounts, list) or not expected_accounts:
        return None

    target_digits = _normalize_account(receiver_account)
    if not target_digits:
        return None

    for acct in expected_accounts:
        if not isinstance(acct, dict):
            continue
        raw_num = (
            acct.get("account_number")
            if acct.get("account_number") is not None
            else acct.get("number")
        )
        acct_digits = _normalize_account(str(raw_num or ""))
        if not acct_digits:
            continue
        acct_provider = _normalize_provider(str(acct.get("provider") or ""))
        digits_match = acct_digits == target_digits or _masked_match(receiver_account, acct_digits)
        exact = acct_digits == target_digits
        masked_bank = "*" in receiver_account and len(target_digits) >= 5
        if digits_match and (exact or masked_bank or not provider_norm or not acct_provider or acct_provider == provider_norm):
            return True
    return False


def _verified_receiver(shop: dict[str, Any] | None, provider: str, data: dict[str, Any]) -> bool:
    """True only if the verifier's own data names one of the shop's accounts."""
    accounts = (shop or {}).get("payment_accounts") or []
    holders = {" ".join(str(a.get("account_holder_name") or "").lower().split()) for a in accounts} - {""}
    for key, value in data.items():
        low = key.lower()
        if not value or not any(w in low for w in ("receiver", "credited", "recipient")):
            continue
        if "name" in low and " ".join(str(value).lower().split()) in holders:
            return True
        if _receiver_matches_shop(shop, provider, str(value)):
            return True
    return False


async def _default_http_post(
    url: str,
    json_payload: dict[str, Any],
    headers: dict[str, str],
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(url, json=json_payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}


async def _safe_answer(
    telegram: TelegramClient,
    callback_id: str,
    *,
    text: str | None = None,
    show_alert: bool = False,
) -> None:
    if not callback_id:
        return
    try:
        await telegram.answer_callback_query(callback_id, text=text, show_alert=show_alert)
    except TelegramAPIError as exc:
        logger.debug("answer_callback_query failed for pay: %s", exc)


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


_CAPTION_LIMIT = 1024  # Telegram's maximum for a photo or file caption


async def _send_with_proof(
    telegram: TelegramClient,
    chat_id: int,
    file_id: str | None,
    text: str,
    reply_markup: dict[str, Any] | None = None,
) -> None:
    """Send the buyer's receipt with the details as its caption; plain text if that fails."""
    if file_id:
        # A receipt sent "as a file" cannot be re-sent as a photo, so try both.
        for name in ("send_photo", "send_document"):
            send = getattr(telegram, name, None)
            if send is None:
                continue
            try:
                await send(chat_id, file_id, caption=text[:_CAPTION_LIMIT], reply_markup=reply_markup)
                return
            except Exception as exc:
                logger.warning("%s of receipt failed for chat=%s: %s", name, chat_id, exc)
    await telegram.send_message(chat_id, text, reply_markup=reply_markup)


async def _close_review_card(
    telegram: TelegramClient,
    chat_id: int,
    message_id: int | None,
    message: dict[str, Any],
    status: str,
) -> None:
    """Show the decision on the review card, keeping the receipt and its details."""
    caption = message.get("caption")
    if caption and message_id is not None:
        keep = str(caption)[: _CAPTION_LIMIT - len(status) - 2]
        try:
            await telegram.edit_message_caption(chat_id, message_id, f"{keep}\n\n{status}")
            return
        except Exception as exc:
            logger.debug("edit_message_caption failed (chat=%s): %s", chat_id, exc)
    await _edit_or_send(telegram, chat_id, message_id, status)


def _format_seller_review_card(
    order: Order,
    extraction: ReceiptExtraction,
    currency: str,
    *,
    amount_match: bool | None,
    receiver_match: bool | None,
    auto_verify_note: str | None = None,
) -> str:
    lines = [
        f"Payment Review Required — Order {order.order_id}",
        f"Buyer: {order.buyer_name} ({order.buyer_phone})",
        f"Expected Total: {_format_etb(order.total_amount)} {currency}",
        "",
    ]
    if extraction.provider or extraction.transaction_ref:
        lines.append(f"Provider: {extraction.provider or 'Unknown'}")
        lines.append(f"Reference: {extraction.transaction_ref or 'Not extracted'}")
    if extraction.amount is not None:
        status_tag = "MATCH" if amount_match else "MISMATCH"
        lines.append(f"Receipt Amount: {_format_etb(extraction.amount)} {currency} ({status_tag})")
        if extraction.service_fee:
            lines.append(f"Service Fee: {_format_etb(abs(extraction.service_fee))} {currency}")
    else:
        lines.append("Receipt Amount: Not extracted (verify manually)")
    if extraction.receiver_account:
        recv_tag = "MATCH" if receiver_match is True else ("MISMATCH" if receiver_match is False else "CHECK")
        lines.append(f"Receiver Account: {extraction.receiver_account} ({recv_tag})")
    if extraction.receiver_name:
        lines.append(f"Receiver Name: {extraction.receiver_name}")
    if extraction.raw_notes:
        lines.append(f"Note: {extraction.raw_notes[:240]}")
    if auto_verify_note:
        lines.append(f"Auto-verify: {auto_verify_note}")
    lines.append("")
    lines.append("Check your bank/wallet app before tapping Approve Payment.")
    return "\n".join(lines)


async def _finalize_paid_order(
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
    shop_id: str,
    order_id: str,
    buyer_telegram_id: int | None,
    owner_telegram_id: int | None,
    provider_ref_key: str | None,
    payment_status: str,
    reviewed_by: int | None,
) -> bool:
    transitioned = db.update_order_status(
        shop_id,
        order_id,
        OrderStatus.PAID.value,
        expected_status=OrderStatus.PAYMENT_REVIEW.value,
    )
    if not transitioned:
        return False

    if provider_ref_key:
        try:
            db.update_payment_status(provider_ref_key, payment_status, reviewed_by=reviewed_by)
        except Exception as exc:
            logger.warning("update_payment_status failed for %s: %s", provider_ref_key, exc)

    try:
        await send_seller_order_card(shop_id, order_id, db=db, telegram=telegram)
    except Exception as exc:
        logger.warning("send_seller_order_card failed for %s/%s: %s", shop_id, order_id, exc)
        if owner_telegram_id is not None:
            await telegram.send_message(owner_telegram_id, f"Order {order_id} is now marked PAID.")

    if buyer_telegram_id is not None:
        await telegram.send_message(
            buyer_telegram_id,
            f"Payment confirmed for order {order_id}! The seller has been notified to prepare your order.",
        )
    return True

def _can_resubmit(old: dict[str, Any] | None, order: Order) -> bool:
    """A rejected reference may be sent again, but only for the same order and buyer."""
    return (
        old is not None
        and old.get("status") == "rejected"
        and old.get("shop_id") == order.shop_id
        and old.get("order_id") == order.order_id
        and _coerce_int(old.get("buyer_telegram_id")) == order.buyer_telegram_id
    )

async def verify_and_route_payment(
    order: Order,
    extraction: ReceiptExtraction,
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
    settings: Settings | None = None,
    receipt_photo_file_id: str | None = None,
    http_post: HttpPostFn | None = None,
) -> dict[str, Any]:
    """Validate reference uniqueness, amount, and receiver; auto-verify or forward to seller."""
    if not isinstance(order, Order):
        order = Order.model_validate(order)
    if not isinstance(extraction, ReceiptExtraction):
        extraction = ReceiptExtraction.model_validate(extraction)

    cfg = settings if settings is not None else get_settings()
    shop = db.get_shop(order.shop_id)
    currency = str(shop.get("currency") or "ETB") if isinstance(shop, dict) else "ETB"
    owner_id = _coerce_int(shop.get("owner_telegram_id")) if isinstance(shop, dict) else None

    live_order = db.get_order(order.shop_id, order.order_id)
    if not isinstance(live_order, dict):
        return {"status": "ignored", "reason": "order_not_found"}
    if str(live_order.get("status") or "") != OrderStatus.AWAITING_PAYMENT.value:
        await telegram.send_message(
            order.buyer_telegram_id,
            f"Order {order.order_id} is no longer awaiting payment.",
        )
        return {"status": "ignored", "reason": "invalid_order_status"}

    provider_norm = _normalize_provider(extraction.provider)
    tx_ref_norm = (extraction.transaction_ref or "").strip().upper()
    # A pasted reference without a provider name must still be blocked from reuse,
    # so it is keyed under UNKNOWN instead of skipping the duplicate guard.
    dedup_provider = provider_norm or ("UNKNOWN" if tx_ref_norm else "")
    has_ref = bool(dedup_provider and tx_ref_norm)
        # Keyed by the reference alone: a buyer can leave out or change the provider name.
    provider_ref_key: str | None = f"REF#{tx_ref_norm}" if has_ref else None

    # 1. Global duplicate reference guard BEFORE changing order state
    if has_ref:
        now_iso = _utc_now_iso()
        payment_item: dict[str, Any] = {
            "shop_id": order.shop_id,
            "order_id": order.order_id,
            "buyer_telegram_id": int(order.buyer_telegram_id),
            "provider": dedup_provider,
            "transaction_ref": tx_ref_norm,
            "expected_amount": _to_decimal(order.total_amount) or Decimal("0"),
            "status": "pending_review",
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        ext_amount = _to_decimal(extraction.amount)
        if ext_amount is not None:
            payment_item["amount"] = ext_amount
        if extraction.receiver_account:
            payment_item["receiver_account"] = str(extraction.receiver_account).strip()
        if extraction.receiver_name:
            payment_item["receiver_name"] = str(extraction.receiver_name).strip()

        is_unique = db.put_payment_if_unique("REF", tx_ref_norm, payment_item)
        if not is_unique and _can_resubmit(db.get_payment(provider_ref_key), order):
            db.update_payment_status(provider_ref_key, "pending_review")
        elif not is_unique:
            if owner_id is not None:
                await telegram.send_message(
                    owner_id,
                    f"Warning: the buyer of order {order.order_id} sent an already used "
                    f"reference ({tx_ref_norm}). It was rejected.",
                )
            await telegram.send_message(
                order.buyer_telegram_id,
                f"This transaction reference ({tx_ref_norm}) has already been used. "
                "Please send a new valid payment receipt.",
            )
            return {
                "status": "duplicate_rejected",
                "provider_ref_key": provider_ref_key,
            }

    # 2. Move order awaiting_payment -> payment_review
    moved = db.update_order_status(
        order.shop_id,
        order.order_id,
        OrderStatus.PAYMENT_REVIEW.value,
        expected_status=OrderStatus.AWAITING_PAYMENT.value,
    )
    if not moved:
        if provider_ref_key:
            try:
                db.update_payment_status(provider_ref_key, "conflict")
            except Exception:
                pass
        return {"status": "ignored", "reason": "order_state_race"}

    # 3. Deterministic checks
    expected_total = _to_decimal(order.total_amount)
    extracted_amount = _to_decimal(extraction.amount)
    fee = abs(_to_decimal(extraction.service_fee) or Decimal("0"))
    if extracted_amount is not None:
        extracted_amount = abs(extracted_amount)
        if provider_norm == "TELEBIRR":
            extracted_amount -= fee
    amount_match: bool | None = (
        extracted_amount == expected_total
        if extracted_amount is not None and expected_total is not None
        else None
    )
    receiver_match = _receiver_matches_shop(shop, provider_norm, extraction.receiver_account)

    # 4. Optional auto-verification (strictly disabled when ENABLE_AUTO_VERIFY=false)
    auto_verify_note: str | None = None
    if cfg.enable_auto_verify and cfg.verify_api_url:
        # Only the verifier's answer counts: a screenshot can be edited.
        provider = provider_norm
        accounts = (shop or {}).get("payment_accounts") or []
        if not provider and len(accounts) == 1:
            provider = _normalize_provider(accounts[0].get("provider"))
        if has_ref and provider:
            poster = http_post if http_post is not None else _default_http_post
            headers: dict[str, str] = {"Content-Type": "application/json"}
            if cfg.verify_api_key:
                headers["x-api-key"] = cfg.verify_api_key
                headers["Idempotency-Key"] = f"{order.order_id}-{tx_ref_norm}"
            try:
                resp = await poster(
                    cfg.verify_api_url,
                    {"bank": provider.lower(), "reference": tx_ref_norm},
                    headers,
                )
                data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
                logger.info("Verifier status=%s fields=%s", resp.get("status"), sorted(data))
                verified = str(resp.get("status") or "").strip().lower() in _VERIFIED_STATUSES
                paid = _to_decimal(data.get("amount"))
                if not verified:
                    auto_verify_note = "The verifier did NOT confirm this reference. Check your account."
                elif paid != expected_total:
                    auto_verify_note = f"Verifier found the payment, but the amount is {paid}."
                elif not _verified_receiver(shop, provider, data):
                    auto_verify_note = "Verifier confirmed the amount, but not that you received it."
                elif await _finalize_paid_order(
                    db=db, telegram=telegram, shop_id=order.shop_id, order_id=order.order_id,
                    buyer_telegram_id=order.buyer_telegram_id, owner_telegram_id=owner_id,
                    provider_ref_key=provider_ref_key, payment_status="auto_verified", reviewed_by=None,
                ):
                    if owner_id is not None and receipt_photo_file_id:
                        proof = (
                            f"Payment auto-verified — Order {order.order_id}\n"
                            f"Buyer: {order.buyer_name} ({order.buyer_phone})\n"
                            f"Amount: {_format_etb(paid)} {currency}\n"
                            f"Provider: {provider}\n"
                            f"Reference: {tx_ref_norm}"
                        )
                        await _send_with_proof(telegram, owner_id, receipt_photo_file_id, proof)
                    return {"status": "auto_verified", "provider_ref_key": provider_ref_key}
            except Exception as exc:
                logger.warning("Auto-verify call failed for %s: %s", order.order_id, exc)
                auto_verify_note = "Verification service unavailable; manual review needed."
        else:
            auto_verify_note = "Skipped automatic check (no reference or provider)."

    # 5. Stage seller approval PendingAction (keeps callback_data well under 64 bytes)
    action_id = f"pay_{uuid.uuid4().hex[:12]}"
    pending_payload: dict[str, Any] = {
        "order_id": order.order_id,
        "buyer_telegram_id": int(order.buyer_telegram_id),
        "provider_ref_key": provider_ref_key,
        "provider": provider_norm or None,
        "transaction_ref": tx_ref_norm or None,
        "receipt_photo_file_id": receipt_photo_file_id,
    }
    pending = PendingAction(
        action_id=action_id,
        shop_id=order.shop_id,
        actor_telegram_id=owner_id if owner_id is not None else 0,
        actor_role="seller",
        action_type="create_order",
        payload=pending_payload,
        ttl=int(time.time()) + _PAYMENT_REVIEW_TTL_SECONDS,
    )
    db.put_pending_action(pending.model_dump())

    keyboard = {
        "inline_keyboard": [
            [
                {"text": "Approve Payment", "callback_data": f"pay:ok:{action_id}"},
                {"text": "Reject Payment", "callback_data": f"pay:no:{action_id}"},
            ]
        ]
    }
    if owner_id is not None:
        card = _format_seller_review_card(
            order,
            extraction,
            currency,
            amount_match=amount_match,
            receiver_match=receiver_match,
            auto_verify_note=auto_verify_note,
        )
        await _send_with_proof(telegram, owner_id, receipt_photo_file_id, card, keyboard)

    await telegram.send_message(
        order.buyer_telegram_id,
        f"Receipt received for order {order.order_id}. Waiting for seller confirmation.",
    )
    return {
        "status": "seller_review",
        "action_id": action_id,
        "provider_ref_key": provider_ref_key,
    }


async def handle_payment_callback(
    callback_query: dict[str, Any],
    *,
    db: DynamoDBAdapter,
    telegram: TelegramClient,
) -> None:
    """Handle pay: inline button taps ([ Approve Payment ] / [ Reject Payment ])."""
    callback_id = str(callback_query.get("id") or "")
    data = str(callback_query.get("data") or "")
    sender_id = _coerce_int((callback_query.get("from") or {}).get("id"))
    message = callback_query.get("message") or {}
    chat_id = _coerce_int((message.get("chat") or {}).get("id")) or sender_id
    raw_msg_id = message.get("message_id")
    message_id = raw_msg_id if isinstance(raw_msg_id, int) and not isinstance(raw_msg_id, bool) else None

    parts = data.split(":", 2)
    if len(parts) != 3 or parts[1] not in ("ok", "no") or not parts[2]:
        await _safe_answer(telegram, callback_id, text="Invalid payment action.", show_alert=True)
        return
    decision, action_id = parts[1], parts[2]

    if sender_id is None or sender_id <= 0:
        await _safe_answer(telegram, callback_id, text="Invalid user.", show_alert=True)
        return

    pending = db.get_pending_action(action_id)
    if not isinstance(pending, dict):
        await _safe_answer(telegram, callback_id, text="This payment review expired or was already handled.", show_alert=True)
        return
    shop_id = str(pending.get("shop_id") or "")
    shop = db.get_shop(shop_id) if shop_id else None
    selected_shop = resolve_selected_shop(db, sender_id)
    if (
        not shop_is_owned_by(shop, sender_id)
        or not isinstance(selected_shop, dict)
        or str(selected_shop.get("shop_id") or "") != shop_id
    ):
        await _safe_answer(telegram, callback_id, text="You cannot review this payment.", show_alert=True)
        return

    # Ownership check before atomic pop prevents forged callbacks from consuming another shop's review.
    claimed = db.pop_pending_action(action_id)
    if not isinstance(claimed, dict) or str(claimed.get("shop_id") or "") != shop_id:
        await _safe_answer(telegram, callback_id, text="This payment was already handled.", show_alert=True)
        return

    payload = claimed.get("payload") if isinstance(claimed.get("payload"), dict) else {}
    order_id = str(payload.get("order_id") or "").strip()
    buyer_id = _coerce_int(payload.get("buyer_telegram_id"))
    raw_ref_key = payload.get("provider_ref_key")
    provider_ref_key = str(raw_ref_key).strip() if isinstance(raw_ref_key, str) and raw_ref_key.strip() else None

    if not order_id:
        await _safe_answer(telegram, callback_id, text="Missing order_id.", show_alert=True)
        return

    if decision == "ok":
        ok = await _finalize_paid_order(
            db=db,
            telegram=telegram,
            shop_id=shop_id,
            order_id=order_id,
            buyer_telegram_id=buyer_id,
            owner_telegram_id=sender_id,
            provider_ref_key=provider_ref_key,
            payment_status="approved",
            reviewed_by=sender_id,
        )
        if not ok:
            await _safe_answer(telegram, callback_id, text="Order state already changed.", show_alert=True)
            return
        await _safe_answer(telegram, callback_id, text="Payment approved.")
        if chat_id is not None:
            await _close_review_card(telegram, chat_id, message_id, message, f"Approved — order {order_id} marked PAID.")
        return

    # Reject path: move payment_review -> awaiting_payment so buyer can resubmit
    reverted = db.update_order_status(
        shop_id,
        order_id,
        OrderStatus.AWAITING_PAYMENT.value,
        expected_status=OrderStatus.PAYMENT_REVIEW.value,
    )
    if provider_ref_key:
        try:
            db.update_payment_status(provider_ref_key, "rejected", reviewed_by=sender_id)
        except Exception as exc:
            logger.warning("update_payment_status failed for %s: %s", provider_ref_key, exc)

    await _safe_answer(telegram, callback_id, text="Payment rejected.")
    if chat_id is not None:
        status_note = f"Rejected — order {order_id} reopened for payment." if reverted else f"Rejected — order {order_id} state unchanged."
        await _close_review_card(telegram, chat_id, message_id, message, status_note)
    if buyer_id is not None:
        await telegram.send_message(
            buyer_id,
            f"The seller could not confirm payment for order {order_id}. "
            "Please send a clearer receipt screenshot or valid transaction reference.",
        )