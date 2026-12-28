from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from typing import Any

from adapters.dynamodb import ProductStockConflictError
from modules.seller_ops.stock_menu import (
    _clear_pending_stock_edit,
    handle_stock_callback,
    handle_stock_text_input,
    show_stock_menu,
)


class FakeDB:
    def __init__(self) -> None:
        self.shops: dict[str, dict[str, Any]] = {}
        self.products: dict[tuple[str, str], dict[str, Any]] = {}
        self.states: dict[tuple[str, int], dict[str, Any]] = {}
        self.restore_calls: list[tuple[str, str, int]] = []
        self.state_revision = 0

    def get_shop(self, shop_id: str) -> dict[str, Any] | None:
        return self.shops.get(shop_id)

    def get_shop_by_owner(self, owner_telegram_id: int) -> dict[str, Any] | None:
        for shop in self.shops.values():
            if shop.get("owner_telegram_id") == owner_telegram_id:
                return shop
        return None

    def list_shops_by_owner(self, owner_telegram_id: int) -> list[dict[str, Any]]:
        return [
            dict(shop)
            for shop in self.shops.values()
            if shop.get("owner_telegram_id") == owner_telegram_id
        ]

    def list_products(self, shop_id: str, active_only: bool = True) -> list[dict[str, Any]]:
        out = []
        for (sid, _), item in self.products.items():
            if sid != shop_id:
                continue
            if active_only and not item.get("is_active", True):
                continue
            out.append(dict(item))
        return out

    def get_product(self, shop_id: str, product_id: str) -> dict[str, Any] | None:
        item = self.products.get((shop_id, product_id))
        return dict(item) if item else None

    def put_product(self, product_data: dict[str, Any]) -> None:
        key = (product_data["shop_id"], product_data["product_id"])
        item = dict(product_data)
        item.setdefault("stock_revision", 0)
        self.products[key] = item

    def restore_stock(self, shop_id: str, product_id: str, qty: int) -> dict[str, Any]:
        self.restore_calls.append((shop_id, product_id, qty))
        key = (shop_id, product_id)
        item = dict(self.products[key])
        item["stock_qty"] = int(item["stock_qty"]) + qty
        item["stock_revision"] = int(item.get("stock_revision", 0)) + 1
        self.products[key] = item
        return dict(item)

    def set_stock_qty(
        self,
        shop_id: str,
        product_id: str,
        qty: int,
        *,
        expected_stock_revision: int | None,
        expected_stock_qty: int,
    ) -> dict[str, Any]:
        key = (shop_id, product_id)
        item = self.products[key]
        if (
            item.get("stock_revision") != expected_stock_revision
            or item["stock_qty"] != expected_stock_qty
        ):
            raise ProductStockConflictError("stock changed")
        updated = dict(item)
        updated["stock_qty"] = qty
        updated["stock_revision"] = int(updated.get("stock_revision", 0)) + 1
        self.products[key] = updated
        return dict(updated)

    def reserve_stock(self, shop_id: str, product_id: str, qty: int) -> None:
        key = (shop_id, product_id)
        item = dict(self.products[key])
        assert item["stock_qty"] >= qty
        item["stock_qty"] -= qty
        item["stock_revision"] = int(item.get("stock_revision", 0)) + 1
        self.products[key] = item

    def get_conversation_state(self, shop_id: str, buyer_telegram_id: int) -> dict[str, Any] | None:
        state = self.states.get((shop_id, buyer_telegram_id))
        return dict(state) if state else None

    def put_conversation_state(self, state_data: dict[str, Any]) -> None:
        key = (state_data["shop_id"], state_data["buyer_telegram_id"])
        saved = dict(state_data)
        self.state_revision += 1
        saved["state_revision"] = str(self.state_revision)
        self.states[key] = saved

    def put_conversation_state_if_unchanged(self, state_data: dict[str, Any]) -> bool:
        key = (state_data["shop_id"], state_data["buyer_telegram_id"])
        current = self.states.get(key)
        expected_revision = state_data.get("state_revision")
        if current is None:
            if expected_revision is not None:
                return False
        elif current.get("state_revision") != expected_revision:
            return False
        self.put_conversation_state(state_data)
        return True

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
        self.edited.append(
            {"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup}
        )

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None, show_alert: bool = False
    ) -> None:
        self.answered.append({"id": callback_query_id, "text": text, "show_alert": show_alert})


def _seed() -> tuple[FakeDB, FakeTelegram]:
    db = FakeDB()
    tg = FakeTelegram()
    db.shops["shopA"] = {"shop_id": "shopA", "owner_telegram_id": 100, "currency": "ETB"}
    db.shops["shopB"] = {"shop_id": "shopB", "owner_telegram_id": 200, "currency": "ETB"}
    db.put_product(
        {
            "shop_id": "shopA",
            "product_id": "p1",
            "name": "Leather Shoe",
            "price": Decimal("2500.5"),
            "stock_qty": 3,
            "unit": "pair",
            "is_active": True,
        }
    )
    db.put_product(
        {
            "shop_id": "shopB",
            "product_id": "pB",
            "name": "Other Shop Bag",
            "price": Decimal("900"),
            "stock_qty": 7,
            "unit": "piece",
            "is_active": True,
        }
    )
    return db, tg


def _cb(user_id: int, data: str, cb_id: str = "cb1", msg_id: int = 10) -> dict[str, Any]:
    return {
        "id": cb_id,
        "from": {"id": user_id},
        "data": data,
        "message": {"chat": {"id": user_id}, "message_id": msg_id},
    }


def test_show_menu_and_adjust_buttons() -> None:
    db, tg = _seed()

    asyncio.run(show_stock_menu("shopA", 100, db=db, telegram=tg))
    assert "2,500.50 ETB" in tg.sent[0]["text"]
    token = db.get_conversation_state("SYS#SESSION", 100)["stock_menu_token"]
    assert tg.sent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"stk:{token}:sel:p1"

    asyncio.run(handle_stock_callback(_cb(100, "stk:add:p1:5", "cb_add"), db=db, telegram=tg))
    assert db.restore_calls == [("shopA", "p1", 5)]
    assert db.get_product("shopA", "p1")["stock_qty"] == 8
    assert len(tg.answered) == 1

    asyncio.run(handle_stock_callback(_cb(100, "stk:zero:p1", "cb_zero"), db=db, telegram=tg))
    assert db.get_product("shopA", "p1")["stock_qty"] == 0
    assert "SOLD OUT" in tg.edited[-1]["text"]
    assert len(tg.answered) == 2


def test_stock_button_from_previous_shop_cannot_edit_new_selection() -> None:
    db, tg = _seed()
    db.shops["shopB"] = {
        "shop_id": "shopB",
        "owner_telegram_id": 100,
        "currency": "ETB",
    }
    db.put_product(
        {
            "shop_id": "shopB",
            "product_id": "p1",
            "name": "Other shop item",
            "price": Decimal("10"),
            "stock_qty": 9,
            "is_active": True,
            "stock_revision": 0,
        }
    )
    db.put_conversation_state(
        {
            "shop_id": "SYS#SESSION",
            "buyer_telegram_id": 100,
            "selected_seller_shop_id": "shopA",
            "mode": "bot",
            "cart": [],
            "history": [],
        }
    )

    asyncio.run(show_stock_menu("shopA", 100, db=db, telegram=tg))
    old_callback = tg.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    session = db.get_conversation_state("SYS#SESSION", 100)
    session["selected_seller_shop_id"] = "shopB"
    session["stock_menu_token"] = None
    session["stock_menu_shop_id"] = None
    db.put_conversation_state_if_unchanged(session)

    asyncio.run(handle_stock_callback(_cb(100, old_callback, "cb_old"), db=db, telegram=tg))

    assert db.restore_calls == []
    assert db.get_product("shopA", "p1")["stock_qty"] == 3
    assert db.get_product("shopB", "p1")["stock_qty"] == 9
    assert tg.answered[-1]["show_alert"] is True


def test_set_number_flow_and_validation() -> None:
    db, tg = _seed()

    asyncio.run(handle_stock_callback(_cb(100, "stk:set:p1", "cb_set"), db=db, telegram=tg))
    assert db.get_conversation_state("SYS#SESSION", 100)["pending_stock_product_id"] == "p1"

    handled_bad = asyncio.run(handle_stock_text_input("shopA", 100, "-3", db=db, telegram=tg))
    assert handled_bad is True
    assert db.get_product("shopA", "p1")["stock_qty"] == 3

    handled_ok = asyncio.run(handle_stock_text_input("shopA", 100, "12", db=db, telegram=tg))
    assert handled_ok is True
    assert db.get_product("shopA", "p1")["stock_qty"] == 12
    assert "pending_stock_product_id" not in (db.get_conversation_state("SYS#SESSION", 100) or {})


def test_set_number_rejects_stock_reserved_since_prompt() -> None:
    db, tg = _seed()

    asyncio.run(handle_stock_callback(_cb(100, "stk:set:p1", "cb_set"), db=db, telegram=tg))
    db.reserve_stock("shopA", "p1", 1)

    handled = asyncio.run(handle_stock_text_input("shopA", 100, "12", db=db, telegram=tg))

    assert handled is True
    assert db.get_product("shopA", "p1")["stock_qty"] == 2
    assert "Stock changed since you started editing" in tg.sent[-1]["text"]


def test_stale_pending_stock_cleanup_preserves_new_handoff_state() -> None:
    db, _ = _seed()
    initial = {
        "shop_id": "SYS#SESSION",
        "buyer_telegram_id": 100,
        "mode": "bot",
        "cart": [],
        "history": [],
        "pending_stock_product_id": "p1",
        "pending_stock_shop_id": "shopA",
        "pending_stock_expires_at": int(time.time()) + 300,
        "pending_stock_revision": 1,
        "pending_stock_qty": 3,
    }
    db.put_conversation_state(initial)
    stale_session = db.get_conversation_state("SYS#SESSION", 100)

    handoff_session = dict(stale_session)
    handoff_session.update(
        mode="handoff",
        handoff_shop_id="shopA",
        handoff_buyer_id=200,
        handoff_session_id="a" * 32,
    )
    db.put_conversation_state(handoff_session)

    _clear_pending_stock_edit(db, 100, stale_session)

    saved = db.get_conversation_state("SYS#SESSION", 100)
    assert saved["mode"] == "handoff"
    assert saved["handoff_shop_id"] == "shopA"
    assert saved["handoff_buyer_id"] == 200
    assert saved["handoff_session_id"] == "a" * 32
    assert "pending_stock_product_id" not in saved


def test_expired_pending_and_cross_shop_blocked() -> None:
    db, tg = _seed()

    asyncio.run(handle_stock_callback(_cb(100, "stk:zero:pB", "cb_forged"), db=db, telegram=tg))
    assert db.get_product("shopB", "pB")["stock_qty"] == 7
    assert tg.answered[-1]["show_alert"] is True

    asyncio.run(handle_stock_callback(_cb(999, "stk:zero:p1", "cb_stranger"), db=db, telegram=tg))
    assert db.get_product("shopA", "p1")["stock_qty"] == 3
    assert tg.answered[-1]["show_alert"] is True

    db.put_conversation_state(
        {
            "shop_id": "SYS#SESSION",
            "buyer_telegram_id": 100,
            "mode": "bot",
            "cart": [],
            "history": [],
            "pending_stock_product_id": "p1",
            "pending_stock_shop_id": "shopA",
            "pending_stock_expires_at": int(time.time()) - 5,
            "ttl": int(time.time()) + 3600,
        }
    )
    assert asyncio.run(handle_stock_text_input("shopA", 100, "9", db=db, telegram=tg)) is False
    assert db.get_product("shopA", "p1")["stock_qty"] == 3