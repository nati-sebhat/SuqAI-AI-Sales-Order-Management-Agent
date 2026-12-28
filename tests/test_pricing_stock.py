"""Automated tests for deterministic Decimal pricing and atomic last-item stock locking."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Any

from app.models import CartItem
from modules.orders.checkout import (
    InsufficientStockError,
    calculate_quotation,
    confirm_order_and_reserve_stock,
)


class ThreadSafeFakeDB:
    def __init__(self, *, barrier: threading.Barrier | None = None) -> None:
        self._lock = threading.Lock()
        self._barrier = barrier
        self.shops: dict[str, dict[str, Any]] = {}
        self.products: dict[tuple[str, str], dict[str, Any]] = {}
        self.states: dict[tuple[str, int], dict[str, Any]] = {}
        self.orders: dict[tuple[str, str], dict[str, Any]] = {}
        self._revision = 0

    def get_shop(self, shop_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.shops.get(shop_id)
            return dict(row) if row else None

    def get_product(self, shop_id: str, product_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.products.get((shop_id, product_id))
            return dict(row) if row else None

    def put_product(self, product_data: dict[str, Any]) -> None:
        with self._lock:
            self.products[(product_data["shop_id"], product_data["product_id"])] = dict(product_data)

    def reserve_stock(self, shop_id: str, product_id: str, qty: int) -> bool:
        if self._barrier is not None:
            try:
                self._barrier.wait(timeout=2.0)
            except threading.BrokenBarrierError:
                pass
        with self._lock:
            item = self.products.get((shop_id, product_id))
            if not item or not item.get("is_active", True):
                return False
            current = int(item.get("stock_qty", 0))
            if current < qty:
                return False
            updated = dict(item)
            updated["stock_qty"] = current - qty
            self.products[(shop_id, product_id)] = updated
            return True

    def restore_stock(self, shop_id: str, product_id: str, qty: int) -> None:
        with self._lock:
            key = (shop_id, product_id)
            item = dict(self.products[key])
            item["stock_qty"] = int(item["stock_qty"]) + qty
            self.products[key] = item

    def get_conversation_state(self, shop_id: str, buyer_telegram_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self.states.get((shop_id, int(buyer_telegram_id)))
            return dict(row) if row else None

    def put_conversation_state(self, state_data: dict[str, Any]) -> None:
        with self._lock:
            self._revision += 1
            saved = dict(state_data)
            saved["state_revision"] = str(self._revision)
            self.states[(state_data["shop_id"], int(state_data["buyer_telegram_id"]))] = saved

    def put_conversation_state_if_unchanged(self, state_data: dict[str, Any]) -> bool:
        with self._lock:
            key = (state_data["shop_id"], int(state_data["buyer_telegram_id"]))
            current = self.states.get(key)
            expected = state_data.get("state_revision")
            if current and current.get("state_revision") != expected:
                return False
            if current is None and expected is not None:
                return False
            self._revision += 1
            saved = dict(state_data)
            saved["state_revision"] = str(self._revision)
            self.states[key] = saved
            return True

    def get_order(
        self,
        shop_id: str,
        order_id: str,
        *,
        consistent_read: bool = False,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self.orders.get((shop_id, order_id))
            return dict(row) if row else None

    def complete_checkout_transaction(
        self,
        shop_id: str,
        buyer_telegram_id: int,
        checkout_id: str,
        expected_revision: str,
        order_data: dict[str, Any],
        *,
        clear_cart: bool,
    ) -> tuple[str, str | None]:
        if self._barrier is not None:
            try:
                self._barrier.wait(timeout=2.0)
            except threading.BrokenBarrierError:
                pass
        with self._lock:
            state_key = (shop_id, buyer_telegram_id)
            state = self.states.get(state_key)
            if not state or state.get("state_revision") != expected_revision:
                return "state_changed", None
            checkout = state.get("checkout")
            if (
                not isinstance(checkout, dict)
                or checkout.get("checkout_id") != checkout_id
                or checkout.get("step") != "processing"
                or checkout.get("confirmation_version") != 3
            ):
                return "state_changed", None
            order_key = (shop_id, order_data["order_id"])
            if order_key in self.orders:
                return "order_exists", None
            quantities: dict[str, int] = {}
            quoted_prices: dict[str, Decimal] = {}
            for line in order_data["items"]:
                product_id = line["product_id"]
                quantities[product_id] = quantities.get(product_id, 0) + line["qty"]
                quoted_prices[product_id] = line["unit_price"]
            for product_id, qty in quantities.items():
                product = self.products.get((shop_id, product_id))
                if product and product.get("price") != quoted_prices[product_id]:
                    return "price_changed", product_id
                if not product or not product.get("is_active", True) or product["stock_qty"] < qty:
                    return "stock_unavailable", product_id
            for product_id, qty in quantities.items():
                self.products[(shop_id, product_id)]["stock_qty"] -= qty
            self.orders[order_key] = dict(order_data)
            updated_state = dict(state)
            if clear_cart:
                updated_state["cart"] = []
            updated_state.pop("checkout", None)
            self._revision += 1
            updated_state["state_revision"] = str(self._revision)
            self.states[state_key] = updated_state
            return "committed", None

    def put_order(self, order_data: dict[str, Any]) -> None:
        with self._lock:
            self.orders[(order_data["shop_id"], order_data["order_id"])] = dict(order_data)


def test_deterministic_quotation_decimal_math() -> None:
    items = [
        CartItem(product_id="p1", name="Tea", qty=3, unit_price=Decimal("0.10")),
        CartItem(product_id="p2", name="Sugar", qty=1, unit_price=Decimal("100.20")),
    ]
    total = calculate_quotation(items, delivery_fee=Decimal("50.10"))
    assert isinstance(total, Decimal)
    assert total == Decimal("150.60")

    items_large = [
        CartItem(product_id="p3", name="Jacket", qty=2, unit_price=Decimal("1999.99")),
    ]
    total_large = calculate_quotation(items_large, delivery_fee=Decimal("250.50"))
    assert isinstance(total_large, Decimal)
    assert total_large == Decimal("4250.48")

    # Checkout must ignore any tampered cart unit_price and bill from live catalog
    db = ThreadSafeFakeDB()
    db.shops["shopA"] = {"shop_id": "shopA", "owner_telegram_id": 100, "currency": "ETB"}
    db.put_product(
        {
            "shop_id": "shopA",
            "product_id": "p3",
            "name": "Jacket",
            "price": Decimal("1999.99"),
            "stock_qty": 5,
            "is_active": True,
        }
    )
    db.put_conversation_state(
        {
            "shop_id": "shopA",
            "buyer_telegram_id": 501,
            "mode": "bot",
            "cart": [{"product_id": "p3", "name": "Jacket", "qty": 2, "unit_price": "1.00"}],
            "history": [],
        }
    )
    asyncio.run(
        confirm_order_and_reserve_stock(
            "shopA",
            501,
            {
                "buyer_name": "Meron",
                "buyer_phone": "+251911223344",
                "delivery_address": "Bole",
                "delivery_fee": "250.50",
            },
            db=db,
            telegram=None,
        )
    )
    order = next(iter(db.orders.values()))
    assert isinstance(order["total_amount"], Decimal)
    assert order["total_amount"] == Decimal("4250.48")
    assert db.get_product("shopA", "p3")["stock_qty"] == 3


def test_concurrent_last_item_stock_lock() -> None:
    barrier = threading.Barrier(2)
    db = ThreadSafeFakeDB(barrier=barrier)
    db.shops["shopA"] = {"shop_id": "shopA", "owner_telegram_id": 100, "currency": "ETB"}
    db.put_product(
        {
            "shop_id": "shopA",
            "product_id": "p_last",
            "name": "Limited Sneaker",
            "price": Decimal("3500.00"),
            "stock_qty": 1,
            "is_active": True,
        }
    )
    for buyer_id in (501, 502):
        db.put_conversation_state(
            {
                "shop_id": "shopA",
                "buyer_telegram_id": buyer_id,
                "mode": "bot",
                "cart": [{"product_id": "p_last", "name": "Limited Sneaker", "qty": 1, "unit_price": "3500.00"}],
                "history": [],
            }
        )

    def attempt(buyer_id: int) -> str:
        try:
            asyncio.run(
                confirm_order_and_reserve_stock(
                    "shopA",
                    buyer_id,
                    {
                        "buyer_name": f"Buyer {buyer_id}",
                        "buyer_phone": "+251911000000",
                        "delivery_address": "Kazanchis",
                        "delivery_fee": "0",
                    },
                    db=db,
                    telegram=None,
                )
            )
            return "confirmed"
        except InsufficientStockError:
            return "rejected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, [501, 502]))

    assert outcomes.count("confirmed") == 1
    assert outcomes.count("rejected") == 1
    assert len(db.orders) == 1
    assert db.get_product("shopA", "p_last")["stock_qty"] == 0
