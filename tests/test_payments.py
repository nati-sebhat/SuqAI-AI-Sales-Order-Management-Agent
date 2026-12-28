"""Automated tests for receipt OCR fallback, duplicate blocking, auto-verify, and seller fallback."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

from app.config import Settings
from app.models import CartItem, Order, OrderStatus, ReceiptExtraction
from modules.payments.receipt_handler import handle_receipt_submission
from modules.payments.verifier import handle_payment_callback, verify_and_route_payment


class FakeDB:
    def __init__(self) -> None:
        self.shops: dict[str, dict[str, Any]] = {}
        self.orders: dict[tuple[str, str], dict[str, Any]] = {}
        self.payments: dict[str, dict[str, Any]] = {}
        self.pending: dict[str, dict[str, Any]] = {}
        self.states: dict[tuple[str, str], dict[str, Any]] = {}

    def get_shop(self, shop_id: str) -> dict[str, Any] | None:
        row = self.shops.get(shop_id)
        return dict(row) if row else None

    def get_shop_by_owner(self, owner_telegram_id: int) -> dict[str, Any] | None:
        for row in self.shops.values():
            if row.get("owner_telegram_id") == owner_telegram_id:
                return dict(row)
        return None

    def list_shops_by_owner(self, owner_telegram_id: int) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.shops.values()
            if row.get("owner_telegram_id") == owner_telegram_id
        ]

    def get_conversation_state(self, shop_id: str, buyer_telegram_id: int) -> dict[str, Any] | None:
        row = self.states.get((shop_id, str(buyer_telegram_id)))
        return dict(row) if row else None

    def get_order(self, shop_id: str, order_id: str) -> dict[str, Any] | None:
        row = self.orders.get((shop_id, order_id))
        return dict(row) if row else None

    def update_order_status(
        self,
        shop_id: str,
        order_id: str,
        new_status: str,
        expected_status: str | None = None,
    ) -> bool:
        key = (shop_id, order_id)
        row = self.orders.get(key)
        if not row:
            return False
        if expected_status is not None and row.get("status") != expected_status:
            return False
        row["status"] = new_status
        return True

    def put_payment_if_unique(
        self,
        provider: str,
        transaction_ref: str,
        payment_data: dict[str, Any],
    ) -> bool:
        key = f"{provider.strip().upper()}#{transaction_ref.strip()}"
        if key in self.payments:
            return False
        self.payments[key] = {**payment_data, "provider_ref_key": key}
        return True

    def get_payment(self, provider_ref_key: str) -> dict[str, Any] | None:
        row = self.payments.get(provider_ref_key)
        return dict(row) if row else None

    def update_payment_status(
        self,
        provider_ref_key: str,
        status: str,
        reviewed_by: int | None = None,
    ) -> None:
        if provider_ref_key in self.payments:
            self.payments[provider_ref_key]["status"] = status
            if reviewed_by is not None:
                self.payments[provider_ref_key]["reviewed_by"] = reviewed_by

    def put_pending_action(self, action_data: dict[str, Any]) -> None:
        self.pending[action_data["action_id"]] = dict(action_data)

    def get_pending_action(self, action_id: str) -> dict[str, Any] | None:
        row = self.pending.get(action_id)
        return dict(row) if row else None

    def pop_pending_action(self, action_id: str) -> dict[str, Any] | None:
        row = self.pending.pop(action_id, None)
        return dict(row) if row else None


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []
        self.answered: list[dict[str, Any]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return {"message_id": len(self.sent)}

    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, reply_markup: dict[str, Any] | None = None
    ) -> None:
        self.edited.append({"chat_id": chat_id, "message_id": message_id, "text": text})

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None, show_alert: bool = False
    ) -> None:
        self.answered.append({"id": callback_query_id, "text": text, "show_alert": show_alert})

    async def download_file(self, file_id: str) -> bytes:
        return b"\xff\xd8\xff\xe0fakejpeg"


def _make_order(shop_id: str, order_id: str, buyer_id: int, total: str = "1500.00") -> Order:
    return Order(
        shop_id=shop_id,
        order_id=order_id,
        buyer_telegram_id=buyer_id,
        buyer_name="Hanna",
        buyer_phone="+251911000111",
        delivery_address="Bole",
        items=[CartItem(product_id="p1", name="Jacket", qty=1, unit_price=Decimal(total))],
        delivery_fee=Decimal("0"),
        total_amount=Decimal(total),
        status=OrderStatus.AWAITING_PAYMENT,
    )


def _seed_db() -> tuple[FakeDB, FakeTelegram, Order, Order]:
    db = FakeDB()
    tg = FakeTelegram()
    db.shops["shopA"] = {
        "shop_id": "shopA",
        "owner_telegram_id": 100,
        "currency": "ETB",
        "payment_accounts": [
            {"provider": "Telebirr", "account_number": "0911223344", "account_holder_name": "Dawit"}
        ],
    }
    db.shops["shopB"] = {
        "shop_id": "shopB",
        "owner_telegram_id": 200,
        "currency": "ETB",
        "payment_accounts": [
            {"provider": "Telebirr", "account_number": "0922334455", "account_holder_name": "Sara"}
        ],
    }
    o1 = _make_order("shopA", "ord_1", 501)
    o2 = _make_order("shopB", "ord_2", 502)
    db.orders[("shopA", "ord_1")] = o1.model_dump(mode="python") | {"status": o1.status.value}
    db.orders[("shopB", "ord_2")] = o2.model_dump(mode="python") | {"status": o2.status.value}
    return db, tg, o1, o2


def test_duplicate_transaction_ref_rejected() -> None:
    db, tg, o1, o2 = _seed_db()
    settings = Settings(enable_auto_verify=False)

    ext1 = ReceiptExtraction(
        provider="Telebirr",
        transaction_ref="tx12345678",
        amount=Decimal("1500.00"),
        receiver_account="+251911223344",
        is_readable=True,
    )
    res1 = asyncio.run(verify_and_route_payment(o1, ext1, db=db, telegram=tg, settings=settings))
    assert res1["status"] == "seller_review"
    assert db.get_order("shopA", "ord_1")["status"] == OrderStatus.PAYMENT_REVIEW.value

    # Same ref in different case submitted on a completely different shop is still rejected globally
    ext2 = ReceiptExtraction(
        provider="telebirr",
        transaction_ref="TX12345678",
        amount=Decimal("1500.00"),
        receiver_account="0922334455",
        is_readable=True,
    )
    res2 = asyncio.run(verify_and_route_payment(o2, ext2, db=db, telegram=tg, settings=settings))
    assert res2["status"] == "duplicate_rejected"
    assert db.get_order("shopB", "ord_2")["status"] == OrderStatus.AWAITING_PAYMENT.value
    assert "already been used" in tg.sent[-1]["text"]


def test_auto_verify_disabled_routes_to_seller_fallback() -> None:
    db, tg, o1, _ = _seed_db()
    settings = Settings(enable_auto_verify=False, verify_api_url="https://example.invalid/verify")
    http_called = False

    async def fail_if_called(url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        nonlocal http_called
        http_called = True
        return {"verified": True}

    ext = ReceiptExtraction(
        provider="Telebirr",
        transaction_ref="FT99887766",
        amount=Decimal("1500.00"),
        receiver_account="+251911223344",
        is_readable=True,
    )
    res = asyncio.run(
        verify_and_route_payment(o1, ext, db=db, telegram=tg, settings=settings, http_post=fail_if_called)
    )
    assert http_called is False
    assert res["status"] == "seller_review"

    seller_msg = next(m for m in tg.sent if m["chat_id"] == 100)
    ok_data = seller_msg["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert ok_data.startswith("pay:ok:")
    assert len(ok_data.encode("utf-8")) <= 64

    # Shop B owner cannot approve Shop A's payment
    asyncio.run(
        handle_payment_callback(
            {"id": "cb_bad", "from": {"id": 200}, "data": ok_data, "message": {"chat": {"id": 200}, "message_id": 2}},
            db=db,
            telegram=tg,
        )
    )
    assert db.get_order("shopA", "ord_1")["status"] == OrderStatus.PAYMENT_REVIEW.value

    # Shop A owner approves payment
    asyncio.run(
        handle_payment_callback(
            {"id": "cb_ok", "from": {"id": 100}, "data": ok_data, "message": {"chat": {"id": 100}, "message_id": 1}},
            db=db,
            telegram=tg,
        )
    )
    assert db.get_order("shopA", "ord_1")["status"] == OrderStatus.PAID.value
    assert db.payments["REF#FT99887766"]["status"] == "approved"


def test_receipt_text_ref_and_bedrock_failure_fallback() -> None:
    db, tg, _, _ = _seed_db()
    settings = Settings(enable_auto_verify=False)

    # Zero-LLM plain text transaction code
    res_txt = asyncio.run(
        handle_receipt_submission(
            {"from": {"id": 501}, "text": "Paid via Telebirr ref CH2409876543"},
            "shopA",
            "ord_1",
            db=db,
            telegram=tg,
            settings=settings,
        )
    )
    assert res_txt["status"] == "seller_review"
    assert res_txt["provider_ref_key"] == "REF#CH2409876543"

    # Photo OCR failure falls back to manual seller approval instead of crashing
    class BrokenBedrock:
        def extract_receipt(self, image_bytes: bytes, image_format: str = "jpeg") -> Any:
            raise RuntimeError("ValidationException: Operation not allowed")

    res_img = asyncio.run(
        handle_receipt_submission(
            {"from": {"id": 502}, "photo": [{"file_id": "file_123"}]},
            "shopB",
            "ord_2",
            db=db,
            telegram=tg,
            settings=settings,
            bedrock=BrokenBedrock(),
        )
    )
    assert res_img["status"] == "seller_review"
    assert db.get_order("shopB", "ord_2")["status"] == OrderStatus.PAYMENT_REVIEW.value


def _send_ref(db, tg, order, provider):
    receipt = ReceiptExtraction(provider=provider, transaction_ref="FT55555555", is_readable=True)
    return asyncio.run(verify_and_route_payment(order, receipt, db=db, telegram=tg, settings=Settings()))


def _reject(db, tg, action_id):
    query = {"id": "c", "from": {"id": 100}, "data": f"pay:no:{action_id}"}
    asyncio.run(handle_payment_callback(query, db=db, telegram=tg))


def test_reference_cannot_be_reused_by_dropping_the_provider():
    db, tg, order_a, order_b = _seed_db()
    assert _send_ref(db, tg, order_a, "Telebirr")["status"] == "seller_review"
    assert _send_ref(db, tg, order_b, None)["status"] == "duplicate_rejected"


def test_rejected_reference_can_be_resent_for_the_same_order_only():
    db, tg, order_a, order_b = _seed_db()
    _reject(db, tg, _send_ref(db, tg, order_a, "Telebirr")["action_id"])
    assert _send_ref(db, tg, order_b, "Telebirr")["status"] == "duplicate_rejected"
    assert _send_ref(db, tg, order_a, "Telebirr")["status"] == "seller_review"


def test_review_card_is_sent_as_the_receipt_caption() -> None:
    import asyncio

    from modules.payments.verifier import _close_review_card, _send_with_proof

    class Fake:
        def __init__(self) -> None:
            self.calls: list[tuple] = []

        async def send_photo(self, chat_id, photo, caption=None, reply_markup=None):
            self.calls.append(("photo", photo))
            if photo == "doc":
                raise RuntimeError("can't use file of type Document as Photo")

        async def send_document(self, chat_id, document, caption=None, reply_markup=None):
            self.calls.append(("document", document, caption, reply_markup))

        async def send_message(self, chat_id, text, reply_markup=None):
            self.calls.append(("message", text))

        async def edit_message_caption(self, chat_id, message_id, caption):
            self.calls.append(("caption", caption))

    fake = Fake()
    keyboard = {"inline_keyboard": []}
    asyncio.run(_send_with_proof(fake, 1, "doc", "details", keyboard))
    asyncio.run(_send_with_proof(fake, 1, None, "typed reference"))
    asyncio.run(_close_review_card(fake, 1, 5, {"caption": "details"}, "Approved"))
    assert fake.calls == [
        ("photo", "doc"),
        ("document", "doc", "details", keyboard),
        ("message", "typed reference"),
        ("caption", "details\n\nApproved"),
    ]
