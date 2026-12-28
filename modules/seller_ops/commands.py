"""Zero-LLM seller commands: /services, /pause, /resume, /deliveryfee, /report."""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal

SERVICES = {"chat": "AI chat", "ordering": "Ordering", "reviews": "Reviews"}
_EARNED = {"paid", "accepted", "out_for_delivery", "completed"}


MENU = {
    "keyboard": [["/upload", "/stock"], ["/report", "/services"], ["/deliveryfee", "/testbuyer"], ["/pause", "/resume"]],
    "resize_keyboard": True,
    "is_persistent": True,
}

_UPLOAD_HELP = (
    "Add products in any of these ways:\n\n"
    "1. Forward product posts from your channel to me.\n"
    "2. Channel history: in Telegram Desktop open your channel, Export chat history, "
    "choose JSON, then send me result.json.\n"
    "3. Send a .csv file whose first line is: name,price,stock,description\n\n"
    "I show you a list first. Nothing is saved until you tap Save All."
)


def service_on(shop: dict | None, name: str) -> bool:
    return bool(((shop or {}).get("services") or {}).get(name, True))


def _services_text(shop: dict) -> str:
    lines = [f"- {key} ({label}): {'on' if service_on(shop, key) else 'off'}" for key, label in SERVICES.items()]
    return "Services:\n" + "\n".join(lines) + "\nChange one like this: /services ordering off"


def _report_text(orders: list[dict], days: int) -> str:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    recent = [o for o in orders if str(o.get("created_at", "")) >= since]
    earned = [o for o in recent if o.get("status") in _EARNED]
    sales = sum((Decimal(str(o.get("total_amount", 0))) for o in earned), Decimal("0"))
    sold: Counter = Counter()
    for order in earned:
        for item in order.get("items", []):
            sold[str(item.get("name"))] += int(item.get("qty", 0))
    ratings = [int(o["rating"]) for o in recent if o.get("rating")]
    lines = [
        f"Last {days} days",
        f"Orders: {len(recent)} (paid: {len(earned)})",
        f"Sales: {sales} ETB",
        "Top products: " + (", ".join(f"{n} x{q}" for n, q in sold.most_common(3)) or "none yet"),
    ]
    if ratings:
        lines.append(f"Average rating: {sum(ratings) / len(ratings):.1f} of 5 ({len(ratings)})")
    return "\n".join(lines)


async def handle_seller_command(shop: dict, seller_id: int, command: str | None, arg: str, *, db, telegram) -> bool:
    """Return True when the command was handled here."""
    if command not in ("/menu", "/upload", "/services", "/pause", "/resume", "/deliveryfee", "/report"):
        return False
    if command in ("/menu", "/upload"):
        text = _UPLOAD_HELP if command == "/upload" else "Choose an option below."
        await telegram.send_message(seller_id, text, reply_markup=MENU)
        return True
    shop = dict(shop)
    if command in ("/pause", "/resume"):
        shop["status"] = "paused" if command == "/pause" else "live"
        db.put_shop(shop)
        reply = "Shop paused. Buyers can't order until you send /resume." if command == "/pause" else "Shop is live again."
    elif command == "/services":
        parts = arg.lower().split()
        if len(parts) == 2 and parts[0] in SERVICES and parts[1] in ("on", "off"):
            shop["services"] = {**(shop.get("services") or {}), parts[0]: parts[1] == "on"}
            db.put_shop(shop)
        reply = _services_text(shop)
    elif command == "/deliveryfee":
        if re.fullmatch(r"\d{1,5}(\.\d{1,2})?", arg):
            shop["delivery_fee"] = arg
            db.put_shop(shop)
            reply = f"Delivery fee is now {arg} ETB."
        else:
            reply = f"Current delivery fee: {shop.get('delivery_fee', '0')} ETB. Change it like this: /deliveryfee 100"
    else:
        days = int(arg) if arg.isdigit() and 1 <= int(arg) <= 365 else 7
        reply = _report_text(db.list_orders_by_shop(shop["shop_id"]), days)
    await telegram.send_message(seller_id, reply)
    return True
