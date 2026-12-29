"""Zero-LLM buyer commands (/human, /review) and order ratings (rev: buttons)."""
from __future__ import annotations

from modules.customer_agent.handoff import handoff_to_human


BUYER_MENU = {
    "keyboard": [["/cart", "/checkout"], ["/orders", "/howtopay"], ["/human", "/clearcart"], ["/menu"]],
    "resize_keyboard": True,
    "is_persistent": True,
}


async def handle_buyer_command(shop_id: str, buyer_id: int, command: str, arg: str, *, db, telegram) -> None:
    shop = db.get_shop(shop_id) or {}
    if command in ("/menu", "/cart", "/clearcart", "/howtopay"):
        state = db.get_conversation_state(shop_id, buyer_id) or {}
        cart = state.get("cart") or []
        menu = BUYER_MENU
        if int(shop.get("owner_telegram_id") or 0) == buyer_id:
            menu = {**BUYER_MENU, "keyboard": BUYER_MENU["keyboard"] + [["/testbuyer"]]}
        if command == "/menu":
            reply = "Choose an option, or just ask me about a product."
        elif command == "/howtopay":
            lines = [f"- {a.get('provider')}: {a.get('account_number')} ({a.get('account_holder_name')})"
                     for a in shop.get("payment_accounts") or []]
            reply = ("Pay to:\n" + "\n".join(lines) +
                     "\nAfter /checkout, send your receipt screenshot or transaction reference here.")
        elif not cart:
            reply = "Your cart is empty. Ask me for a product, for example: add one USB cable."
        elif command == "/clearcart":
            db.put_conversation_state({**state, "cart": []})
            reply = "Cart cleared."
        else:
            reply = "Your cart:\n" + "\n".join(f"- {i['name']} x{i['qty']} @ {i['unit_price']} ETB" for i in cart)
            reply += f"\nSubtotal: {sum(int(i['qty']) * float(i['unit_price']) for i in cart):g} ETB. Send /checkout to order."
        await telegram.send_message(buyer_id, reply, reply_markup=menu)
        return
    if command == "/human":
        if shop.get("owner_telegram_id") is not None and int(shop["owner_telegram_id"]) == buyer_id:
            await telegram.send_message(buyer_id, "You own this shop. Test /human from a second account.")
            return
        await handoff_to_human(shop_id, buyer_id, "Buyer sent /human", db=db, telegram=telegram)
        return
    rated = [o for o in db.list_orders_by_buyer(shop_id, buyer_id) if o.get("rating")]
    if not rated:
        reply = "You can comment after you rate a completed order."
    elif not arg:
        reply = "Write your comment after the command, like: /review fast delivery"
    else:
        db.set_order_review(shop_id, rated[0]["order_id"], comment=arg[:500])
        reply = "Thank you, your review was saved."
        if shop.get("owner_telegram_id") is not None:
            await telegram.send_message(int(shop["owner_telegram_id"]), f"Review for order #{rated[0]['order_id']}: {arg[:500]}")
    await telegram.send_message(buyer_id, reply)


def rating_keyboard(shop_id: str, order_id: str) -> dict:
    return {"inline_keyboard": [[{"text": str(n), "callback_data": f"rev:{n}:{shop_id}:{order_id}"} for n in range(1, 6)]]}


async def handle_review_callback(callback_query: dict, *, db, telegram) -> None:
    callback_id = str(callback_query.get("id") or "")
    parts = str(callback_query.get("data") or "").split(":")
    user_id = (callback_query.get("from") or {}).get("id")
    order = db.get_order(parts[2], parts[3]) if len(parts) == 4 else None
    if not order or parts[1] not in "12345" or user_id != int(order["buyer_telegram_id"]) or order.get("status") != "completed":
        await telegram.answer_callback_query(callback_id, text="This rating is not available.")
        return
    db.set_order_review(parts[2], parts[3], rating=int(parts[1]))
    await telegram.answer_callback_query(callback_id, text="Thanks!")
    await telegram.send_message(user_id, f"You rated {parts[1]} of 5. To add a comment, send /review and your text.")
