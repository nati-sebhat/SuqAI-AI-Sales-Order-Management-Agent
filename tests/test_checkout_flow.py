"""Tests for the buyer checkout conversation and atomic order confirmation (in-memory fakes)."""
import asyncio
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError  # noqa: F401  (kept for parity with real adapter)

from app.models import CartItem
from modules.orders.checkout import (
    EmptyCartError,
    handle_checkout_callback,
    handle_checkout_message,
    start_checkout,
    InsufficientStockError,
    InvalidCheckoutDetailsError,
    calculate_quotation,
    confirm_order_and_reserve_stock,
)


class FakeDB:
    """In-memory stand-in for DynamoDBAdapter (same method names we use)."""

    def __init__(self):
        self.products = {}
        self.states = {}
        self.orders = {}

    shop = {}

    def get_shop(self, shop_id):
        return self.shop.get(shop_id)

    def get_product(self, shop_id, pid):
        return self.products.get((shop_id, pid))

    def reserve_stock(self, shop_id, pid, qty):
        p = self.products.get((shop_id, pid))
        if not p or not p["is_active"] or p["stock_qty"] < qty:
            return False
        p["stock_qty"] -= qty
        return True

    def restore_stock(self, shop_id, pid, qty):
        self.products[(shop_id, pid)]["stock_qty"] += qty

    def get_conversation_state(self, shop_id, buyer):
        return self.states.get((shop_id, buyer))

    def put_conversation_state(self, state):
        self.states[(state["shop_id"], int(state["buyer_telegram_id"]))] = state

    def put_order(self, order):
        self.orders[(order["shop_id"], order["order_id"])] = order


def make_db(stock_shoe=5, stock_sock=5):
    db = FakeDB()
    db.products[("s1", "p1")] = {"name": "Shoe", "price": Decimal("19.99"), "stock_qty": stock_shoe, "is_active": True}
    db.products[("s1", "p2")] = {"name": "Sock", "price": Decimal("5.50"), "stock_qty": stock_sock, "is_active": True}
    return db


def put_cart(db, buyer, lines):
    db.put_conversation_state({"shop_id": "s1", "buyer_telegram_id": buyer, "cart": lines})


PAYLOAD = {"buyer_name": "Abel", "buyer_phone": "0911000000", "delivery_address": "Bole", "delivery_fee": "30"}


def run(coro):
    return asyncio.run(coro)


def test_quotation():
    items = [
        CartItem(product_id="p1", name="Shoe", qty=3, unit_price="19.99"),
        CartItem(product_id="p2", name="Sock", qty=2, unit_price="5.50"),
    ]
    assert calculate_quotation(items, Decimal("30")) == Decimal("100.97")
    assert calculate_quotation(items) == Decimal("70.97")
    assert calculate_quotation([], Decimal("30")) == Decimal("30")
    assert isinstance(calculate_quotation(items), Decimal)


def test_happy_path():
    db = make_db()
    put_cart(db, 1, [{"product_id": "p1", "qty": 3, "name": "Shoe", "unit_price": Decimal("1")}])  # stale price ignored
    run(confirm_order_and_reserve_stock("s1", 1, PAYLOAD, db=db))
    (order,) = db.orders.values()
    assert order["total_amount"] == Decimal("89.97")          # 3*19.99 + 30, live price used
    assert order["status"].value == "awaiting_payment"
    assert db.products[("s1", "p1")]["stock_qty"] == 2
    assert db.states[("s1", 1)]["cart"] == []


def test_rollback_when_second_item_sold_out():
    db = make_db(stock_shoe=5, stock_sock=1)
    put_cart(db, 1, [{"product_id": "p1", "qty": 2}, {"product_id": "p2", "qty": 2}])
    with pytest.raises(InsufficientStockError):
        run(confirm_order_and_reserve_stock("s1", 1, PAYLOAD, db=db))
    assert db.products[("s1", "p1")]["stock_qty"] == 5      # shoes put back
    assert db.products[("s1", "p2")]["stock_qty"] == 1
    assert db.orders == {}
    assert len(db.states[("s1", 1)]["cart"]) == 2            # cart kept so buyer can edit


def test_last_item_two_buyers():
    db = make_db(stock_shoe=1)
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    put_cart(db, 2, [{"product_id": "p1", "qty": 1}])
    run(confirm_order_and_reserve_stock("s1", 1, PAYLOAD, db=db))
    with pytest.raises(InsufficientStockError):
        run(confirm_order_and_reserve_stock("s1", 2, PAYLOAD, db=db))
    assert len(db.orders) == 1
    assert db.products[("s1", "p1")]["stock_qty"] == 0


def test_empty_cart_and_bad_details():
    db = make_db()
    with pytest.raises(EmptyCartError):
        run(confirm_order_and_reserve_stock("s1", 9, PAYLOAD, db=db))
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    with pytest.raises(InvalidCheckoutDetailsError):
        run(confirm_order_and_reserve_stock("s1", 1, {**PAYLOAD, "buyer_phone": " "}, db=db))
    with pytest.raises(InvalidCheckoutDetailsError):
        run(confirm_order_and_reserve_stock("s1", 1, {**PAYLOAD, "delivery_fee": "-5"}, db=db))
    assert db.products[("s1", "p1")]["stock_qty"] == 5


def test_shop_isolation():
    db = make_db()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    with pytest.raises(Exception):
        run(confirm_order_and_reserve_stock("other_shop", 1, PAYLOAD, db=db))


# ---------------- conversation flow ----------------


class FakeTelegram:
    def __init__(self):
        self.sent = []          # (chat_id, text, reply_markup)
        self.answers = []
        self.edited = []

    async def send_message(self, chat_id, text, reply_markup=None, **_):
        self.sent.append((chat_id, text, reply_markup))

    async def answer_callback_query(self, cid, text=None, show_alert=False):
        self.answers.append(text)

    async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
        self.edited.append((chat_id, message_id))


def msg(text):
    return {"text": text}


def cb(data, buyer=1):
    return {"id": "c1", "data": data, "from": {"id": buyer}, "message": {"chat": {"id": buyer}, "message_id": 7}}


def walk_to_confirm(db, tg, buyer=1, phone="0911234567"):
    run(start_checkout("s1", buyer, db=db, telegram=tg))
    assert run(handle_checkout_message("s1", buyer, msg("Abel Tesfaye"), db=db, telegram=tg)) is True
    assert run(handle_checkout_message("s1", buyer, msg(phone), db=db, telegram=tg)) is True
    assert run(handle_checkout_message("s1", buyer, msg("Bole, near Edna Mall"), db=db, telegram=tg)) is True


def test_full_flow_places_order():
    db, tg = make_db(), FakeTelegram()
    db.shop["s1"] = {"shop_id": "s1", "delivery_fee": "30"}
    put_cart(db, 1, [{"product_id": "p1", "qty": 3}, {"product_id": "p2", "qty": 2}])
    walk_to_confirm(db, tg)
    quote = tg.sent[0][1]
    assert "Total: 100.97 ETB" in quote and "Delivery: 30.00 ETB" in quote
    summary, markup = tg.sent[-1][1], tg.sent[-1][2]
    assert "+251911234567" in summary and "Bole" in summary
    buttons = [b["callback_data"] for b in markup["inline_keyboard"][0]]
    assert buttons == ["ord:confirm:s1", "ord:cocancel:s1"]
    run(handle_checkout_callback(cb("ord:confirm:s1"), db=db, telegram=tg))
    (order,) = db.orders.values()
    assert order["total_amount"] == Decimal("100.97")
    assert order["buyer_phone"] == "+251911234567"
    assert "checkout" not in db.states[("s1", 1)] and db.states[("s1", 1)]["cart"] == []
    assert tg.edited == [(1, 7)]                      # buttons removed
    assert "placed" in tg.sent[-1][1]


def test_double_tap_makes_only_one_order():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    walk_to_confirm(db, tg)
    run(handle_checkout_callback(cb("ord:confirm:s1"), db=db, telegram=tg))
    run(handle_checkout_callback(cb("ord:confirm:s1"), db=db, telegram=tg))
    assert len(db.orders) == 1
    assert tg.answers[-1] == "This checkout is no longer active."
    assert db.products[("s1", "p1")]["stock_qty"] == 4


def test_bad_phone_is_re_asked_and_cancel_works():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    run(start_checkout("s1", 1, db=db, telegram=tg))
    run(handle_checkout_message("s1", 1, msg("Abel"), db=db, telegram=tg))
    run(handle_checkout_message("s1", 1, msg("12345"), db=db, telegram=tg))
    assert db.states[("s1", 1)]["checkout"]["step"] == "phone"      # still waiting
    assert "Ethiopian mobile" in tg.sent[-1][1]
    run(handle_checkout_message("s1", 1, msg("/cancel"), db=db, telegram=tg))
    assert "checkout" not in db.states[("s1", 1)]
    assert len(db.states[("s1", 1)]["cart"]) == 1                    # cart kept


def test_message_ignored_when_not_checking_out():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    assert run(handle_checkout_message("s1", 1, msg("hello"), db=db, telegram=tg)) is False
    assert tg.sent == []


def test_sold_out_between_summary_and_confirm():
    db, tg = make_db(stock_shoe=1), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    walk_to_confirm(db, tg)
    db.products[("s1", "p1")]["stock_qty"] = 0                      # someone else bought it
    run(handle_checkout_callback(cb("ord:confirm:s1"), db=db, telegram=tg))
    assert db.orders == {}
    assert "sold out" in tg.sent[-1][1]
    assert len(db.states[("s1", 1)]["cart"]) == 1


def test_callback_from_other_buyer_or_shop_is_rejected():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    walk_to_confirm(db, tg)
    run(handle_checkout_callback(cb("ord:confirm:s1", buyer=2), db=db, telegram=tg))   # other buyer
    run(handle_checkout_callback(cb("ord:confirm:other"), db=db, telegram=tg))         # other shop
    assert db.orders == {}


def test_empty_cart_start():
    db, tg = make_db(), FakeTelegram()
    run(start_checkout("s1", 5, db=db, telegram=tg))
    assert "empty" in tg.sent[-1][1]
