"""Tests for order fulfillment (ord: buttons and /orders)."""

from __future__ import annotations

import asyncio
import sys
import types
from decimal import Decimal

import pytest

from modules.orders import fulfillment as f

SELLER, BUYER, STRANGER = 1, 2, 3


class FakeDB:
    def get_conversation_state(self, *args):
        return None

    def __init__(self, status="paid"):
        self.order = {
            "order_id": "o1",
            "buyer_telegram_id": BUYER,
            "status": status,
            "total_amount": Decimal("950"),
            "items": [{"product_id": "p1", "name": "Hub", "qty": Decimal("2")}],
        }
        self.restored = []

    def get_shop(self, shop_id):
        return {"owner_telegram_id": SELLER} if shop_id == "s1" else None

    def get_conversation_state(self, shop_id, buyer_id):
        return None

    def get_order(self, shop_id, order_id):
        return dict(self.order) if (shop_id, order_id) == ("s1", "o1") else None

    def update_order_status(self, shop_id, order_id, new_status, expected_status=None):
        if self.order["status"] != expected_status.value:
            return False
        self.order["status"] = new_status.value
        return True

    def restore_stock(self, shop_id, product_id, qty):
        self.restored.append((shop_id, product_id, qty))

    def list_orders_by_buyer(self, shop_id, buyer_id):
        return [dict(self.order)] if shop_id == "s1" and buyer_id == BUYER else []


class FakeTelegram:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs.get("reply_markup")))

    async def answer_callback_query(self, *args, **kwargs):
        return True

    async def edit_message_text(self, *args, **kwargs):
        return True


def tap(db, user, data):
    telegram = FakeTelegram()
    query = {"id": "c", "from": {"id": user}, "data": data}
    asyncio.run(f.handle_order_callback(query, db=db, telegram=telegram))
    return telegram


def test_seller_happy_path_notifies_buyer():
    db = FakeDB()
    for code in ("acc", "ofd", "done"):
        telegram = tap(db, SELLER, f"ord:{code}:s1:o1")
        assert telegram.sent[0][0] == BUYER
    assert db.order["status"] == "completed"


def test_cancel_restores_stock_only_once():
    db = FakeDB()
    tap(db, SELLER, "ord:cxl:s1:o1")
    tap(db, SELLER, "ord:cxl:s1:o1")
    assert db.restored == [("s1", "p1", 2)]


@pytest.mark.parametrize(
    "user,status,data",
    [
        (STRANGER, "paid", "ord:acc:s1:o1"),
        (BUYER, "paid", "ord:acc:s1:o1"),
        (BUYER, "accepted", "ord:cxl:s1:o1"),
        (SELLER, "awaiting_payment", "ord:acc:s1:o1"),
        (SELLER, "paid", "ord:acc:s2:o1"),
        (SELLER, "paid", "ord:confirm:abc"),
    ],
)
def test_blocked_actions_change_nothing(user, status, data):
    db = FakeDB(status)
    telegram = tap(db, user, data)
    assert db.order["status"] == status
    assert not db.restored and not telegram.sent


def test_orders_command_offers_cancel():
    telegram = FakeTelegram()
    asyncio.run(f.handle_buyer_orders_command("s1", BUYER, db=FakeDB(), telegram=telegram))
    button = telegram.sent[0][2]["inline_keyboard"][0][0]
    assert f.parse_callback(button["callback_data"]) == (f.S.CANCELLED, "s1", "o1")

def test_checkout_taps_are_forwarded(monkeypatch):
    seen = []

    async def handle(callback_query, **kwargs):
        seen.append(callback_query["data"])

    fake = types.ModuleType("modules.orders.checkout")
    fake.is_checkout_callback = lambda data: data.startswith("ord:confirm:")
    fake.handle_checkout_callback = handle
    monkeypatch.setitem(sys.modules, "modules.orders.checkout", fake)

    telegram = tap(FakeDB(), BUYER, "ord:confirm:abc")
    assert seen == ["ord:confirm:abc"] and not telegram.sent