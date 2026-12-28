"""End-to-end checkout -> payment -> fulfillment flow plus payment edge cases (in-memory fakes)."""
import asyncio
from decimal import Decimal

import pytest

from app.config import Settings
from app.models import ReceiptExtraction
from modules.orders import fulfillment
from modules.orders.checkout import (
    confirm_order_and_reserve_stock, handle_checkout_callback, handle_checkout_message, start_checkout,
)
from modules.payments.receipt_handler import handle_receipt_submission
from modules.payments.verifier import handle_payment_callback, verify_and_route_payment
from tests.test_payments import FakeDB as PayDB, FakeTelegram as PayTG


class DB(PayDB):
    """tests FakeDB + product/cart methods that checkout needs."""

    def __init__(self):
        super().__init__()
        self.products, self.states = {}, {}
        self.revision = 0

    def get_order(self, s, order_id, *, consistent_read=False):
        return super().get_order(s, order_id)

    def get_product(self, s, p): return self.products.get((s, p))
    def reserve_stock(self, s, p, q):
        r = self.products.get((s, p))
        if not r or r["stock_qty"] < q: return False
        r["stock_qty"] -= q; return True
    def restore_stock(self, s, p, q): self.products[(s, p)]["stock_qty"] += q
    def get_conversation_state(self, s, b): return self.states.get((s, b))
    def put_conversation_state(self, st):
        self.revision += 1
        saved = dict(st)
        saved["state_revision"] = str(self.revision)
        self.states[(st["shop_id"], int(st["buyer_telegram_id"]))] = saved
    def put_conversation_state_if_unchanged(self, st):
        key = (st["shop_id"], int(st["buyer_telegram_id"]))
        current = self.states.get(key)
        expected = st.get("state_revision")
        if current and current.get("state_revision") != expected: return False
        if current is None and expected is not None: return False
        self.put_conversation_state(st)
        return True
    def complete_checkout_transaction(self, s, buyer, checkout_id, expected_revision, order, *, clear_cart):
        state = self.states.get((s, buyer))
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
        key = (s, order["order_id"])
        if key in self.orders:
            return "order_exists", None
        quantities = {}
        quoted_prices = {}
        for line in order["items"]:
            product_id = line["product_id"]
            quantities[product_id] = quantities.get(product_id, 0) + line["qty"]
            quoted_prices[product_id] = line["unit_price"]
        for product_id, qty in quantities.items():
            product = self.products.get((s, product_id))
            if product and product.get("price") != quoted_prices[product_id]:
                return "price_changed", product_id
            if not product or not product.get("is_active", True) or product["stock_qty"] < qty:
                return "stock_unavailable", product_id
        for product_id, qty in quantities.items():
            self.products[(s, product_id)]["stock_qty"] -= qty
        from adapters.dynamodb import DynamoDBAdapter
        saved_order = DynamoDBAdapter._prepare_item(order)
        saved_order.setdefault("status", "awaiting_payment")
        self.orders[key] = saved_order
        updated_state = dict(state)
        if clear_cart:
            updated_state["cart"] = []
        updated_state.pop("checkout", None)
        self.put_conversation_state(updated_state)
        return "committed", None
    def put_order(self, o):
        from adapters.dynamodb import DynamoDBAdapter
        o = DynamoDBAdapter._prepare_item(o)          # same Enum/datetime handling as real DynamoDB
        o.setdefault("status", "awaiting_payment")
        self.orders[(o["shop_id"], o["order_id"])] = o


class TG(PayTG):
    async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None): pass


def run(c): return asyncio.run(c)
CFG = Settings(enable_auto_verify=False)


def world():
    db, tg = DB(), TG()
    db.shops["s1"] = {"shop_id": "s1", "owner_telegram_id": 77, "currency": "ETB", "delivery_fee": "30",
                      "payment_accounts": [{"provider": "Telebirr", "account_number": "0911000111", "account_holder_name": "Shop"}]}
    db.products[("s1", "p1")] = {"name": "Shoe", "price": Decimal("100.00"), "stock_qty": 10, "is_active": True}
    return db, tg


def place_order(db, tg, buyer):
    db.put_conversation_state({"shop_id": "s1", "buyer_telegram_id": buyer, "cart": [{"product_id": "p1", "qty": 1}]})
    run(start_checkout("s1", buyer, db=db, telegram=tg))
    for t in ["Abel Tesfaye", "0911234567", "Bole, Addis"]:
        run(handle_checkout_message("s1", buyer, {"text": t}, db=db, telegram=tg))
    data = tg.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    cb = {"id": "c", "data": data, "from": {"id": buyer}, "message": {"chat": {"id": buyer}, "message_id": 1}}
    run(handle_checkout_callback(cb, db=db, telegram=tg))
    return order_id_for(db, buyer)


def order_id_for(db, buyer):
    return [o["order_id"] for o in db.orders.values() if o["buyer_telegram_id"] == buyer][-1]


def test_end_to_end_checkout_to_paid_to_accepted():
    db, tg = world()
    place_order(db, tg, 1)
    oid = order_id_for(db, 1)
    assert Decimal(str(db.orders[("s1", oid)]["total_amount"])) == Decimal("130.00")
    # buyer pastes a Telebirr reference
    r = run(handle_receipt_submission({"from": {"id": 1}, "text": "Telebirr CKT1A2B3C4D"}, "s1", oid, db=db, telegram=tg, settings=CFG))
    assert r["status"] == "seller_review"
    action_id = r["action_id"]
    # seller approves
    cbq = {"id": "x", "data": f"pay:ok:{action_id}", "from": {"id": 77}, "message": {"chat": {"id": 77}, "message_id": 5}}
    run(handle_payment_callback(cbq, db=db, telegram=tg))
    status = db.orders[("s1", oid)]["status"]
    assert getattr(status, "value", status) == "paid"
    # seller taps Accept in fulfillment
    accept = {"id": "y", "data": fulfillment.build_callback("s1", oid, fulfillment.S.ACCEPTED), "from": {"id": 77},
              "message": {"chat": {"id": 77}, "message_id": 6}}
    run(fulfillment.handle_order_callback(accept, db=db, telegram=tg))
    status = db.orders[("s1", oid)]["status"]
    assert getattr(status, "value", status) == "accepted"


def test_bare_reference_without_provider_is_still_deduplicated():
    """A pasted code with no provider name must not be reusable across orders."""
    db, tg = world()
    place_order(db, tg, 1); place_order(db, tg, 2)
    o1, o2 = order_id_for(db, 1), order_id_for(db, 2)
    r1 = run(handle_receipt_submission({"from": {"id": 1}, "text": "FT25001ABCDE"}, "s1", o1, db=db, telegram=tg, settings=CFG))
    r2 = run(handle_receipt_submission({"from": {"id": 2}, "text": "FT25001ABCDE"}, "s1", o2, db=db, telegram=tg, settings=CFG))
    assert r1["status"] == "seller_review"
    assert r2["status"] == "duplicate_rejected", "same reference accepted twice"


def test_provider_plus_reference_duplicate_blocked():
    db, tg = world()
    place_order(db, tg, 1); place_order(db, tg, 2)
    o1, o2 = order_id_for(db, 1), order_id_for(db, 2)
    run(handle_receipt_submission({"from": {"id": 1}, "text": "CBE FT25001ABCDE"}, "s1", o1, db=db, telegram=tg, settings=CFG))
    r2 = run(handle_receipt_submission({"from": {"id": 2}, "text": "cbe ft25001abcde"}, "s1", o2, db=db, telegram=tg, settings=CFG))
    assert r2["status"] == "duplicate_rejected"


@pytest.mark.parametrize("amount,label,flag", [("100.00", "underpaid", "(MISMATCH)"), ("130.00", "exact", "(MATCH)")])
def test_amount_flag_on_seller_card(amount, label, flag):
    db, tg = world()
    place_order(db, tg, 1)
    oid = order_id_for(db, 1)
    from app.models import Order
    order = Order.model_validate({**db.orders[("s1", oid)]})
    ext = ReceiptExtraction(provider="Telebirr", transaction_ref="CKT" + label.upper()[:5] + "99", amount=Decimal(amount),
                            receiver_account="0911000111", is_readable=True)
    run(verify_and_route_payment(order, ext, db=db, telegram=tg, settings=CFG))
    card = [m for m in tg.sent if m["chat_id"] == 77][-1]["text"]
    assert f"Receipt Amount: {int(Decimal(amount))} ETB {flag}" in card
