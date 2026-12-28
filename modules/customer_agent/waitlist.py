"""Buyers waiting for an item: stored on the shop, messaged once it is in stock."""
import logging
import re


def _words(text):
    return {w.rstrip("s") for w in re.findall(r"\w+", str(text).lower()) if len(w) > 1}


def add(db, shop_id, buyer_id, item):
    shop = db.get_shop(shop_id)
    if not shop or not _words(item):
        return {"saved": False}
    entry = {"buyer": int(buyer_id), "item": str(item)[:80]}
    waiting = [w for w in shop.get("waitlist", []) if not (int(w["buyer"]) == entry["buyer"] and w["item"] == entry["item"])]
    db.put_shop({**shop, "waitlist": (waiting + [entry])[-200:]})
    return {"saved": True, "note": "Tell the buyer they will get a message when it is in stock."}


async def notify(db, telegram, shop_id):
    shop = db.get_shop(shop_id)
    if not shop or not shop.get("waitlist"):
        return
    stocked = [p for p in db.list_products(shop_id) if int(p.get("stock_qty", 0)) > 0]
    left = []
    for entry in shop["waitlist"]:
        match = next((p for p in stocked if _words(entry["item"]) <= _words(p["name"])), None)
        if match is None:
            left.append(entry)
            continue
        try:
            await telegram.send_message(
                int(entry["buyer"]),
                f"Good news from {shop.get('shop_name')}: {match['name']} is in stock now, {match['price']} ETB.",
            )
        except Exception:
            logging.getLogger(__name__).warning("Could not send a back-in-stock message.", exc_info=True)
    if len(left) != len(shop["waitlist"]):
        db.put_shop({**shop, "waitlist": left})
