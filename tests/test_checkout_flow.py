"""Tests for the buyer checkout conversation and atomic order confirmation (in-memory fakes)."""
import asyncio
import copy
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from adapters.dynamodb import DynamoDBAdapter
from app.models import CartItem
from modules.orders.checkout import (
    CheckoutInProgressError,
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
        self.revision = 0
        self.state_lock = threading.Lock()
        self.fail_next_checkout_transaction = False
        self.timeout_after_checkout_commit = False
        self.conflict_next_checkout_transaction = False
        self.fail_state_cas_count = 0
        self.price_change_during_transaction = None
        self.order_read_consistency = []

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
        with self.state_lock:
            state = self.states.get((shop_id, buyer))
            return copy.deepcopy(state) if state else None

    def put_conversation_state(self, state):
        with self.state_lock:
            self.revision += 1
            saved = dict(state)
            saved["state_revision"] = str(self.revision)
            self.states[(state["shop_id"], int(state["buyer_telegram_id"]))] = saved

    def put_conversation_state_if_unchanged(self, state):
        with self.state_lock:
            if self.fail_state_cas_count:
                self.fail_state_cas_count -= 1
                return False
            key = (state["shop_id"], int(state["buyer_telegram_id"]))
            current = self.states.get(key)
            expected = state.get("state_revision")
            if current and current.get("state_revision") != expected:
                return False
            if current is None and expected is not None:
                return False
            self.revision += 1
            saved = dict(state)
            saved["state_revision"] = str(self.revision)
            self.states[key] = saved
            return True

    def put_order(self, order):
        self.orders[(order["shop_id"], order["order_id"])] = order

    def get_order(self, shop_id, order_id, *, consistent_read=False):
        self.order_read_consistency.append(consistent_read)
        order = self.orders.get((shop_id, order_id))
        return copy.deepcopy(order) if order else None

    def complete_checkout_transaction(
        self, shop_id, buyer, checkout_id, expected_revision, order, *, clear_cart
    ):
        if self.fail_next_checkout_transaction:
            self.fail_next_checkout_transaction = False
            raise RuntimeError("simulated transaction transport failure")
        with self.state_lock:
            state_key = (shop_id, buyer)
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
            order_key = (shop_id, order["order_id"])
            if order_key in self.orders:
                return "order_exists", None
            if self.conflict_next_checkout_transaction:
                self.conflict_next_checkout_transaction = False
                changed = copy.deepcopy(state)
                changed["cart"] = [
                    {"product_id": "p1", "qty": 2},
                    {"product_id": "p2", "qty": 1},
                ]
                self.revision += 1
                changed["state_revision"] = str(self.revision)
                self.states[state_key] = changed
                return "state_changed", None

            if self.price_change_during_transaction is not None:
                product_id, new_price = self.price_change_during_transaction
                self.products[(shop_id, product_id)]["price"] = new_price
                self.price_change_during_transaction = None

            quantities = {}
            quoted_prices = {}
            for line in order["items"]:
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
            self.orders[order_key] = copy.deepcopy(order)
            updated_state = copy.deepcopy(state)
            if clear_cart:
                updated_state["cart"] = []
            updated_state.pop("checkout", None)
            self.revision += 1
            updated_state["state_revision"] = str(self.revision)
            self.states[state_key] = updated_state
            if self.timeout_after_checkout_commit:
                self.timeout_after_checkout_commit = False
                raise RuntimeError("simulated timeout after committed transaction")
            return "committed", None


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


def confirm_data(tg):
    return tg.sent[-1][2]["inline_keyboard"][0][0]["callback_data"]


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
    checkout_id = db.states[("s1", 1)]["checkout"]["checkout_id"]
    assert buttons == [f"ord:confirm:s1:{checkout_id}", f"ord:cocancel:s1:{checkout_id}"]
    assert all(len(button.encode("utf-8")) <= 64 for button in buttons)
    run(handle_checkout_callback(cb(buttons[0]), db=db, telegram=tg))
    (order,) = db.orders.values()
    assert order["total_amount"] == Decimal("100.97")
    assert order["buyer_phone"] == "+251911234567"
    assert [line["unit_price"] for line in order["items"]] == [
        Decimal("19.99"),
        Decimal("5.50"),
    ]
    assert "checkout" not in db.states[("s1", 1)] and db.states[("s1", 1)]["cart"] == []
    assert tg.edited == [(1, 7)]                      # buttons removed
    assert "placed" in tg.sent[-1][1]


def test_price_change_after_quote_refreshes_before_confirmation():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    walk_to_confirm(db, tg)
    old_button = confirm_data(tg)
    old_checkout = db.states[("s1", 1)]["checkout"]
    assert old_checkout["quoted_items"][0]["unit_price"] == Decimal("19.99")

    db.products[("s1", "p1")]["price"] = Decimal("25.00")
    run(handle_checkout_callback(cb(old_button), db=db, telegram=tg))

    refreshed = db.states[("s1", 1)]["checkout"]
    new_button = confirm_data(tg)
    assert db.orders == {}
    assert db.products[("s1", "p1")]["stock_qty"] == 5
    assert refreshed["step"] == "confirm"
    assert refreshed["checkout_id"] != old_checkout["checkout_id"]
    assert refreshed["quoted_items"][0]["unit_price"] == Decimal("25.00")
    assert "price changed" in tg.sent[-1][1].lower()

    run(handle_checkout_callback(cb(old_button), db=db, telegram=tg))
    assert db.orders == {}
    assert tg.answers[-1] == "This checkout button is out of date."

    run(handle_checkout_callback(cb(new_button), db=db, telegram=tg))
    order = next(iter(db.orders.values()))
    assert order["total_amount"] == Decimal("55.00")


def test_one_changed_price_in_multi_item_quote_reserves_nothing():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 2}, {"product_id": "p2", "qty": 1}])
    walk_to_confirm(db, tg)
    old_button = confirm_data(tg)
    db.products[("s1", "p2")]["price"] = Decimal("7.00")

    run(handle_checkout_callback(cb(old_button), db=db, telegram=tg))

    checkout = db.states[("s1", 1)]["checkout"]
    assert db.orders == {}
    assert db.products[("s1", "p1")]["stock_qty"] == 5
    assert db.products[("s1", "p2")]["stock_qty"] == 5
    assert checkout["checkout_id"] != old_button.rsplit(":", 1)[1]
    assert [line["unit_price"] for line in checkout["quoted_items"]] == [
        Decimal("19.99"),
        Decimal("7.00"),
    ]
    assert "price changed" in tg.sent[-1][1].lower()


def test_price_race_inside_atomic_checkout_transaction_commits_nothing():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}, {"product_id": "p2", "qty": 1}])
    walk_to_confirm(db, tg)
    old_checkout_id = db.states[("s1", 1)]["checkout"]["checkout_id"]
    db.price_change_during_transaction = ("p2", Decimal("6.25"))

    run(handle_checkout_callback(cb(confirm_data(tg)), db=db, telegram=tg))

    checkout = db.states[("s1", 1)]["checkout"]
    assert db.orders == {}
    assert db.products[("s1", "p1")]["stock_qty"] == 5
    assert db.products[("s1", "p2")]["stock_qty"] == 5
    assert checkout["checkout_id"] != old_checkout_id
    assert checkout["quoted_items"][1]["unit_price"] == Decimal("6.25")


def test_double_tap_makes_only_one_order():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    walk_to_confirm(db, tg)
    button = confirm_data(tg)
    run(handle_checkout_callback(cb(button), db=db, telegram=tg))
    run(handle_checkout_callback(cb(button), db=db, telegram=tg))
    assert len(db.orders) == 1
    assert tg.answers[-1] == "This order was already placed."
    assert db.products[("s1", "p1")]["stock_qty"] == 4


def test_cart_change_during_confirmation_is_not_ordered_or_cleared():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    walk_to_confirm(db, tg)

    db.conflict_next_checkout_transaction = True
    run(handle_checkout_callback(cb(confirm_data(tg)), db=db, telegram=tg))

    (order,) = db.orders.values()
    assert [(item["product_id"], item["qty"]) for item in order["items"]] == [("p1", 1)]
    assert [(item["product_id"], item["qty"]) for item in db.states[("s1", 1)]["cart"]] == [
        ("p1", 2),
        ("p2", 1),
    ]


def test_stale_confirmation_button_cannot_confirm_newer_checkout():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    walk_to_confirm(db, tg)
    stale_button = confirm_data(tg)

    run(start_checkout("s1", 1, db=db, telegram=tg))
    for text in ("Abel Tesfaye", "0911234567", "Bole, near Edna Mall"):
        run(handle_checkout_message("s1", 1, msg(text), db=db, telegram=tg))
    current_button = confirm_data(tg)
    assert current_button != stale_button

    run(handle_checkout_callback(cb(stale_button), db=db, telegram=tg))
    assert db.orders == {}
    assert tg.answers[-1] == "This checkout button is out of date."
    assert db.states[("s1", 1)]["checkout"]["step"] == "confirm"

    run(handle_checkout_callback(cb("ord:confirm:s1"), db=db, telegram=tg))
    assert db.orders == {}
    assert tg.answers[-1] == "This checkout button is out of date."

    run(handle_checkout_callback(cb(current_button), db=db, telegram=tg))
    assert len(db.orders) == 1
    assert db.products[("s1", "p1")]["stock_qty"] == 4


def test_unknown_transaction_result_keeps_claim_for_safe_retry():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    walk_to_confirm(db, tg)
    button = confirm_data(tg)
    db.fail_next_checkout_transaction = True

    with pytest.raises(RuntimeError, match="simulated transaction transport failure"):
        run(handle_checkout_callback(cb(button), db=db, telegram=tg))

    processing = db.states[("s1", 1)]["checkout"]
    assert processing["step"] == "processing"
    assert processing["confirmation_version"] == 3
    assert db.orders == {}
    assert db.products[("s1", "p1")]["stock_qty"] == 5
    assert tg.edited == []

    run(handle_checkout_callback(cb(button), db=db, telegram=tg))
    assert len(db.orders) == 1
    assert db.products[("s1", "p1")]["stock_qty"] == 4
    assert "checkout" not in db.states[("s1", 1)]


def test_committed_transaction_timeout_recovers_without_second_stock_deduction():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    walk_to_confirm(db, tg)
    button = confirm_data(tg)
    db.timeout_after_checkout_commit = True

    with pytest.raises(
        RuntimeError, match="simulated timeout after committed transaction"
    ):
        run(handle_checkout_callback(cb(button), db=db, telegram=tg))

    assert len(db.orders) == 1
    assert db.products[("s1", "p1")]["stock_qty"] == 4
    assert "checkout" not in db.states[("s1", 1)]

    run(handle_checkout_callback(cb(button), db=db, telegram=tg))

    assert len(db.orders) == 1
    assert db.products[("s1", "p1")]["stock_qty"] == 4
    assert tg.answers[-1] == "This order was already placed."
    assert db.order_read_consistency == [True, True]


def test_legacy_processing_without_order_is_not_reset_or_retried():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    walk_to_confirm(db, tg)
    state = db.get_conversation_state("s1", 1)
    state["checkout"]["step"] = "processing"
    assert db.put_conversation_state_if_unchanged(state)

    with pytest.raises(CheckoutInProgressError):
        run(
            confirm_order_and_reserve_stock(
                "s1",
                1,
                PAYLOAD,
                db=db,
                expected_checkout_id=state["checkout"]["checkout_id"],
                require_checkout_match=True,
            )
        )

    assert db.states[("s1", 1)]["checkout"]["step"] == "processing"
    assert db.orders == {}
    assert db.products[("s1", "p1")]["stock_qty"] == 5


def test_existing_order_recovery_retries_failed_legacy_state_finalization():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    walk_to_confirm(db, tg)
    button = confirm_data(tg)
    state = db.get_conversation_state("s1", 1)
    checkout_id = state["checkout"]["checkout_id"]
    state["checkout"]["step"] = "processing"
    assert db.put_conversation_state_if_unchanged(state)
    order_id = f"ord_{checkout_id}"
    db.orders[("s1", order_id)] = {
        "shop_id": "s1",
        "order_id": order_id,
        "buyer_telegram_id": 1,
        "total_amount": Decimal("49.99"),
    }
    db.products[("s1", "p1")]["stock_qty"] = 4
    db.fail_state_cas_count = 5

    run(handle_checkout_callback(cb(button), db=db, telegram=tg))

    assert db.states[("s1", 1)]["checkout"]["step"] == "processing"
    assert len(db.orders) == 1
    assert db.products[("s1", "p1")]["stock_qty"] == 4
    assert tg.edited == []

    run(handle_checkout_callback(cb(button), db=db, telegram=tg))

    assert "checkout" not in db.states[("s1", 1)]
    assert db.states[("s1", 1)]["cart"] == []
    assert len(db.orders) == 1
    assert db.products[("s1", "p1")]["stock_qty"] == 4


def test_checkout_transaction_uses_actual_table_keys_and_conditions():
    from types import SimpleNamespace

    adapter = DynamoDBAdapter()
    client = MagicMock()
    adapter._resource = SimpleNamespace(meta=SimpleNamespace(client=client))
    adapter._table = MagicMock(side_effect=lambda name: SimpleNamespace(name=f"test-{name}"))
    adapter.get_product = MagicMock(return_value=None)
    order = {
        "shop_id": "s1",
        "order_id": "ord_checkout",
        "buyer_telegram_id": 1,
        "buyer_name": "Abel",
        "buyer_phone": "+251911000000",
        "delivery_address": "Bole",
        "items": [
            {"product_id": "p1", "name": "Shoe", "qty": 2, "unit_price": Decimal("19.99")}
        ],
        "delivery_fee": Decimal("30"),
        "total_amount": Decimal("69.98"),
    }

    result = adapter.complete_checkout_transaction(
        "s1", 1, "checkout", "revision-1", order, clear_cart=True
    )

    assert result == ("committed", None)
    transactions = client.transact_write_items.call_args.kwargs["TransactItems"]
    assert len(transactions) == 3
    assert transactions[0]["Update"]["TableName"] == "test-Products"
    assert transactions[0]["Update"]["Key"] == {
        "shop_id": {"S": "s1"},
        "product_id": {"S": "p1"},
    }
    stock_update = transactions[0]["Update"]
    assert "AND #price = :price" in stock_update["ConditionExpression"]
    assert stock_update["ExpressionAttributeNames"]["#price"] == "price"
    assert stock_update["ExpressionAttributeValues"][":price"] == {"N": "19.99"}
    assert transactions[2]["Update"]["ExpressionAttributeValues"][":confirmation_version"] == {"N": "3"}
    assert transactions[1]["Put"]["TableName"] == "test-Orders"
    assert transactions[1]["Put"]["ConditionExpression"] == "attribute_not_exists(#order_id)"
    state_update = transactions[2]["Update"]
    assert state_update["TableName"] == "test-ConversationState"
    assert state_update["Key"]["buyer_telegram_id"] == {"S": "1"}
    assert "#revision = :expected_revision" in state_update["ConditionExpression"]
    assert "#checkout.#checkout_id = :checkout_id" in state_update["ConditionExpression"]
    assert "#confirmation_version" in state_update["ConditionExpression"]

    client.transact_write_items.side_effect = ClientError(
        {
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "ConditionalCheckFailed"},
                {"Code": "ConditionalCheckFailed"},
                {"Code": "None"},
            ],
        },
        "TransactWriteItems",
    )
    assert adapter.complete_checkout_transaction(
        "s1", 1, "checkout", "revision-1", order, clear_cart=True
    ) == ("order_exists", None)

    client.transact_write_items.side_effect = ClientError(
        {
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "ConditionalCheckFailed"},
                {"Code": "None"},
                {"Code": "None"},
            ],
        },
        "TransactWriteItems",
    )
    assert adapter.complete_checkout_transaction(
        "s1", 1, "checkout", "revision-1", order, clear_cart=True
    ) == ("stock_unavailable", "p1")

    client.transact_write_items.side_effect = ClientError(
        {
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [
                {"Code": "ConditionalCheckFailed"},
                {"Code": "None"},
                {"Code": "None"},
            ],
        },
        "TransactWriteItems",
    )
    adapter.get_product.return_value = {
        "is_active": True,
        "price": Decimal("20.00"),
    }
    assert adapter.complete_checkout_transaction(
        "s1", 1, "checkout", "revision-1", order, clear_cart=True
    ) == ("price_changed", "p1")


def test_get_order_requests_consistent_read_only_when_requested():
    adapter = DynamoDBAdapter()
    table = MagicMock()
    adapter._table = MagicMock(return_value=table)
    expected_order = {"shop_id": "s1", "order_id": "ord_checkout"}
    table.get_item.return_value = {"Item": expected_order}

    assert adapter.get_order("s1", "ord_checkout") == expected_order
    assert table.get_item.call_args.kwargs == {
        "Key": {"shop_id": "s1", "order_id": "ord_checkout"}
    }

    assert (
        adapter.get_order("s1", "ord_checkout", consistent_read=True)
        == expected_order
    )
    assert table.get_item.call_args.kwargs == {
        "Key": {"shop_id": "s1", "order_id": "ord_checkout"},
        "ConsistentRead": True,
    }


def test_stale_checkout_state_write_is_rejected_and_retried():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    run(start_checkout("s1", 1, db=db, telegram=tg))

    stale = db.get_conversation_state("s1", 1)
    latest = db.get_conversation_state("s1", 1)
    latest["cart"].append({"product_id": "p2", "qty": 1})
    assert db.put_conversation_state_if_unchanged(latest) is True
    stale["checkout"]["buyer_name"] = "Stale name"
    assert db.put_conversation_state_if_unchanged(stale) is False

    assert run(handle_checkout_message("s1", 1, msg("Abel"), db=db, telegram=tg)) is True
    saved = db.get_conversation_state("s1", 1)
    assert saved["checkout"]["step"] == "phone"
    assert saved["checkout"]["buyer_name"] == "Abel"
    assert [item["product_id"] for item in saved["cart"]] == ["p1", "p2"]


def test_checkout_initializes_revision_for_legacy_state():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    db.states[("s1", 1)].pop("state_revision")

    run(start_checkout("s1", 1, db=db, telegram=tg))

    state = db.get_conversation_state("s1", 1)
    assert state["state_revision"]
    assert state["checkout"]["cart_snapshot"] == [{"product_id": "p1", "qty": 1}]


def test_dynamodb_cas_initializes_revision_for_legacy_conversation():
    adapter = DynamoDBAdapter()
    table = MagicMock()
    adapter._table = MagicMock(return_value=table)
    state = {
        "shop_id": "s1",
        "buyer_telegram_id": 1,
        "cart": [{"product_id": "p1", "qty": 1}],
    }

    assert adapter.put_conversation_state_if_unchanged(state) is True

    request = table.put_item.call_args.kwargs
    assert request["ConditionExpression"] == "attribute_not_exists(#revision)"
    assert request["Item"]["buyer_telegram_id"] == "1"
    assert request["Item"]["state_revision"]


def test_concurrent_confirmation_claims_checkout_only_once():
    class ConfirmRaceDB(FakeDB):
        def __init__(self):
            super().__init__()
            self.initial_confirm_reads = 0
            self.initial_confirm_reads_lock = threading.Lock()
            self.confirm_barrier = threading.Barrier(2)

        def get_conversation_state(self, shop_id, buyer):
            state = super().get_conversation_state(shop_id, buyer)
            if state and state.get("checkout", {}).get("step") == "confirm":
                with self.initial_confirm_reads_lock:
                    should_wait = self.initial_confirm_reads < 2
                    self.initial_confirm_reads += 1
                if should_wait:
                    self.confirm_barrier.wait(timeout=2)
            return state

    db, tg = ConfirmRaceDB(), FakeTelegram()
    db.products = make_db().products
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    walk_to_confirm(db, tg)

    def confirm():
        run(handle_checkout_callback(cb(confirm_data(tg)), db=db, telegram=tg))

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _index: confirm(), range(2)))

    assert len(db.orders) == 1
    assert db.products[("s1", "p1")]["stock_qty"] == 4
    assert db.states[("s1", 1)]["cart"] == []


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
    run(handle_checkout_callback(cb(confirm_data(tg)), db=db, telegram=tg))
    assert db.orders == {}
    assert "sold out" in tg.sent[-1][1]
    assert len(db.states[("s1", 1)]["cart"]) == 1


def test_callback_from_other_buyer_or_shop_is_rejected():
    db, tg = make_db(), FakeTelegram()
    put_cart(db, 1, [{"product_id": "p1", "qty": 1}])
    walk_to_confirm(db, tg)
    run(handle_checkout_callback(cb(confirm_data(tg), buyer=2), db=db, telegram=tg))   # other buyer
    run(handle_checkout_callback(cb("ord:confirm:other"), db=db, telegram=tg))         # other shop
    assert db.orders == {}


def test_empty_cart_start():
    db, tg = make_db(), FakeTelegram()
    run(start_checkout("s1", 5, db=db, telegram=tg))
    assert "empty" in tg.sent[-1][1]


def test_checkout_rejects_shop_id_that_would_exceed_telegram_callback_limit():
    db, tg = make_db(), FakeTelegram()
    with pytest.raises(ValueError, match="too long for Telegram callback_data"):
        run(start_checkout("s" * 20, 1, db=db, telegram=tg))
